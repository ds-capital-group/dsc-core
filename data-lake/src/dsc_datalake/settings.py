"""Settings for the data lake, read from environment variables and a `.env` file.

DSC_DATALAKE_ROOT                   folder where all data is stored (default ~/lake-data)
DSC_DATALAKE_MAX_PARALLEL_FETCHES   how many keys are fetched at the same time (default 4)
DSC_DATALAKE_LOCK_TIMEOUT_SECONDS   how long to wait for another process's fetch (default 600)
DSC_DATALAKE_ENV_FILE               the only `.env` file to read (default: data-lake/.env, then
                                    the nearest `.env` from the working folder upwards, the closer
                                    one winning; an empty value reads none)

Azure Blob Storage (all unset means the local folder above is used):

DSC_DATALAKE_AZURE_CONTAINER          the container that holds the lake (required)
DSC_DATALAKE_AZURE_CONNECTION_STRING  a storage account connection string, or instead:
DSC_DATALAKE_AZURE_ACCOUNT_URL        https://<account>.blob.core.windows.net, plus one of
DSC_DATALAKE_AZURE_ACCOUNT_KEY        the account key, or
DSC_DATALAKE_AZURE_SAS_TOKEN          a SAS token: read and list for a
                                      read-only lake, plus add, create, write and delete to
                                      fill it
DSC_DATALAKE_AZURE_PREFIX             optional folder inside the container, so lakes can share it

Real environment variables win over the `.env` file.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import dotenv_values, find_dotenv

AZURE_PREFIX = "DSC_DATALAKE_AZURE_"
_CONTAINER_NAME = re.compile(r"^(?!.*--)[a-z0-9][a-z0-9-]{1,61}[a-z0-9]$")


class StorageConfigError(ValueError):
    """The storage settings are incomplete or wrong, or the storage they name can't be used.

    The lake never falls back to the local folder when Azure settings are present but unusable,
    because writing to the wrong place would silently split the lake into two copies.
    """


def default_root() -> Path:
    """The default storage folder: `lake-data` in your home folder."""
    return Path.home() / "lake-data"


@dataclass(frozen=True)
class AzureSettings:
    """Where the lake lives in Azure Blob Storage, and how to sign in. Secrets never show in repr."""

    container: str
    connection_string: str | None = field(default=None, repr=False)
    account_url: str | None = None
    account_key: str | None = field(default=None, repr=False)
    sas_token: str | None = field(default=None, repr=False)
    prefix: str = ""

    def __post_init__(self):
        if not _CONTAINER_NAME.match(self.container or ""):
            raise StorageConfigError(
                f"DSC_DATALAKE_AZURE_CONTAINER={self.container!r} isn't a valid container name: "
                "3-63 lowercase letters, digits and single hyphens, starting and ending with a "
                "letter or digit"
            )
        if self.connection_string and (self.account_url or self.account_key or self.sas_token):
            raise StorageConfigError(
                "Set either DSC_DATALAKE_AZURE_CONNECTION_STRING, or DSC_DATALAKE_AZURE_ACCOUNT_URL "
                "with a key or SAS token, not both"
            )
        if self.connection_string:
            # The SDK reads key names in any case, and UseDevelopmentStorage=true means Azurite.
            parts = {
                name.strip().lower(): value.strip()
                for name, value in (
                    part.split("=", 1) for part in self.connection_string.split(";") if "=" in part
                )
            }
            emulator = parts.get("usedevelopmentstorage", "").lower() == "true"
            if not emulator and not parts.get("accountname") and not parts.get("blobendpoint"):
                raise StorageConfigError(
                    "DSC_DATALAKE_AZURE_CONNECTION_STRING isn't a valid connection string: it "
                    "needs AccountName=...;AccountKey=... (copy it from the storage account's "
                    "Access keys page)"
                )
            if not (emulator or parts.get("accountkey") or parts.get("sharedaccesssignature")):
                raise StorageConfigError(
                    "DSC_DATALAKE_AZURE_CONNECTION_STRING has no AccountKey or "
                    "SharedAccessSignature, so the lake couldn't sign in"
                )
        else:
            if not self.account_url:
                raise StorageConfigError(
                    "Azure storage needs DSC_DATALAKE_AZURE_CONNECTION_STRING, or "
                    "DSC_DATALAKE_AZURE_ACCOUNT_URL with DSC_DATALAKE_AZURE_ACCOUNT_KEY or "
                    "DSC_DATALAKE_AZURE_SAS_TOKEN"
                )
            if not self.account_url.startswith(("https://", "http://")):
                raise StorageConfigError(
                    f"DSC_DATALAKE_AZURE_ACCOUNT_URL={self.account_url!r} must start with https://"
                )
            if bool(self.account_key) == bool(self.sas_token):
                raise StorageConfigError(
                    "DSC_DATALAKE_AZURE_ACCOUNT_URL needs exactly one of "
                    "DSC_DATALAKE_AZURE_ACCOUNT_KEY or DSC_DATALAKE_AZURE_SAS_TOKEN"
                )
        prefix = self.prefix.strip("/")
        if prefix and any(part in ("", ".", "..") for part in prefix.split("/")):
            raise StorageConfigError(
                f"DSC_DATALAKE_AZURE_PREFIX={self.prefix!r} must be a plain folder path"
            )
        object.__setattr__(self, "prefix", prefix)

    @classmethod
    def from_values(cls, values: Mapping[str, str]) -> AzureSettings | None:
        """Azure settings from DSC_DATALAKE_AZURE_* values, or None when none of them is set."""
        given = {
            name[len(AZURE_PREFIX) :].lower(): value
            for name, value in values.items()
            if name.startswith(AZURE_PREFIX) and value
        }
        if not given:
            return None
        known = {"container", "connection_string", "account_url", "account_key", "sas_token"}
        unknown = sorted(set(given) - known - {"prefix"})
        if unknown:
            raise StorageConfigError(
                "Unknown Azure setting(s): "
                + ", ".join(AZURE_PREFIX + name.upper() for name in unknown)
            )
        if "container" not in given:
            raise StorageConfigError(
                "Azure settings are present but DSC_DATALAKE_AZURE_CONTAINER is missing"
            )
        return cls(**given)


@dataclass(frozen=True)
class Settings:
    """Settings for a DataLake."""

    root: Path = field(default_factory=default_root)
    """Folder where all data is stored, when Azure isn't configured."""

    max_parallel_fetches: int = 4
    """How many keys are fetched at the same time. Sources add their own limits on top."""

    lock_timeout_seconds: float = 600.0
    """How long to wait when another process is already fetching the same item."""

    azure: AzureSettings | None = None
    """Azure Blob Storage to use instead of `root`. None keeps the lake in `root`."""

    env_files: tuple[Path, ...] = ()
    """The `.env` files these settings were read from, lowest precedence first."""

    storage_explicitly_configured: bool = False
    """True when normal environment configuration selected root or a remote storage backend."""

    @classmethod
    def from_environment(
        cls, env_file: str | Path | Sequence[str | Path] | None = None, *, azure: bool = True
    ) -> Settings:
        """Build settings from environment variables and `.env` files, using the defaults for
        any that aren't set. Raises StorageConfigError for incomplete Azure settings.

        `env_file` replaces the files `env_files()` would find. `azure=False` ignores every
        Azure setting, for a lake whose storage is already chosen (`root=` or `storage=`).
        """
        files = env_files() if env_file is None else _as_paths(env_file)
        values = read_environment(files)
        defaults = cls()
        root = values.get("DSC_DATALAKE_ROOT")
        remote_storage = AzureSettings.from_values(values) if azure else None
        return cls(
            root=Path(root).expanduser() if root else defaults.root,
            max_parallel_fetches=int(
                values.get("DSC_DATALAKE_MAX_PARALLEL_FETCHES", defaults.max_parallel_fetches)
            ),
            lock_timeout_seconds=float(
                values.get("DSC_DATALAKE_LOCK_TIMEOUT_SECONDS", defaults.lock_timeout_seconds)
            ),
            azure=remote_storage,
            storage_explicitly_configured=bool(root or remote_storage),
            env_files=tuple(files),
        )


def env_files() -> list[Path]:
    """The `.env` files to read, lowest precedence first.

    DSC_DATALAKE_ENV_FILE names the only one (empty: none). Otherwise the data-lake folder's
    `.env` (when the library runs from its source folder), then the nearest `.env` from the
    working folder upwards, so a notebook anywhere in the repo sees the same settings as code
    run from data-lake/, and a closer file can still override them.
    """
    named = os.environ.get("DSC_DATALAKE_ENV_FILE")
    if named is not None:
        return _as_paths(named) if named else []
    files = []
    if PROJECT_FOLDER is not None and (PROJECT_FOLDER / ".env").is_file():
        files.append(PROJECT_FOLDER / ".env")
    nearest = find_dotenv(usecwd=True)
    if nearest and Path(nearest).resolve() not in [f.resolve() for f in files]:
        files.append(Path(nearest))
    return files


def read_environment(files: Sequence[str | Path] = ()) -> dict[str, str]:
    """DSC_DATALAKE_* values from `files` (later ones win), overridden by the real environment.
    Nothing is put into os.environ."""
    values: dict[str, str] = {}
    for file in files:
        path = Path(file).expanduser()
        if not path.is_file():
            raise StorageConfigError(f"The settings file {str(path)!r} doesn't exist")
        values.update({k: v for k, v in dotenv_values(path).items() if v is not None})
    values.update(os.environ)
    return {k: v for k, v in values.items() if k.startswith("DSC_DATALAKE_")}


def _as_paths(files: str | Path | Sequence[str | Path]) -> list[Path]:
    if isinstance(files, str | Path):
        files = [files]
    return [Path(f).expanduser() for f in files]


def _project_folder() -> Path | None:
    """data-lake/ when the library runs from its source folder (an editable install), else None."""
    folder = Path(__file__).resolve().parents[2]
    pyproject = folder / "pyproject.toml"
    if pyproject.is_file() and 'name = "dsc-datalake"' in pyproject.read_text(encoding="utf-8"):
        return folder
    return None


PROJECT_FOLDER = _project_folder()
