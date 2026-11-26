import ipaddress

from fastapi import Request
from slowapi import Limiter

from config import get_settings


def _is_internal(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    return ip.is_private or ip.is_loopback or ip.is_link_local


def client_key(request: Request) -> str:
    """Identify the visitor, not the reverse proxy.

    When the TCP peer is an internal address (Traefik on the Docker network) the visitor is the
    right-most non-internal entry of X-Forwarded-For: that entry was appended by our own proxy, so a
    client cannot forge it by sending its own header. Direct connections use the peer address.
    """
    peer = request.client.host if request.client else ""
    if peer and _is_internal(peer):
        forwarded = request.headers.get("x-forwarded-for", "")
        for candidate in reversed([part.strip() for part in forwarded.split(",")]):
            if candidate and not _is_internal(candidate):
                return candidate
    return peer or "unknown"

# In-memory limits, per worker (the Dokploy deployment runs a single worker). The real client
# address is restored by uvicorn's proxy-headers handling (see FORWARDED_ALLOW_IPS in the Dockerfile),
# so limits apply per visitor instead of per reverse-proxy.
# For a shared limit across several instances, configure a Redis-backed storage_uri.
limiter = Limiter(
    key_func=client_key,
    default_limits=["300/minute"],
    enabled=get_settings().rate_limit_enabled,
)

# Reusable per-route limits
AUTH_LOGIN_LIMIT = "10/minute"
AUTH_SIGNUP_LIMIT = "5/minute"
CHAT_LIMIT = "40/minute"
ASSIST_LIMIT = "60/minute"
AGENT_LIMIT = "90/minute"
MODELS_LIMIT = "20/minute"
EMBED_LIMIT = "120/minute"
EMBED_BULK_LIMIT = "6/minute"
SEARCH_LIMIT = "60/minute"
SUGGEST_LIMIT = "40/minute"
