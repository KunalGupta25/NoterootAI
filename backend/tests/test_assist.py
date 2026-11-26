import asyncio
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from core.security import require_user_id
from main import create_app
from schemas.ai import SearchResponse, SearchResult

PROVIDER_PATCH = "routers.ai.get_provider_async"


def get_test_client(authenticated: bool = True):
    app = create_app()
    if authenticated:
        app.dependency_overrides[require_user_id] = lambda: "user-1"
    return TestClient(app)


def provider_patch(mock_provider):
    return patch(PROVIDER_PATCH, new_callable=AsyncMock, return_value=mock_provider)


def test_assist_capabilities():
    client = get_test_client(authenticated=False)
    resp = client.get("/assist/capabilities")
    assert resp.status_code == 200
    data = resp.json()
    assert "web_available" in data


@pytest.mark.parametrize(
    "path,body",
    [
        ("/assist", {"messages": [{"role": "user", "content": "hi"}], "api_key": "k"}),
        ("/chat", {"messages": [{"role": "user", "content": "hi"}], "api_key": "k"}),
        ("/agent", {"messages": [{"role": "user", "content": "hi"}], "api_key": "k"}),
        ("/models", {"provider": "openai", "api_key": "k"}),
        ("/embed", {"note_id": "n", "title": "t", "content": "c", "api_key": "k"}),
        ("/embed/bulk", {"notes": []}),
        ("/search", {"query": "q", "api_key": "k"}),
        ("/suggest", {"note_id": "n", "title": "t", "content": "c", "api_key": "k"}),
    ],
)
def test_ai_endpoints_require_authentication(path, body):
    client = get_test_client(authenticated=False)
    resp = client.post(path, json=body)
    assert resp.status_code == 401
    assert resp.json() == {"error": "Authentication required"}


def test_assist_basic_streaming():
    client = get_test_client()

    async def mock_stream(*args, **kwargs):
        yield {"type": "text", "content": "Assistant "}
        yield {"type": "text", "content": "reply."}
        yield {
            "type": "usage",
            "usage": {"prompt_tokens": 15, "completion_tokens": 4, "total_tokens": 19},
        }

    mock_provider = AsyncMock()
    mock_provider.chat_stream = mock_stream

    with provider_patch(mock_provider), \
         patch("services.ai_service.get_provider", return_value=mock_provider):
        resp = client.post(
            "/assist",
            json={
                "messages": [
                    {"role": "system", "content": "You are NoteRoot assistant."},
                    {"role": "user", "content": "Hello!"},
                ],
                "mode": "chat",
                "provider": "openai",
                "api_key": "test-key",
                "model": "test-model",
            },
        )
        assert resp.status_code == 200
        content = resp.text
        assert "data: " in content
        assert '"type": "meta"' in content
        assert '"content": "Assistant "' in content
        assert '"content": "reply."' in content
        assert '"type": "usage"' in content
        assert "data: [DONE]" in content


def test_assist_with_web_search():
    client = get_test_client()

    captured_messages = []

    async def mock_stream(messages, *args, **kwargs):
        captured_messages.extend(messages)
        yield {"type": "text", "content": "Web aware reply."}

    mock_provider = AsyncMock()
    mock_provider.chat_stream = mock_stream

    mock_web_results = [
        {
            "title": "Python 3.12 Release Notes",
            "url": "https://python.org/doc/3.12",
            "snippet": "New features include isolated subinterpreters.",
        }
    ]

    with provider_patch(mock_provider), \
         patch("services.ai_service.get_provider", return_value=mock_provider), \
         patch("services.web_search.web_search_service.is_available", return_value=True), \
         patch("services.web_search.web_search_service.search", new_callable=AsyncMock, return_value=mock_web_results):

        resp = client.post(
            "/assist",
            json={
                "messages": [
                    {"role": "user", "content": "What is new in Python 3.12 today?"},
                ],
                "mode": "chat",
                "provider": "openai",
                "api_key": "test-key",
                "model": "test-model",
                "web": {"enabled": True, "max_results": 2},
            },
        )

        assert resp.status_code == 200
        assert "Python 3.12 Release Notes" in resp.text
        # Verify prompt had the web block injected
        user_msg = next((m for m in captured_messages if m["role"] == "user"), None)
        assert user_msg is not None
        assert "<web n=\"1\"" in user_msg["content"]
        assert "https://python.org/doc/3.12" in user_msg["content"]


def test_assist_with_vault_searches_only_the_callers_notes():
    client = get_test_client()

    captured_messages = []

    async def mock_stream(messages, *args, **kwargs):
        captured_messages.extend(messages)
        yield {"type": "text", "content": "Vault aware reply."}

    mock_provider = AsyncMock()
    mock_provider.chat_stream = mock_stream

    mock_search_resp = SearchResponse(
        results=[
            SearchResult(
                note_id="note_999",
                title="Project Architecture",
                excerpt="The database schema uses Neo4j for graphs and MongoDB for state.",
                score=0.88,
                tags=["architecture"],
            )
        ]
    )

    with provider_patch(mock_provider), \
         patch("services.ai_service.get_provider", return_value=mock_provider), \
         patch("services.ai_service.search_notes", new_callable=AsyncMock, return_value=mock_search_resp) as search:

        resp = client.post(
            "/assist",
            json={
                "messages": [
                    {"role": "user", "content": "Did I write about database schema in my notes?"},
                ],
                "mode": "chat",
                "provider": "openai",
                "api_key": "test-key",
                "model": "test-model",
                "vault": {"enabled": True, "top_k": 3, "min_score": 0.5},
            },
        )

        assert resp.status_code == 200
        assert "Project Architecture" in resp.text
        assert search.await_args.args[1] == "user-1"  # the authenticated user id scopes the search
        user_msg = next((m for m in captured_messages if m["role"] == "user"), None)
        assert user_msg is not None
        assert '<vault title="Project Architecture" id="note_999">' in user_msg["content"]


def test_assist_error_resilience():
    client = get_test_client()

    async def mock_error_stream(*args, **kwargs):
        raise RuntimeError("Provider connection failed")
        yield  # make it a generator

    mock_provider = AsyncMock()
    mock_provider.chat_stream = mock_error_stream

    with provider_patch(mock_provider), \
         patch("services.ai_service.get_provider", return_value=mock_provider):

        resp = client.post(
            "/assist",
            json={
                "messages": [{"role": "user", "content": "Help me."}],
                "mode": "chat",
                "provider": "openai",
                "api_key": "test-key",
                "model": "test-model",
            },
        )

        assert resp.status_code == 200
        text = resp.text
        assert '"type": "error"' in text
        assert "Provider connection failed" in text
        assert "data: [DONE]" in text


def test_keepalive_survives_a_slow_first_token():
    """A quiet provider (reasoning model) must get keep-alive ticks, not a cancelled stream."""
    from services import ai_service

    async def slow_stream():
        await asyncio.sleep(0.25)
        yield {"type": "text", "content": "finally"}

    async def run():
        return [item async for item in ai_service.with_keepalive(slow_stream(), interval=0.05)]

    seen = asyncio.run(run())
    assert None in seen  # at least one keep-alive tick while waiting
    assert {"type": "text", "content": "finally"} in seen


def test_keepalive_propagates_source_errors():
    from services import ai_service

    async def failing_stream():
        yield {"type": "text", "content": "partial"}
        raise RuntimeError("boom")

    async def run():
        return [item async for item in ai_service.with_keepalive(failing_stream(), interval=0.05)]

    with pytest.raises(RuntimeError, match="boom"):
        asyncio.run(run())
