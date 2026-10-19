"""Plain, identified HTTP GETs to public NSE endpoints, with the lake's error contract.

No cookies, browser impersonation or retries around access refusals: a 401/403 means NSE
declined the request, and the lake must not work around that. Redirects are not followed.
"""

from __future__ import annotations

import threading
import time
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from dsc_datalake.sources.source import SourceError, TemporarySourceError, retry_with_backoff

USER_AGENT = "dsc-datalake/0.1 research"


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

    def get(self, url: str, *, accept: str, what: str, missing_ok: bool = False) -> bytes | None:
        def once():
            self._wait_for_turn()
            try:
                request = Request(url, headers={"User-Agent": USER_AGENT, "Accept": accept})
                with build_opener(_NoRedirect()).open(request, timeout=self.timeout) as response:
                    return response.read()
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

        return retry_with_backoff(
            once,
            attempts=self.attempts,
            first_wait_seconds=self.first_retry_wait_seconds,
            description=f"NSE {what}",
        )
