"""Tests for settings read from environment variables."""

from pathlib import Path

from dsc_datalake.settings import Settings


def test_defaults_when_nothing_is_set(monkeypatch):
    for name in [
        "DSC_DATALAKE_ROOT",
        "DSC_DATALAKE_MAX_PARALLEL_FETCHES",
        "DSC_DATALAKE_LOCK_TIMEOUT_SECONDS",
    ]:
        monkeypatch.delenv(name, raising=False)
    settings = Settings.from_environment()
    assert settings.root == Path.home() / "lake-data"
    assert settings.max_parallel_fetches == 4
    assert settings.lock_timeout_seconds == 600.0


def test_environment_variables_override_the_defaults(monkeypatch, tmp_path):
    monkeypatch.setenv("DSC_DATALAKE_ROOT", str(tmp_path))
    monkeypatch.setenv("DSC_DATALAKE_MAX_PARALLEL_FETCHES", "2")
    monkeypatch.setenv("DSC_DATALAKE_LOCK_TIMEOUT_SECONDS", "30")
    settings = Settings.from_environment()
    assert settings.root == tmp_path
    assert settings.max_parallel_fetches == 2
    assert settings.lock_timeout_seconds == 30.0
