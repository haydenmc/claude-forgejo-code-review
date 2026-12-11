"""Settings, read from REVIEWER_* environment variables with an optional TOML file underneath."""

from __future__ import annotations

import fnmatch
import os
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import (
    BaseSettings,
    NoDecode,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    TomlConfigSettingsSource,
)

ENV_PREFIX = "REVIEWER_"
CONFIG_FILE_ENV = "REVIEWER_CONFIG_FILE"
# Removed from the process environment once loaded, so the agent subprocess never inherits them.
SECRET_ENV_VARS = ("REVIEWER_FORGEJO_TOKEN", "REVIEWER_WEBHOOK_SECRET")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix=ENV_PREFIX, extra="ignore")

    # Forgejo
    forgejo_url: str
    """Base URL of the Forgejo server, e.g. https://git.example.com"""
    forgejo_token: SecretStr
    """Access token of the bot account."""
    webhook_secret: SecretStr
    """Secret configured on the Forgejo webhook."""
    bot_username: str | None = None
    """Bot account login. Looked up from the token when unset."""
    repos: Annotated[list[str], NoDecode] = Field(default_factory=list)
    """Repositories to review, as owner/name. Shell-style wildcards allowed (owner/*)."""

    # Review behaviour
    review_trigger: Literal["always", "requested"] = "always"
    """always: review every pull request. requested: only those the bot is requested on."""
    review_drafts: bool = False
    model: str = "claude-sonnet-5-5"
    max_turns: int = 40
    max_budget_usd: float = 2.0
    max_diff_bytes: int = 200_000
    max_jobs_per_pr_per_day: int = 30
    job_timeout_seconds: int = 1800

    # Service
    host: str = "0.0.0.0"
    port: int = 8080
    data_dir: Path = Path("/data")
    debounce_seconds: float = 20.0
    max_concurrent_jobs: int = 2
    log_level: str = "INFO"

    @field_validator("repos", mode="before")
    @classmethod
    def _split_repos(cls, value: object) -> object:
        if isinstance(value, str):
            return [part.strip() for part in value.split(",") if part.strip()]
        return value

    @field_validator("forgejo_url")
    @classmethod
    def _strip_slash(cls, value: str) -> str:
        return value.rstrip("/")

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        sources: list[PydanticBaseSettingsSource] = [init_settings, env_settings]
        config_file = os.environ.get(CONFIG_FILE_ENV)
        if config_file:
            sources.append(TomlConfigSettingsSource(settings_cls, toml_file=config_file))
        return tuple(sources)

    def repo_allowed(self, full_name: str) -> bool:
        name = full_name.lower()
        return any(fnmatch.fnmatchcase(name, pattern.lower()) for pattern in self.repos)

    @property
    def db_path(self) -> Path:
        return self.data_dir / "reviewer.db"

    @property
    def repos_dir(self) -> Path:
        return self.data_dir / "repos"

    @property
    def worktrees_dir(self) -> Path:
        return self.data_dir / "worktrees"


def load_settings() -> Settings:
    settings = Settings()  # type: ignore[call-arg]
    for name in SECRET_ENV_VARS:
        os.environ.pop(name, None)
    return settings
