from pydantic import BaseModel, Field, field_validator


class PluginPublishRequest(BaseModel):
    plugin_id: str = Field(alias="pluginId", min_length=2, max_length=64, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
    name: str = Field(min_length=1, max_length=100)
    # Display name only. Ownership is bound to the authenticated account, never to this value.
    author: str = Field(default="", max_length=100)
    description: str = Field(default="", max_length=500)
    version: str = Field(min_length=1, max_length=32)
    github_url: str | None = Field(default=None, alias="githubUrl", max_length=300)
    readme: str = Field(min_length=1, max_length=50_000)
    code: str = Field(min_length=1, max_length=262_144)

    model_config = {"populate_by_name": True}

    @field_validator("github_url")
    @classmethod
    def _https_only(cls, value: str | None) -> str | None:
        if value and not value.lower().startswith("https://"):
            raise ValueError("githubUrl must start with https://")
        return value
