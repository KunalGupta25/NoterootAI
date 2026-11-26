import asyncio
import hashlib
import ipaddress
import logging
import math
import re
import socket
import time
from collections.abc import AsyncGenerator
from urllib.parse import urlparse

import httpx
import openai

from config import get_settings
from schemas.ai import Message

logger = logging.getLogger(__name__)

# Streaming reasoning models can stay silent for a long time before the first token.
PROVIDER_TIMEOUT = httpx.Timeout(180.0, connect=10.0)
EMBED_BATCH_SIZE = 64


# --------------------------------------------------------------------------- errors


class ProviderError(Exception):
    """A provider failure translated into something the user can act on."""

    def __init__(self, message: str, status_code: int = 502):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def classify_provider_error(err: Exception) -> tuple[int, str]:
    """Map an exception to (http_status, friendly message).

    Never returns 401: that status means "your NoteRoot session expired" to the web client,
    and a provider rejecting the user's API key must not log them out.
    """
    if isinstance(err, ProviderError):
        return err.status_code, err.message
    if isinstance(err, ValueError):
        return 400, str(err)
    if isinstance(err, openai.AuthenticationError):
        return 400, "The AI provider rejected your API key. Check the key in Settings."
    if isinstance(err, openai.PermissionDeniedError):
        return 400, "The AI provider denied access with this key (permission or region restriction)."
    if isinstance(err, openai.RateLimitError):
        return 429, "The AI provider rate limit or quota was reached. Wait a moment or check your plan."
    if isinstance(err, openai.NotFoundError):
        return 400, "The AI provider could not find that model. Pick another model in Settings."
    if isinstance(err, (openai.BadRequestError, openai.UnprocessableEntityError)):
        detail = getattr(err, "message", "") or str(err)
        return 400, f"The AI provider rejected the request: {detail[:300]}"
    if isinstance(err, openai.APITimeoutError):
        return 504, "The AI provider took too long to respond. Try again or choose a faster model."
    if isinstance(err, openai.APIConnectionError):
        return 502, "Could not reach the AI provider. Check the endpoint URL and try again."
    if isinstance(err, openai.APIStatusError):
        return 502, f"The AI provider returned an error ({err.status_code})."
    detail = str(err).strip()[:300]
    return 502, f"The AI request failed: {detail}" if detail else "The AI request failed unexpectedly. Please try again."


# --------------------------------------------------------------------------- SSRF guard


def _key_sha256(key: str | None) -> str:
    if not key:
        return ""
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def _is_restricted_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return not ip.is_global or ip.is_multicast


_HOST_CHECK_TTL = 300.0
_host_check_cache: dict[str, float] = {}


def _validate_custom_url(url: str, environment: str) -> None:
    if not url:
        return
    parsed = urlparse(url)
    if not parsed.scheme or parsed.scheme not in ("http", "https"):
        raise ValueError("Custom base URL must have http or https scheme")
    hostname = parsed.hostname
    if not hostname:
        raise ValueError("Invalid custom base URL: missing hostname")

    if environment.strip().lower() in ("development", "dev", "local", "test", "testing"):
        return

    # Hostname that is already an IP literal
    try:
        ip = ipaddress.ip_address(hostname)
    except ValueError:
        ip = None
    if ip is not None:
        if _is_restricted_ip(ip):
            raise ValueError(f"Custom endpoint IP {hostname} is private or restricted")
        return

    now = time.monotonic()
    checked_at = _host_check_cache.get(hostname)
    if checked_at is not None and now - checked_at < _HOST_CHECK_TTL:
        return

    # Resolve via DNS and check every returned A/AAAA record
    try:
        addr_info = socket.getaddrinfo(hostname, None)
    except socket.gaierror as err:
        raise ValueError(f"Could not resolve custom base URL host: {hostname}") from err

    for item in addr_info:
        ip_str = item[4][0].split("%")[0]
        if _is_restricted_ip(ipaddress.ip_address(ip_str)):
            raise ValueError(f"Custom endpoint host resolves to private/restricted IP: {ip_str}")
    _host_check_cache[hostname] = now


# --------------------------------------------------------------------------- embeddings


FALLBACK_COLLECTION = "notes_local_hash_1536"
_unsupported_embeddings: dict[str, float] = {}

_UNSUPPORTED_HINTS = re.compile(
    r"not support|unsupported|does not support|no endpoints|not a valid model|unknown model|invalid model|"
    r"does not exist|not found|no such model|embeddings? (are )?not",
    re.IGNORECASE,
)


def _embeddings_unsupported(err: Exception) -> bool:
    """True only when the provider/model definitively has no embeddings endpoint.

    Transient problems (rate limit, timeout, bad key, outage) must surface as errors; silently
    indexing notes with the lexical fallback would mix vector spaces and hurt search quality.
    """
    if isinstance(err, openai.NotFoundError):
        return True
    if isinstance(
        err,
        (
            openai.AuthenticationError,
            openai.PermissionDeniedError,
            openai.RateLimitError,
            openai.APITimeoutError,
            openai.APIConnectionError,
            openai.InternalServerError,
        ),
    ):
        return False
    return bool(_UNSUPPORTED_HINTS.search(getattr(err, "message", "") or str(err)))


# --------------------------------------------------------------------------- provider


def _needs_completion_tokens_param(provider_name: str, model: str, base_url: str | None) -> bool:
    """OpenAI's reasoning / GPT-5 models reject `max_tokens` and custom temperature."""
    if provider_name != "openai" or base_url:
        return False
    return bool(re.match(r"^(o\d|gpt-5|gpt-6)", model.lower()))


class Provider:
    def __init__(self, name: str, api_key: str | None, base_url: str | None = None):
        settings = get_settings()
        self.name = name
        self.base_url = base_url

        if self.name == "custom" and self.base_url:
            self.api_key = api_key or getattr(settings, f"{name}_api_key", "") or "not-needed"
            self.default_model = None
        else:
            self.api_key = api_key or getattr(settings, f"{name}_api_key", "")
            self.default_model = None

        if not self.api_key:
            raise ValueError(f"{name} API key not provided")

        embedding_models = {
            "openai": "text-embedding-3-small",
            "openrouter": "openai/text-embedding-3-small",
            "mistral": "mistral-embed",
            "gemini": "gemini-embedding-2",
        }
        self.embedding_model = embedding_models.get(self.name, settings.default_embedding_model)

        headers = {}
        if self.name == "openrouter":
            headers = {"HTTP-Referer": "https://noteroot-ai.vercel.app", "X-Title": "NoteRootAI"}

        client_kwargs: dict = {}
        if self.name == "custom":
            # A user-supplied endpoint must not be able to bounce requests to internal addresses.
            client_kwargs["http_client"] = openai.DefaultAsyncHttpxClient(timeout=PROVIDER_TIMEOUT, follow_redirects=False)

        self.client = openai.AsyncOpenAI(
            api_key=self.api_key,
            base_url=base_url,
            default_headers=headers if headers else None,
            timeout=PROVIDER_TIMEOUT,
            max_retries=1,
            **client_kwargs,
        )

    @property
    def embed_key(self) -> str:
        """Identifies the embedding space; notes are re-embedded when it changes."""
        return f"{self.name}|{self.base_url or ''}|{self.embedding_model}"

    def collection_name(self, model: str | None = None, dimension: int | None = None) -> str:
        emb_model = model or self.embedding_model or "default"
        safe_model = re.sub(r"[^A-Za-z0-9]", "_", emb_model).strip("_")
        dim = dimension or 1536
        if self.name == "custom" and self.base_url:
            url_hash = hashlib.md5(self.base_url.encode()).hexdigest()[:8]
            return f"notes_custom_{url_hash}_{safe_model}_{dim}"
        return f"notes_{self.name}_{safe_model}_{dim}"

    def _local_embedding(self, text: str) -> list[float]:
        vector = [0.0] * 1536
        for token in re.findall(r"[a-z0-9]+", text.lower()):
            digest = hashlib.blake2b(token.encode(), digest_size=8).digest()
            vector[int.from_bytes(digest[:4], "big") % len(vector)] += 1 if digest[4] % 2 == 0 else -1
        length = math.sqrt(sum(value * value for value in vector))
        return [value / length for value in vector] if length else vector

    async def embed_with_collection(self, texts: list[str]) -> tuple[list[list[float]], str]:
        now = time.monotonic()
        cache_key = f"{self.name}_{self.embedding_model}"
        if cache_key in _unsupported_embeddings:
            if now - _unsupported_embeddings[cache_key] < 600.0:
                return [self._local_embedding(text) for text in texts], FALLBACK_COLLECTION
            del _unsupported_embeddings[cache_key]

        try:
            embeddings: list[list[float]] = []
            for start in range(0, len(texts), EMBED_BATCH_SIZE):
                result = await self.client.embeddings.create(
                    input=texts[start : start + EMBED_BATCH_SIZE], model=self.embedding_model
                )
                embeddings.extend(item.embedding for item in result.data)
            dim = len(embeddings[0]) if embeddings else 1536
            return embeddings, self.collection_name(self.embedding_model, dim)
        except Exception as err:
            if not _embeddings_unsupported(err):
                raise
            logger.info("Embeddings unsupported for %s (%s); negative caching for 10m", self.name, err)
            _unsupported_embeddings[cache_key] = now
            return [self._local_embedding(text) for text in texts], FALLBACK_COLLECTION

    async def embed(self, texts: list[str]) -> list[list[float]]:
        embeddings, _ = await self.embed_with_collection(texts)
        return embeddings

    async def _create_completion(self, kwargs: dict):
        """Create a completion, adapting once or twice to parameters the model refuses."""
        model = kwargs["model"]
        if _needs_completion_tokens_param(self.name, model, self.base_url):
            kwargs["max_completion_tokens"] = kwargs.pop("max_tokens", None)
            kwargs.pop("temperature", None)

        for attempt in range(3):
            try:
                return await self.client.chat.completions.create(**kwargs)
            except (openai.BadRequestError, openai.UnprocessableEntityError) as err:
                text = (getattr(err, "message", "") or str(err)).lower()
                changed = False
                if "max_tokens" in text and "max_completion_tokens" in text and "max_tokens" in kwargs:
                    kwargs["max_completion_tokens"] = kwargs.pop("max_tokens")
                    changed = True
                elif "temperature" in text and "temperature" in kwargs:
                    kwargs.pop("temperature")
                    changed = True
                elif "stream_options" in text and "stream_options" in kwargs:
                    kwargs.pop("stream_options")
                    changed = True
                if not changed or attempt == 2:
                    raise

    async def chat(self, messages: list[Message], model: str | None, temperature: float, max_tokens: int) -> AsyncGenerator[str, None]:
        resolved_model = model or self.default_model
        if not resolved_model:
            raise ValueError("No model selected. Fetch available models from the provider and pick one.")
        stream = await self._create_completion(
            {
                "model": resolved_model,
                "messages": [{"role": message.role, "content": message.content} for message in messages],
                "temperature": temperature,
                "max_tokens": max_tokens,
                "stream": True,
            }
        )
        async for chunk in stream:
            if chunk.choices and chunk.choices[0].delta.content:
                yield chunk.choices[0].delta.content

    async def chat_stream(
        self,
        messages: list[dict],
        model: str | None,
        temperature: float,
        max_tokens: int,
        extra_body: dict | None = None,
    ) -> AsyncGenerator[dict, None]:
        resolved_model = model or self.default_model
        if not resolved_model:
            raise ValueError("No model selected. Fetch available models from the provider and pick one.")

        req_kwargs: dict = {
            "model": resolved_model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if extra_body:
            req_kwargs["extra_body"] = extra_body

        stream = await self._create_completion(req_kwargs)

        finish_reason = None
        async for chunk in stream:
            if chunk.choices:
                if chunk.choices[0].delta and chunk.choices[0].delta.content:
                    yield {"type": "text", "content": chunk.choices[0].delta.content}
                if chunk.choices[0].finish_reason:
                    finish_reason = chunk.choices[0].finish_reason
            if hasattr(chunk, "usage") and chunk.usage:
                yield {
                    "type": "usage",
                    "usage": {
                        "prompt_tokens": chunk.usage.prompt_tokens,
                        "completion_tokens": chunk.usage.completion_tokens,
                        "total_tokens": chunk.usage.total_tokens,
                    },
                }

        yield {"type": "done", "finish_reason": finish_reason or "stop"}

    async def agent(self, messages: list[dict], tools: list[dict], model: str | None, temperature: float, max_tokens: int):
        import json
        resolved_model = model or self.default_model
        if not resolved_model:
            raise ValueError("No model selected. Fetch available models from the provider and pick one.")
        stream = await self._create_completion(
            {
                "model": resolved_model,
                "messages": messages,
                "tools": tools,
                "temperature": temperature,
                "max_tokens": max_tokens,
                "stream": True,
            }
        )
        calls: dict[int, dict] = {}
        async for chunk in stream:
            if not chunk.choices:
                continue
            delta = chunk.choices[0].delta
            if delta.content:
                yield {"type": "text", "content": delta.content}
            for call in delta.tool_calls or []:
                entry = calls.setdefault(call.index, {"id": call.id, "name": "", "arguments": ""})
                entry["name"] += call.function.name or ""
                entry["arguments"] += call.function.arguments or ""
        for call in calls.values():
            try:
                args = json.loads(call["arguments"])
            except json.JSONDecodeError:
                args = {}
            yield {"type": "tool_request", "tool": call["name"], "args": args, "call_id": call["id"]}

    async def list_models(self) -> list[str]:
        try:
            response = await self.client.models.list()
            raw_models: list[str] = [m.id for m in response.data if hasattr(m, "id")]
            if self.name == "openai":
                excluded_prefixes = ("text-embedding", "whisper", "tts", "dall-e", "text-moderation", "babbage", "davinci", "gpt-image", "sora", "omni-moderation")
                chat_models = [m for m in raw_models if not any(m.startswith(p) for p in excluded_prefixes)]

                def sort_key(name: str):
                    if name.startswith(("gpt-6", "gpt-5", "gpt-4o", "o1", "o3", "o4", "gpt-4")):
                        return (0, name)
                    if "gpt" in name:
                        return (1, name)
                    return (2, name)

                chat_models.sort(key=sort_key)
                return chat_models or raw_models
            elif self.name == "gemini":
                cleaned = [m.replace("models/", "") for m in raw_models]
                cleaned = [m for m in cleaned if "gemini" in m.lower() and "embedding" not in m.lower()]
                cleaned.sort(reverse=True)
                return cleaned or raw_models
            raw_models.sort()
            return raw_models
        except Exception as err:
            logger.warning("Failed to list models for %s: %s", self.name, err)
            raise


# --------------------------------------------------------------------------- factory


_CACHE_MAX_SIZE = 16
_CACHE_TTL_SECONDS = 600.0  # 10 minutes
_provider_cache: dict[tuple[str, str | None, str], tuple[Provider, float]] = {}


def get_provider(name: str = "openai", api_key: str | None = None, custom_base_url: str | None = None) -> Provider:
    settings = get_settings()
    name = (name or "openai").lower()
    if name not in {"openai", "gemini", "mistral", "groq", "openrouter", "custom"}:
        raise ValueError(f"Unsupported provider: {name}")

    endpoints = {
        "gemini": "https://generativelanguage.googleapis.com/v1beta/openai/",
        "mistral": "https://api.mistral.ai/v1",
        "groq": "https://api.groq.com/openai/v1",
        "openrouter": "https://openrouter.ai/api/v1",
    }

    base_url = custom_base_url if (name == "custom" or custom_base_url) else endpoints.get(name)
    resolved_name = "custom" if (name == "custom" or custom_base_url) else name

    if resolved_name == "custom" and base_url:
        _validate_custom_url(base_url, settings.environment)
        resolved_api_key = api_key or getattr(settings, f"{resolved_name}_api_key", "") or "not-needed"
    else:
        resolved_api_key = api_key or getattr(settings, f"{resolved_name}_api_key", "")

    cache_key = (resolved_name, base_url, _key_sha256(resolved_api_key))
    now = time.monotonic()

    if cache_key in _provider_cache:
        cached_provider, ts = _provider_cache[cache_key]
        if now - ts < _CACHE_TTL_SECONDS:
            _provider_cache[cache_key] = (cached_provider, now)
            return cached_provider
        else:
            del _provider_cache[cache_key]

    provider = Provider(resolved_name, resolved_api_key, base_url)

    # Evict expired entries
    expired = [k for k, (_, ts) in _provider_cache.items() if now - ts >= _CACHE_TTL_SECONDS]
    for k in expired:
        del _provider_cache[k]

    # Evict oldest entry if capacity reached
    if len(_provider_cache) >= _CACHE_MAX_SIZE:
        oldest_key = next(iter(_provider_cache))
        del _provider_cache[oldest_key]

    _provider_cache[cache_key] = (provider, now)
    return provider


async def get_provider_async(name: str = "openai", api_key: str | None = None, custom_base_url: str | None = None) -> Provider:
    """get_provider without blocking the event loop on the DNS lookup used by the SSRF guard."""
    return await asyncio.to_thread(get_provider, name, api_key, custom_base_url)
