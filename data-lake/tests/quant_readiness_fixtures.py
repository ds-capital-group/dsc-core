"""Shared helpers for the quant-readiness tests (`test_dsc<ticket>_*.py`).

Each of those files holds the acceptance tests of one Linear ticket that blocks quant access or
production forecasting. A test that fails today carries `blocked_by("DSC-n", why)`: a *strict*
expected failure, so the suite stays green while the ticket is open, and the fix makes the test
report as a failure (XPASS) until the marker is removed. To see the real failures:

    uv run pytest tests/test_dsc66_*.py --runxfail

Tests without the marker pass today; they stop a fix from breaking what already works.
"""

import logging
import warnings
from contextlib import contextmanager

import pytest

from dsc_datalake.storage.storage import Storage


def blocked_by(ticket: str, why: str, *, raises=(AssertionError, pytest.fail.Exception)):
    """The test fails until `ticket` is fixed, and only in the way `raises` says.

    Any other exception is a real failure, so a typo or a broken fixture can't hide as an
    expected one. Name the exception the bug raises today, e.g. `raises=CacheMissError`.
    """
    return pytest.mark.xfail(strict=True, raises=raises, reason=f"{ticket}: {why}")


class Signals(logging.Handler):
    """What a call told its caller: warnings, warning-level logs and the error it raised."""

    def __init__(self):
        super().__init__(level=logging.WARNING)
        self.messages: list[str] = []
        self.error: Exception | None = None
        self.result = None

    def emit(self, record):
        self.messages.append(record.getMessage())

    def mentioning(self, *texts: str) -> list[str]:
        """The messages that contain every one of `texts`, ignoring case."""
        return [m for m in self.messages if all(t.lower() in m.lower() for t in texts)]


def signals_of(call, *, errors=(Exception,)) -> Signals:
    """Run `call` and collect every signal. For tickets that allow "raise or warn"."""
    found = Signals()
    logger = logging.getLogger("dsc_datalake")
    logger.addHandler(found)
    try:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            try:
                found.result = call()
            except errors as error:
                found.error = error
                found.messages.append(str(error))
        found.messages += [str(w.message) for w in caught]
    finally:
        logger.removeHandler(found)
    return found


class ReadOnlyStorage(Storage):
    """A storage whose credential can read and list only; every write is refused and counted.

    The refusal is a PermissionError (an OSError, as the Storage contract asks), like the 403
    Azure answers. Taking a lock writes a lock file, so it is refused too.
    """

    def __init__(self, backend: Storage):
        self.backend = backend
        self.refused: list[str] = []

    def _refuse(self, action: str, path: str):
        self.refused.append(f"{action} {path}")
        raise PermissionError(f"403 AuthorizationPermissionMismatch: {action} {path}")

    def read_bytes(self, path):
        return self.backend.read_bytes(path)

    def read_table(self, path):
        return self.backend.read_table(path)

    def read_json(self, path):
        return self.backend.read_json(path)

    def list_files(self, folder):
        return self.backend.list_files(folder)

    def list_folders(self, folder):
        return self.backend.list_folders(folder)

    def write_bytes(self, path, data):
        self._refuse("write", path)

    def write_table(self, path, table):
        self._refuse("write", path)

    def write_json(self, path, data):
        self._refuse("write", path)

    def delete_file(self, path):
        self._refuse("delete", path)

    def delete_folder(self, folder):
        self._refuse("delete", folder)

    @contextmanager
    def lock(self, name):
        self._refuse("lock", name)
        yield
