"""Tests for settings read from environment variables and `.env`, and which storage a lake uses."""

import logging
import sys
from pathlib import Path

import pytest

from dsc_datalake import AzureSettings, DataLake, StorageConfigError
from dsc_datalake.settings import Settings
from dsc_datalake.storage.local_storage import LocalStorage

CONNECTION = "DefaultEndpointsProtocol=https;AccountName=acct;AccountKey=c2VjcmV0;"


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
    assert settings.azure is None


def test_environment_variables_override_the_defaults(monkeypatch, tmp_path):
    monkeypatch.setenv("DSC_DATALAKE_ROOT", str(tmp_path))
    monkeypatch.setenv("DSC_DATALAKE_MAX_PARALLEL_FETCHES", "2")
    monkeypatch.setenv("DSC_DATALAKE_LOCK_TIMEOUT_SECONDS", "30")
    settings = Settings.from_environment()
    assert settings.root == tmp_path
    assert settings.max_parallel_fetches == 2
    assert settings.lock_timeout_seconds == 30.0


# ----- .env -----


def write_env(folder: Path, **values) -> Path:
    path = folder / ".env"
    path.write_text("".join(f"{name}={value}\n" for name, value in values.items()))
    return path


def test_the_env_file_is_read_and_real_variables_win(monkeypatch, tmp_path):
    env = write_env(
        tmp_path,
        DSC_DATALAKE_AZURE_CONTAINER="from-file",
        DSC_DATALAKE_AZURE_CONNECTION_STRING=CONNECTION,
        DSC_DATALAKE_MAX_PARALLEL_FETCHES="3",
        OTHER_TOOL_SECRET="ignored",
    )
    monkeypatch.setenv("DSC_DATALAKE_AZURE_CONTAINER", "from-environment")
    settings = Settings.from_environment(env)
    assert settings.azure.container == "from-environment"
    assert settings.azure.connection_string == CONNECTION
    assert settings.max_parallel_fetches == 3


def test_the_nearest_env_file_upwards_is_found(monkeypatch, tmp_path):
    write_env(tmp_path, DSC_DATALAKE_LOCK_TIMEOUT_SECONDS="7")
    inner = tmp_path / "project" / "notebooks"
    inner.mkdir(parents=True)
    monkeypatch.chdir(inner)
    monkeypatch.delenv("DSC_DATALAKE_ENV_FILE")
    assert Settings.from_environment().lock_timeout_seconds == 7.0


def test_the_data_lake_folders_env_is_read_from_anywhere(monkeypatch, tmp_path):
    from dsc_datalake import settings as settings_module

    project = tmp_path / "dsc-core" / "data-lake"
    project.mkdir(parents=True)
    write_env(project, DSC_DATALAKE_LOCK_TIMEOUT_SECONDS="7", DSC_DATALAKE_MAX_PARALLEL_FETCHES="2")
    notebooks = tmp_path / "dsc-core" / "tmp"
    notebooks.mkdir()
    monkeypatch.setattr(settings_module, "PROJECT_FOLDER", project)
    monkeypatch.delenv("DSC_DATALAKE_ENV_FILE")
    monkeypatch.chdir(notebooks)
    found = Settings.from_environment()
    assert found.lock_timeout_seconds == 7.0 and found.env_files == (project / ".env",)
    # A closer .env wins for what it sets; the data-lake folder's still fills in the rest.
    closer = write_env(notebooks, DSC_DATALAKE_LOCK_TIMEOUT_SECONDS="9")
    found = Settings.from_environment()
    assert found.lock_timeout_seconds == 9.0 and found.max_parallel_fetches == 2
    assert found.env_files == (project / ".env", closer)
    monkeypatch.chdir(project)  # the same file twice is read once
    assert Settings.from_environment().env_files == (project / ".env",)


def test_the_library_knows_its_own_folder():
    from dsc_datalake import settings as settings_module

    folder = settings_module._project_folder()
    assert folder is not None and (folder / "src" / "dsc_datalake" / "settings.py").is_file()


@pytest.fixture(scope="module")
def settings_seen_by_a_module_fixture():
    return Settings.from_environment()


def test_module_scoped_fixtures_never_see_the_developers_settings(
    settings_seen_by_a_module_fixture,
):
    import os

    assert settings_seen_by_a_module_fixture.azure is None
    assert settings_seen_by_a_module_fixture.env_files == ()
    assert not [name for name in os.environ if name.startswith("DSC_DATALAKE_AZURE_")]


def test_env_file_variable_picks_a_file_or_turns_reading_off(monkeypatch, tmp_path):
    env = write_env(tmp_path, DSC_DATALAKE_LOCK_TIMEOUT_SECONDS="9")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DSC_DATALAKE_ENV_FILE", "")
    assert Settings.from_environment().lock_timeout_seconds == 600.0
    monkeypatch.setenv("DSC_DATALAKE_ENV_FILE", str(env))
    assert Settings.from_environment().lock_timeout_seconds == 9.0
    monkeypatch.setenv("DSC_DATALAKE_ENV_FILE", str(tmp_path / "missing.env"))
    with pytest.raises(StorageConfigError, match="doesn't exist"):
        Settings.from_environment()


# ----- Azure settings -----


def azure_from(monkeypatch, **values):
    for name, value in values.items():
        monkeypatch.setenv(f"DSC_DATALAKE_AZURE_{name.upper()}", value)
    return Settings.from_environment().azure


def test_complete_azure_settings(monkeypatch):
    azure = azure_from(monkeypatch, container="dsc-lake", connection_string=CONNECTION)
    assert azure == AzureSettings(container="dsc-lake", connection_string=CONNECTION)
    azure = azure_from(
        monkeypatch,
        container="dsc-lake",
        connection_string="",
        account_url="https://acct.blob.core.windows.net",
        sas_token="?sv=2024&sig=abc",
        prefix="/research/",
    )
    assert azure.account_url == "https://acct.blob.core.windows.net" and azure.prefix == "research"


@pytest.mark.parametrize(
    "connection_string",
    [
        "defaultendpointsprotocol=https;accountname=acct;accountkey=c2VjcmV0;",  # any case
        "defaultendpointsprotocol=https; accountname=acct ;ACCOUNTKEY=c2VjcmV0",
        "UseDevelopmentStorage=true",  # Azurite's shortcut
        "usedevelopmentstorage=TRUE",
        "BlobEndpoint=https://acct.blob.core.windows.net;SharedAccessSignature=sv=2024&sig=x",
    ],
)
def test_connection_strings_the_sdk_accepts_are_accepted(monkeypatch, connection_string):
    azure = azure_from(monkeypatch, container="dsc-lake", connection_string=connection_string)
    assert azure.connection_string == connection_string


@pytest.mark.parametrize(
    ("values", "message"),
    [
        ({"connection_string": CONNECTION}, "CONTAINER is missing"),
        ({"container": "dsc-lake"}, "needs DSC_DATALAKE_AZURE_CONNECTION_STRING"),
        (
            {"container": "dsc-lake", "account_url": "https://a.blob.core.windows.net"},
            "exactly one",
        ),
        (
            {
                "container": "dsc-lake",
                "account_url": "https://a.blob.core.windows.net",
                "account_key": "k",
                "sas_token": "s",
            },
            "exactly one",
        ),
        (
            {"container": "dsc-lake", "connection_string": CONNECTION, "account_key": "k"},
            "not both",
        ),
        ({"container": "Bad_Name", "connection_string": CONNECTION}, "valid container name"),
        (
            {"container": "dsc-lake", "account_url": "a.blob.core.windows.net", "account_key": "k"},
            "https://",
        ),
        (
            {"container": "dsc-lake", "connection_string": CONNECTION, "prefix": "a/../b"},
            "plain folder",
        ),
        ({"container": "dsc-lake", "connection_string": CONNECTION, "acount_key": "k"}, "Unknown"),
        ({"container": "dsc-lake", "connection_string": "nonsense"}, "CONNECTION_STRING isn't"),
        ({"container": "dsc-lake", "connection_string": "AccountName=a"}, "no AccountKey"),
    ],
)
def test_incomplete_or_wrong_azure_settings_raise(monkeypatch, values, message):
    with pytest.raises(StorageConfigError, match=message):
        azure_from(monkeypatch, **values)


def test_secrets_never_show_in_repr(monkeypatch):
    azure = azure_from(
        monkeypatch,
        container="dsc-lake",
        account_url="https://acct.blob.core.windows.net",
        account_key="TOPSECRETKEY",
    )
    assert "TOPSECRETKEY" not in repr(azure) and "TOPSECRETKEY" not in repr(Settings(azure=azure))


# ----- Which storage a lake uses -----


def selected(caplog):
    return [r for r in caplog.records if getattr(r, "event", "") == "storage_selected"]


def test_no_azure_settings_keep_the_lake_on_disk(monkeypatch, tmp_path, caplog):
    monkeypatch.setenv("DSC_DATALAKE_ROOT", str(tmp_path / "lake"))
    with caplog.at_level(logging.INFO, logger="dsc_datalake"):
        lake = DataLake(add_built_in_datasets=False)
    assert isinstance(lake.storage, LocalStorage) and lake.storage.root == tmp_path / "lake"
    assert selected(caplog)[0].reason == "no Azure settings"


def test_an_explicit_root_or_storage_wins_over_azure_settings(monkeypatch, tmp_path, caplog):
    azure_from(monkeypatch, container="dsc-lake", connection_string=CONNECTION)
    with caplog.at_level(logging.INFO, logger="dsc_datalake"):
        by_root = DataLake(tmp_path / "lake", add_built_in_datasets=False)
        given = LocalStorage(tmp_path / "other")
        by_storage = DataLake(storage=given, add_built_in_datasets=False)
    assert isinstance(by_root.storage, LocalStorage) and by_root.settings.azure is None
    assert by_storage.storage is given
    assert [r.reason for r in selected(caplog)] == ["root given", "storage given"]


def test_an_explicit_root_or_storage_wins_even_over_broken_azure_settings(monkeypatch, tmp_path):
    monkeypatch.setenv("DSC_DATALAKE_AZURE_CONNECTION_STRING", CONNECTION)  # no container
    with pytest.raises(StorageConfigError):
        DataLake(add_built_in_datasets=False)
    by_root = DataLake(tmp_path / "lake", add_built_in_datasets=False)
    by_storage = DataLake(storage=LocalStorage(tmp_path / "other"), add_built_in_datasets=False)
    assert isinstance(by_root.storage, LocalStorage) and by_root.storage.root == tmp_path / "lake"
    assert by_root.settings.azure is None and by_storage.settings.azure is None


def test_the_log_names_the_env_files_read(monkeypatch, tmp_path, caplog):
    env = write_env(tmp_path, DSC_DATALAKE_ROOT=str(tmp_path / "lake"))
    monkeypatch.setenv("DSC_DATALAKE_ENV_FILE", str(env))
    with caplog.at_level(logging.INFO, logger="dsc_datalake"):
        DataLake(add_built_in_datasets=False)
    record = selected(caplog)[0]
    assert record.env_files == [str(env)] and str(env) in record.getMessage()


def test_partial_azure_settings_never_fall_back_to_disk(monkeypatch, tmp_path):
    monkeypatch.setenv("DSC_DATALAKE_ROOT", str(tmp_path / "lake"))
    monkeypatch.setenv("DSC_DATALAKE_AZURE_CONNECTION_STRING", CONNECTION)
    with pytest.raises(StorageConfigError, match="CONTAINER is missing"):
        DataLake(add_built_in_datasets=False)
    assert not (tmp_path / "lake").exists()


def test_azure_settings_without_the_sdk_say_how_to_install_it(monkeypatch, tmp_path):
    monkeypatch.setitem(sys.modules, "dsc_datalake.storage.azure_blob_storage", None)
    settings = Settings(
        root=tmp_path / "lake",
        azure=AzureSettings(container="dsc-lake", connection_string=CONNECTION),
    )
    with pytest.raises(StorageConfigError, match="--extra azure"):
        DataLake(settings=settings, add_built_in_datasets=False)
    assert not (tmp_path / "lake").exists()


def test_storage_selection_is_explicit_in_normal_configuration(tmp_path, monkeypatch):
    monkeypatch.delenv("DSC_DATALAKE_ROOT", raising=False)
    assert not Settings.from_environment(env_file=[], azure=False).storage_explicitly_configured
    monkeypatch.setenv("DSC_DATALAKE_ROOT", str(tmp_path))
    assert Settings.from_environment(env_file=[], azure=False).storage_explicitly_configured
