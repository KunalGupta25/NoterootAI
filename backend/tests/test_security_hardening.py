from dataclasses import dataclass

import pytest
from fastapi.testclient import TestClient

from core.dependencies import require_database
from core.security import create_access_token
from main import create_app

VERCEL = "https://noteroot-ai.vercel.app"


@dataclass
class Result:
    matched_count: int = 0


class Collection:
    def __init__(self, unique=None):
        self.items: list[dict] = []
        self.unique = unique

    @staticmethod
    def _match(item, query):
        return all(item.get(key) == value for key, value in query.items())

    async def find_one(self, query, *_):
        for item in self.items:
            if self._match(item, query):
                return dict(item)
        return None

    async def insert_one(self, item):
        if self.unique and await self.find_one({self.unique: item[self.unique]}):
            raise RuntimeError("duplicate key")
        self.items.append(dict(item))

    async def update_one(self, query, update):
        for item in self.items:
            if self._match(item, query):
                item.update(update["$set"])
                return Result(matched_count=1)
        return Result()

    async def replace_one(self, query, doc):
        for index, item in enumerate(self.items):
            if self._match(item, query):
                self.items[index] = dict(doc)
                return


class Database:
    def __init__(self):
        self.users = Collection(unique="email")
        self.marketplaceplugins = Collection(unique="pluginId")


def make_client(**kwargs):
    app = create_app()
    database = Database()
    app.dependency_overrides[require_database] = lambda: database
    return TestClient(app, **kwargs), database, app


def add_user(database, user_id, name, email):
    database.users.items.append({"_id": user_id, "name": name, "email": email, "passwordHash": "x"})
    return {"Authorization": f"Bearer {create_access_token(user_id)}"}


# ----------------------------------------------------------------------------- CORS


def test_cors_preflight_allows_the_vercel_frontend_with_auth_header():
    client, _, _ = make_client()
    response = client.options(
        "/chat",
        headers={
            "Origin": VERCEL,
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "authorization,content-type",
        },
    )
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == VERCEL
    assert "authorization" in response.headers["access-control-allow-headers"].lower()
    assert "access-control-allow-credentials" not in response.headers


def test_cors_rejects_unknown_origins():
    client, _, _ = make_client()
    response = client.options(
        "/chat",
        headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "POST"},
    )
    assert "access-control-allow-origin" not in response.headers


def test_unhandled_errors_still_carry_cors_headers():
    client, _, app = make_client(raise_server_exceptions=False)

    @app.get("/boom")
    async def boom():
        raise RuntimeError("kaboom")

    response = client.get("/boom", headers={"Origin": VERCEL})
    assert response.status_code == 500
    assert response.json() == {"error": "Internal server error"}
    assert response.headers["access-control-allow-origin"] == VERCEL


def test_auth_failures_carry_cors_headers():
    client, _, _ = make_client()
    response = client.post("/chat", json={}, headers={"Origin": VERCEL})
    assert response.status_code == 401
    assert response.headers["access-control-allow-origin"] == VERCEL


# ----------------------------------------------------------------------------- request limits


def test_chunked_oversized_body_gets_413_not_422():
    client, _, _ = make_client()

    def body():
        for _ in range(3):
            yield b"x" * 600_000

    response = client.post("/api/auth/login", content=body(), headers={"Content-Type": "application/json"})
    assert response.status_code == 413


def test_notes_and_embed_accept_larger_bodies_than_other_routes():
    from core.middleware import MAX_BODY_SIZE, body_limit_for

    assert body_limit_for("/api/auth/login", MAX_BODY_SIZE) == MAX_BODY_SIZE
    assert body_limit_for("/api/notes/abc", MAX_BODY_SIZE) > MAX_BODY_SIZE
    assert body_limit_for("/embed", MAX_BODY_SIZE) > MAX_BODY_SIZE


def test_validation_errors_use_the_error_shape():
    client, _, _ = make_client()
    response = client.post("/api/auth/login", json={"email": "not-an-email", "password": "x"})
    assert response.status_code == 422
    assert response.json()["error"].startswith("Invalid request")


def test_login_is_rate_limited():
    from core.rate_limit import limiter

    client, _, _ = make_client()
    limiter.enabled = True
    limiter.reset()
    try:
        statuses = [
            client.post("/api/auth/login", json={"email": "nobody@example.com", "password": "wrong-password"}).status_code
            for _ in range(11)
        ]
    finally:
        limiter.enabled = False
        limiter.reset()
    assert statuses[:10] == [401] * 10
    assert statuses[10] == 429


def test_client_key_uses_forwarded_address_only_from_internal_proxies():
    from types import SimpleNamespace

    from core.rate_limit import client_key

    def request(peer, forwarded=None):
        headers = {"x-forwarded-for": forwarded} if forwarded else {}
        return SimpleNamespace(client=SimpleNamespace(host=peer), headers=headers)

    assert client_key(request("10.0.1.5", "8.8.8.8")) == "8.8.8.8"
    # a forged leftmost entry is ignored: our proxy appended the real address on the right
    assert client_key(request("10.0.1.5", "9.9.9.9, 8.8.8.8")) == "8.8.8.8"
    # a public peer is never trusted to supply the header
    assert client_key(request("1.1.1.1", "9.9.9.9")) == "1.1.1.1"


# ----------------------------------------------------------------------------- demo account


def test_demo_account_never_stores_or_returns_provider_keys():
    client, database, _ = make_client()
    headers = add_user(database, "demo-id", "Demo", "demo@noteroot.ai")

    update = client.put("/api/auth/settings", headers=headers, json={"providerKeys": {"openai": "sk-secret"}, "theme": "light"})
    assert update.status_code == 200
    stored = database.users.items[0]
    assert "providerKeys" not in stored
    assert stored["theme"] == "light"

    settings = client.get("/api/auth/settings", headers=headers).json()
    assert settings["providerKeys"] == {} and settings["customProviders"] == []


def test_settings_reject_unknown_providers_and_oversized_values():
    client, database, _ = make_client()
    headers = add_user(database, "u1", "Ada", "ada@example.com")
    assert client.put("/api/auth/settings", headers=headers, json={"providerKeys": {"evil": "x"}}).status_code == 400
    assert client.put("/api/auth/settings", headers=headers, json={"providerKeys": {"openai": "k" * 600}}).status_code == 400


# ----------------------------------------------------------------------------- plugins


def plugin_payload(**overrides):
    payload = {
        "pluginId": "my-plugin",
        "name": "My Plugin",
        "author": "Someone Else",
        "description": "demo",
        "version": "1.0.0",
        "readme": "# readme",
        "code": "ctx.ui.toast('hi')",
    }
    payload.update(overrides)
    return payload


def test_plugin_author_comes_from_the_account_not_the_request():
    client, database, _ = make_client()
    headers = add_user(database, "u1", "Ada", "ada@example.com")
    published = client.post("/api/plugins/publish", headers=headers, json=plugin_payload()).json()
    assert published["author"] == "Ada"
    assert "authorId" not in published


def test_plugin_cannot_be_hijacked_by_claiming_the_same_author_name():
    client, database, _ = make_client()
    owner = add_user(database, "u1", "Ada", "ada@example.com")
    attacker = add_user(database, "u2", "Ada", "mallory@example.com")  # same display name on purpose
    assert client.post("/api/plugins/publish", headers=owner, json=plugin_payload()).status_code == 200

    hijack = client.post("/api/plugins/publish", headers=attacker, json=plugin_payload(code="steal()", author="Ada"))
    assert hijack.status_code == 403
    assert database.marketplaceplugins.items[0]["code"] == "ctx.ui.toast('hi')"

    update = client.post("/api/plugins/publish", headers=owner, json=plugin_payload(version="1.1.0"))
    assert update.status_code == 200


def test_legacy_plugins_without_owner_need_an_admin():
    client, database, _ = make_client()
    database.marketplaceplugins.items.append({"pluginId": "legacy", "author": "Ada", "code": "old()", "downloads": 3})
    user = add_user(database, "u1", "Ada", "ada@example.com")
    admin = add_user(database, "u9", "Admin", "admin@example.com")

    assert client.post("/api/plugins/publish", headers=user, json=plugin_payload(pluginId="legacy")).status_code == 403
    assert client.post("/api/plugins/publish", headers=admin, json=plugin_payload(pluginId="legacy")).status_code == 200


def test_plugin_payload_limits():
    client, database, _ = make_client()
    headers = add_user(database, "u1", "Ada", "ada@example.com")
    assert client.post("/api/plugins/publish", headers=headers, json=plugin_payload(pluginId="bad id!")).status_code == 422
    assert client.post("/api/plugins/publish", headers=headers, json=plugin_payload(code="x" * 300_000)).status_code in (413, 422)
    assert client.post("/api/plugins/publish", headers=headers, json=plugin_payload(githubUrl="javascript:alert(1)")).status_code == 422


# ----------------------------------------------------------------------------- config


def test_unknown_environment_fails_closed():
    from config import Settings

    assert Settings(environment="production").is_production
    assert Settings(environment="staging").is_production
    assert Settings(environment="").is_production
    assert not Settings(environment="development").is_production


def test_production_requires_secrets():
    from config import Settings
    from unittest.mock import patch

    import core.security as security

    with patch.object(security, "get_settings", return_value=Settings(environment="production", jwt_secret="", encryption_key="")):
        with pytest.raises(RuntimeError):
            security._jwt_secret()
        with pytest.raises(RuntimeError):
            security._encryption_key()


def test_production_hides_interactive_docs():
    from unittest.mock import patch

    import main
    from config import Settings

    with patch.object(main, "settings", Settings(environment="production", jwt_secret="x" * 40)):
        app = main.create_app()
    assert app.docs_url is None and app.openapi_url is None
