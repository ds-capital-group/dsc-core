"""Plain, identified HTTP GETs to public NSE endpoints, with the lake's error contract.

No cookies, browser impersonation or retries around access refusals: a 401/403 means NSE
declined the request, and the lake must not work around that. Redirects are not followed.

A download can also be checked for completeness (`check`): a 200 response whose zip or gzip is
cut off raises `IncompleteDownloadError`, which is retried like a network error instead of
being parsed and refused as an invalid file. A short body is already caught by `http.client`
(`IncompleteRead`); these checks catch a complete response of damaged bytes, such as a stale
or truncated copy on NSE's content-delivery network.
"""

from __future__ import annotations

import io
import threading
import time
import zipfile
import zlib
from collections.abc import Callable
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from dsc_datalake.sources.source import SourceError, TemporarySourceError, retry_with_backoff

USER_AGENT = "dsc-datalake/0.1 research"
ZIP_MAGIC = b"PK\x03\x04"
GZIP_MAGIC = b"\x1f\x8b"


class IncompleteDownloadError(TemporarySourceError):
    """NSE answered with a zip or gzip that is cut off or damaged. Nothing is stored; a later
    run may get the whole file. `payload` holds the last attempt's bytes for `_rejected/`."""

    def __init__(self, message: str, *, payload: bytes, source_uri: str):
        super().__init__(message)
        self.payload = payload
        self.source_uri = source_uri


def complete_zip(raw: bytes) -> None:
    """Raise if bytes that start like a zip are cut off or fail a member's CRC.

    Bytes that aren't a zip at all (an HTML page, say) pass: the parser refuses them as an
    invalid file, since another try won't turn them into one.
    """
    if not raw.startswith(ZIP_MAGIC):
        return
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        damaged = archive.testzip()
    if damaged is not None:
        raise zipfile.BadZipFile(f"damaged member {damaged}")


def complete_gzip(raw: bytes) -> None:
    """Raise if bytes that start like a gzip stop before the end-of-stream marker."""
    if not raw.startswith(GZIP_MAGIC):
        return
    stream = zlib.decompressobj(wbits=31)
    step = 1 << 16
    for start in range(0, len(raw), step):
        # Output is discarded in bounded pieces; only reaching the end of the stream matters.
        stream.decompress(raw[start : start + step], 1 << 20)
        while stream.unconsumed_tail:
            stream.decompress(stream.unconsumed_tail, 1 << 20)
        if stream.eof:
            return
    raise EOFError("gzip ended before its end-of-stream marker")


def checked(raw: bytes, check: Callable[[bytes], None] | None, *, what: str, url: str) -> bytes:
    """`raw`, or IncompleteDownloadError when `check` finds it cut off or damaged."""
    if check is not None:
        try:
            check(raw)
        except (zipfile.BadZipFile, zlib.error, EOFError, OSError, ValueError) as error:
            raise IncompleteDownloadError(
                f"NSE {what} download is cut off or damaged "
                f"({str(error) or type(error).__name__}); nothing stored",
                payload=raw,
                source_uri=url,
            ) from None
    return raw


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class NseHttp:
    """Spaced, retried downloads. `get` returns None for 404 only when `missing_ok`."""

    def __init__(
        self,
        *,
        attempts: int = 3,
        first_retry_wait_seconds: float = 2,
        timeout: float = 60,
        seconds_between_calls: float = 1.0,
    ):
        if attempts < 1 or timeout <= 0 or first_retry_wait_seconds < 0:
            raise ValueError("Invalid NSE request limits")
        self.attempts = attempts
        self.first_retry_wait_seconds = first_retry_wait_seconds
        self.timeout = timeout
        self.seconds_between_calls = seconds_between_calls
        self._turn = threading.Lock()
        self._next_call_at = 0.0

    def _wait_for_turn(self) -> None:
        with self._turn:
            wait = self._next_call_at - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._next_call_at = time.monotonic() + self.seconds_between_calls

    def get(
        self,
        url: str,
        *,
        accept: str,
        what: str,
        missing_ok: bool = False,
        check: Callable[[bytes], None] | None = None,
    ) -> bytes | None:
        def once():
            self._wait_for_turn()
            try:
                request = Request(url, headers={"User-Agent": USER_AGENT, "Accept": accept})
                with build_opener(_NoRedirect()).open(request, timeout=self.timeout) as response:
                    raw = response.read()
            except HTTPError as error:
                if error.code == 404 and missing_ok:
                    return None
                if error.code == 429 or 500 <= error.code < 600:
                    raise TemporarySourceError(f"NSE HTTP {error.code} for {what}") from None
                raise SourceError(
                    f"NSE HTTP {error.code} for {what}; no coverage published"
                ) from None
            except (URLError, OSError, HTTPException):
                raise TemporarySourceError(f"NSE {what} download failed") from None
            return checked(raw, check, what=what, url=url)

        return retry_with_backoff(
            once,
            attempts=self.attempts,
            first_wait_seconds=self.first_retry_wait_seconds,
            description=f"NSE {what}",
        )
