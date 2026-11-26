from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict

# Anything not listed here is treated as production. Unknown / missing ENVIRONMENT
# values therefore fail closed (strict secrets, SSRF guard on) instead of open.
_DEV_ENVIRONMENTS = {"development", "dev", "local", "test", "testing"}

LOCALHOST_ORIGIN_REGEX = r"^https?://(localhost|127\.0\.0\.1)(:[0-9]+)?$"


class Settings(BaseSettings):
    app_name: str = "NoteRootAI Backend"
    environment: str = "production"
    port: int = 8000
    mongodb_uri: str = ""
    mongodb_db_name: str = "noterootai"
    database_max_pool_size: int = 5
    neo4j_uri: str = ""
    neo4j_username: str = ""
    neo4j_password: str = ""
    neo4j_database: str = ""
    neo4j_max_connection_pool_size: int = 5
    jwt_secret: str = ""
    encryption_key: str = ""

    # CORS. CLIENT_ORIGINS is a comma-separated list of exact origins (scheme + host,
    # no path, no trailing slash). CORS_ORIGIN_REGEX optionally allows patterns such as
    # Vercel preview deployments, e.g. ^https://noteroot-ai(-[a-z0-9-]+)?\.vercel\.app$
    client_origins: str = "http://localhost:5173,http://localhost:3000,https://noteroot-ai.vercel.app"
    cors_origin_regex: str = ""

    default_provider: str = "openai"
    default_embedding_model: str = "text-embedding-3-small"
    openai_api_key: str = ""
    gemini_api_key: str = ""
    mistral_api_key: str = ""
    groq_api_key: str = ""
    openrouter_api_key: str = ""
    web_search_provider: str = ""
    tavily_api_key: str = ""
    brave_api_key: str = ""
    searxng_url: str = ""

    # Rate limiting (in-memory, per worker). Disable only in tests.
    rate_limit_enabled: bool = True

    # Comma-separated account emails that may manage marketplace plugins owned by others
    # (and legacy plugins that predate ownership tracking).
    plugin_admin_emails: str = ""
    # Shared demo accounts: provider keys are never stored on / returned by the server.
    demo_account_emails: str = "demo@noteroot.ai"

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    @property
    def is_production(self) -> bool:
        return self.environment.strip().lower() not in _DEV_ENVIRONMENTS

    @property
    def cors_origins(self) -> list[str]:
        return [origin.strip().rstrip("/") for origin in self.client_origins.split(",") if origin.strip()]

    @property
    def effective_cors_origin_regex(self) -> str | None:
        configured = self.cors_origin_regex.strip()
        if configured:
            return configured
        # Local development convenience only; never enabled in production.
        return None if self.is_production else LOCALHOST_ORIGIN_REGEX

    @property
    def plugin_admins(self) -> set[str]:
        return {email.strip().lower() for email in self.plugin_admin_emails.split(",") if email.strip()}

    @property
    def demo_accounts(self) -> set[str]:
        return {email.strip().lower() for email in self.demo_account_emails.split(",") if email.strip()}


@lru_cache
def get_settings() -> Settings:
    return Settings()
