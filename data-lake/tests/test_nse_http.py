"""NseHttp completeness checks: cut-off zips and gzips are retried, other bytes go to the parser."""

import gzip
import io
import zipfile

import pytest

from dsc_datalake.sources import nse_http
from dsc_datalake.sources.nse_http import (
    IncompleteDownloadError,
    NseHttp,
    checked,
    complete_gzip,
    complete_zip,
)
from dsc_datalake.sources.source import TemporarySourceError


def _zip(text: str = "A,B\n1,2\n" * 2000) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("file.csv", text)
    return buffer.getvalue()


def _corrupt_member(raw: bytes) -> bytes:
    """Flip a byte inside the compressed data, leaving the directory intact."""
    damaged = bytearray(raw)
    damaged[60] ^= 0xFF
    return bytes(damaged)


def test_whole_files_and_non_archives_pass():
    complete_zip(_zip())
    complete_gzip(gzip.compress(b"x" * 100_000))
    complete_zip(b"<html>blocked</html>")  # not a zip: the parser refuses it as invalid
    complete_gzip(b"<html>blocked</html>")


@pytest.mark.parametrize("cut", [0.3, 0.9])
def test_cut_off_archives_fail(cut):
    raw = _zip()
    with pytest.raises(zipfile.BadZipFile):
        complete_zip(raw[: int(len(raw) * cut)])
    packed = gzip.compress(bytes(range(256)) * 4000)
    with pytest.raises(EOFError):
        complete_gzip(packed[: int(len(packed) * cut)])


def test_a_zip_member_failing_its_crc_is_an_incomplete_download():
    with pytest.raises(IncompleteDownloadError):
        checked(_corrupt_member(_zip()), complete_zip, what="f", url="u")


class _Response:
    def __init__(self, body: bytes):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self) -> bytes:
        return self.body


def _serve(monkeypatch, bodies: list[bytes]) -> list[int]:
    calls = []

    class Opener:
        def open(self, request, timeout):
            calls.append(1)
            return _Response(bodies[min(len(calls), len(bodies)) - 1])

    monkeypatch.setattr(nse_http, "build_opener", lambda *handlers: Opener())
    return calls


def test_a_cut_off_download_is_retried_and_the_whole_file_returned(monkeypatch):
    whole = _zip()
    calls = _serve(monkeypatch, [whole[: len(whole) // 2], whole])
    http = NseHttp(first_retry_wait_seconds=0, seconds_between_calls=0)
    assert http.get("https://x/f.zip", accept="z", what="f", check=complete_zip) == whole
    assert len(calls) == 2


def test_a_file_cut_off_every_time_raises_a_temporary_error_with_its_bytes(monkeypatch):
    whole = _zip()
    cut = whole[: len(whole) // 2]
    calls = _serve(monkeypatch, [cut])
    http = NseHttp(attempts=3, first_retry_wait_seconds=0, seconds_between_calls=0)
    with pytest.raises(IncompleteDownloadError, match="cut off or damaged") as raised:
        http.get("https://x/f.zip", accept="z", what="f", check=complete_zip)
    assert isinstance(raised.value, TemporarySourceError)
    assert raised.value.payload == cut and raised.value.source_uri == "https://x/f.zip"
    assert len(calls) == 3


def test_without_a_check_bytes_are_returned_as_received(monkeypatch):
    whole = _zip()
    cut = whole[: len(whole) // 2]
    _serve(monkeypatch, [cut])
    http = NseHttp(first_retry_wait_seconds=0, seconds_between_calls=0)
    assert http.get("https://x/f.zip", accept="z", what="f") == cut
