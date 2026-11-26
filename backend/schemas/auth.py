from typing import Any

from pydantic import BaseModel, EmailStr, Field

BUILTIN_PROVIDER_IDS = {"openai", "gemini", "mistral", "groq", "openrouter"}


class Credentials(BaseModel):
    name: str = Field(default="", max_length=100)
    email: EmailStr
    password: str = Field(max_length=256)


class LoginCredentials(BaseModel):
    email: EmailStr
    password: str = Field(max_length=256)


class SettingsUpdate(BaseModel):
    provider_keys: dict[str, str] | None = Field(default=None, alias="providerKeys")
    custom_providers: list[dict[str, Any]] | None = Field(default=None, alias="customProviders", max_length=30)
    plugin_settings: dict[str, Any] | None = Field(default=None, alias="pluginSettings")
    installed_community_plugins: list[str] | None = Field(default=None, alias="installedCommunityPlugins", max_length=100)
    theme: str | None = Field(default=None, max_length=20)
    active_provider: str | None = Field(default=None, alias="activeProvider", max_length=100)

    model_config = {"populate_by_name": True}
