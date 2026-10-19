"""Read-only Kite Connect historical data. No order or portfolio endpoints.

Credentials are needed only on cache misses. They never enter settings or receipts.
DSC_KITE_API_KEY and DSC_KITE_ACCESS_TOKEN, or DSC_KITE_CREDENTIALS pointing to a
local JSON file with api_key/access_token, supply the session. A file is reread on
each request so renewing a session does not invalidate cached prices.
"""

from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
import os
import threading
import time
from datetime import timedelta
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

import pandas as pd

from dsc_datalake.datasets.stock_candles import (
    KITE_INTERVALS,
    STOCK_PRICE_CANDLES,
    clean_candle_key,
    stock_price_candles,
)
from dsc_datalake.sources.source import (
    FetchRequest,
    FetchResult,
    Source,
    SourceError,
    TemporarySourceError,
    UnknownKeyError,
    retry_with_backoff,
)

BASE_URL = "https://api.kite.trade"
CHUNK_DAYS = 30  # Below the minute endpoint's maximum; safe for every supported interval.


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # An authenticated request must never forward credentials to another origin.
        return None


class KiteConnectSource(Source):
    """Historical NSE/BSE equities using a user-authorized Kite Connect session.

    Only exact exchange/tradingsymbol EQ matches are used. The current instrument
    list is discovery, not historical identifier coverage. No futures or indices.
    """

    name = "kite_connect"

    def __init__(
        self,
        *,
        api_key: str | None = None,
        access_token: str | None = None,
        credentials_file: str | Path | None = None,
        seconds_between_calls: float = 0.4,
        attempts: int = 3,
        first_retry_wait_seconds: float = 2,
        timeout: float = 30,
    ):
        if seconds_between_calls < 0 or attempts < 1 or timeout <= 0:
            raise ValueError("Invalid Kite request limits")
        self._api_key = api_key
        self._access_token = access_token
        self._credentials_file = credentials_file
        self._seconds_between_calls = seconds_between_calls
        self._attempts = attempts
        self._first_retry_wait_seconds = first_retry_wait_seconds
        self._timeout = timeout
        self._rate_lock = threading.Lock()
        self._instruments_lock = threading.Lock()
        self._last_call = 0.0
        self._instruments: dict[str, tuple[list[dict], str]] = {}

    def settings(self) -> dict:
        return {"api_version": 3, "instrument_type": "EQ", "continuous": False, "oi": False}

    def _credentials(self) -> tuple[str, str]:
        values = {}
        filename = self._credentials_file or os.environ.get("DSC_KITE_CREDENTIALS")
        if filename:
            try:
                values = json.loads(Path(filename).expanduser().read_text())
                if not isinstance(values, dict):
                    raise ValueError
            except (OSError, ValueError):
                raise SourceError("Cannot read Kite credentials JSON file") from None
        key = self._api_key or os.environ.get("DSC_KITE_API_KEY") or values.get("api_key")
        token = (
            self._access_token
            or os.environ.get("DSC_KITE_ACCESS_TOKEN")
            or values.get("access_token")
        )
        if not all(isinstance(v, str) and v.strip() for v in (key, token)):
            raise SourceError(
                "Kite credentials missing: set DSC_KITE_API_KEY and DSC_KITE_ACCESS_TOKEN "
                "or DSC_KITE_CREDENTIALS. Historical data requires a Connect app."
            )
        return key, token

    def _get(self, path: str, params: dict | None = None) -> bytes:
        def once():
            key, token = self._credentials()
            with self._rate_lock:
                wait = self._seconds_between_calls - (time.monotonic() - self._last_call)
                if wait > 0:
                    time.sleep(wait)
                self._last_call = time.monotonic()
            url = BASE_URL + path + ("?" + urlencode(params) if params else "")
            request = Request(
                url,
                headers={
                    "X-Kite-Version": "3",
                    "Authorization": f"token {key}:{token}",
                },
            )
            try:
                with build_opener(_NoRedirect()).open(request, timeout=self._timeout) as response:
                    return response.read()
            except HTTPError as error:
                if error.code == 429 or 500 <= error.code < 600:
                    raise TemporarySourceError(f"Kite HTTP {error.code}") from None
                if error.code in (401, 403):
                    raise SourceError(
                        "Kite denied access: renew the login session and verify Connect data entitlement"
                    ) from None
                raise SourceError(f"Kite HTTP {error.code}; no coverage stored") from None
            except (URLError, OSError, TimeoutError, HTTPException):
                # Don't copy arbitrary response bodies or request URLs into logs.
                raise TemporarySourceError("Kite network request failed") from None

        return retry_with_backoff(
            once,
            attempts=self._attempts,
            first_wait_seconds=self._first_retry_wait_seconds,
            description="Kite market data",
        )

    def _instrument(self, symbol: str) -> tuple[dict, str]:
        exchange, ticker = symbol.split(":", 1)
        with self._instruments_lock:
            if exchange not in self._instruments:
                raw = self._get(f"/instruments/{exchange}")
                try:
                    reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig")))
                    required = {
                        "instrument_token",
                        "tradingsymbol",
                        "exchange",
                        "segment",
                        "instrument_type",
                    }
                    if not required <= set(reader.fieldnames or []):
                        raise ValueError
                    rows = list(reader)
                    if not rows:
                        raise ValueError
                except (UnicodeError, csv.Error, ValueError):
                    raise SourceError("Kite returned an invalid instrument list") from None
                self._instruments[exchange] = rows, hashlib.sha256(raw).hexdigest()
            rows, digest = self._instruments[exchange]
            matches = [
                r
                for r in rows
                if r["exchange"] == exchange
                and r["segment"] == exchange
                and r["tradingsymbol"] == ticker
                and r["instrument_type"] == "EQ"
            ]
            if len(matches) != 1:
                raise UnknownKeyError(
                    f"No unique Kite EQ instrument for {symbol}; use the exchange tradingsymbol"
                )
            try:
                if int(matches[0]["instrument_token"]) <= 0:
                    raise ValueError
            except (ValueError, TypeError):
                raise SourceError("Invalid Kite instrument token") from None
            return matches[0], digest

    def fetch(self, request: FetchRequest) -> FetchResult:
        if request.datasets != (STOCK_PRICE_CANDLES,):
            raise ValueError("KiteConnectSource only fills stock_price_candles")
        if request.start is None or request.end is None or request.start > request.end:
            raise ValueError("Kite historical data needs a valid date range")
        key = clean_candle_key(request.key)
        instrument, digest = self._instrument(key["symbol"])
        token = int(instrument["instrument_token"])
        path = f"/instruments/historical/{token}/{KITE_INTERVALS[key['granularity']]}"
        start = request.start
        frames, responses = [], []
        while start <= request.end:
            end = min(request.end, start + timedelta(days=CHUNK_DAYS - 1))
            params = {
                "from": f"{start} 00:00:00",
                "to": f"{end} 23:59:59",
                "continuous": 0,
                "oi": 0,
            }
            raw = self._get(path, params)
            try:
                payload = json.loads(raw)
                if payload["status"] != "success" or not isinstance(
                    payload["data"]["candles"], list
                ):
                    raise ValueError
                candles = payload["data"]["candles"]
                frame = parse_candles(candles, key, token)
                if not frame.empty and not frame["date"].dt.date.between(start, end).all():
                    raise ValueError("out of range")
            except (KeyError, TypeError, ValueError, OverflowError):
                raise SourceError(
                    "Kite returned malformed or unsuccessful candle data; no coverage stored"
                ) from None
            frames.append(frame)
            responses.append(
                {
                    "path": path,
                    "params": params,
                    "body_base64": base64.b64encode(raw).decode("ascii"),
                }
            )
            start = end + timedelta(days=1)
        frame = pd.concat(frames, ignore_index=True)
        # A chunk failing above aborts the entire fetch, so coverage never includes an unfetched chunk.
        return FetchResult(
            {STOCK_PRICE_CANDLES: frame},
            raw_payload=json.dumps(
                {"instrument": instrument, "instrument_list_sha256": digest, "responses": responses}
            ).encode(),
            raw_media_type="application/vnd.dsc.kite-history+json",
            source_uri=BASE_URL + path,
            completeness_evidence=None,  # API success is not exchange reconciliation evidence.
        )


def parse_candles(candles: list, key: dict[str, str], token: int) -> pd.DataFrame:
    """Preserve the supplied candle timestamp; derive session date in India time."""
    if not candles:
        return stock_price_candles.columns.empty_table().to_pandas()
    if any(not isinstance(row, list) or len(row) != 6 for row in candles):
        raise ValueError("Expected timestamp/OHLCV candles")
    frame = pd.DataFrame(candles, columns=["timestamp", "open", "high", "low", "close", "volume"])
    stamps = [pd.Timestamp(value) for value in frame["timestamp"]]
    if any(pd.isna(stamp) or stamp.tzinfo is None for stamp in stamps):
        raise ValueError("Candle timestamp must include its timezone")
    frame["timestamp"] = pd.to_datetime(stamps, utc=True)
    frame["date"] = (
        frame["timestamp"].dt.tz_convert("Asia/Kolkata").dt.tz_localize(None).dt.normalize()
    )
    frame["symbol"] = key["symbol"]
    frame["granularity"] = key["granularity"]
    frame["instrument_token"] = token
    return frame.loc[:, stock_price_candles.columns.names]
