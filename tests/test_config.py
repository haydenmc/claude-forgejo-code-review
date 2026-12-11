from __future__ import annotations

import os

import pytest
from pydantic import ValidationError

from forgejo_reviewer.config import Settings, load_settings

REQUIRED = {
    "REVIEWER_FORGEJO_URL": "https://git.example.test/",
    "REVIEWER_FORGEJO_TOKEN": "tok",
    "REVIEWER_WEBHOOK_SECRET": "sec",
}


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in list(os.environ):
        if name.startswith("REVIEWER_"):
            monkeypatch.delenv(name)


def test_everything_comes_from_the_environment(monkeypatch):
    for name, value in REQUIRED.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("REVIEWER_REPOS", "alice/app, bob/* ,")
    monkeypatch.setenv("REVIEWER_MAX_TURNS", "12")
    monkeypatch.setenv("REVIEWER_REVIEW_DRAFTS", "true")
    settings = load_settings()
    assert settings.forgejo_url == "https://git.example.test"
    assert settings.repos == ["alice/app", "bob/*"]
    assert settings.max_turns == 12 and settings.review_drafts is True
    assert settings.forgejo_token.get_secret_value() == "tok"


def test_secrets_are_removed_from_the_environment_after_loading(monkeypatch):
    for name, value in REQUIRED.items():
        monkeypatch.setenv(name, value)
    load_settings()
    assert "REVIEWER_FORGEJO_TOKEN" not in os.environ
    assert "REVIEWER_WEBHOOK_SECRET" not in os.environ
    assert "REVIEWER_FORGEJO_URL" in os.environ


def test_missing_required_settings_fail(monkeypatch):
    monkeypatch.setenv("REVIEWER_FORGEJO_URL", "https://git.example.test")
    with pytest.raises(ValidationError):
        Settings()


def test_config_file_is_read_and_the_environment_overrides_it(monkeypatch, tmp_path):
    config = tmp_path / "config.toml"
    config.write_text(
        'forgejo_url = "https://file.example.test"\nforgejo_token = "file-token"\n'
        'webhook_secret = "file-secret"\nrepos = ["alice/app"]\nmodel = "from-file"\n'
        "max_turns = 5\n"
    )
    monkeypatch.setenv("REVIEWER_CONFIG_FILE", str(config))
    monkeypatch.setenv("REVIEWER_MODEL", "from-env")
    settings = load_settings()
    assert settings.forgejo_url == "https://file.example.test"
    assert settings.repos == ["alice/app"]
    assert settings.max_turns == 5
    assert settings.model == "from-env"


def test_repo_allow_list(tmp_path):
    settings = Settings(
        forgejo_url="x", forgejo_token="t", webhook_secret="s", repos=["Alice/App", "bob/*"]
    )
    assert settings.repo_allowed("alice/app")
    assert settings.repo_allowed("Bob/Anything")
    assert not settings.repo_allowed("alice/other")
    assert not settings.repo_allowed("carol/app")
    empty = Settings(forgejo_url="x", forgejo_token="t", webhook_secret="s")
    assert not empty.repo_allowed("alice/app")


def test_review_trigger_defaults_to_always_and_is_validated(monkeypatch):
    for name, value in REQUIRED.items():
        monkeypatch.setenv(name, value)
    assert Settings().review_trigger == "always"
    monkeypatch.setenv("REVIEWER_REVIEW_TRIGGER", "requested")
    assert Settings().review_trigger == "requested"
    monkeypatch.setenv("REVIEWER_REVIEW_TRIGGER", "sometimes")
    with pytest.raises(ValidationError):
        Settings()
