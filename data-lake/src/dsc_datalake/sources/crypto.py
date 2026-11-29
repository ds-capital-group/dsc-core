"""Explicit, bounded public crypto capture using the normal DataLake cache."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal, DecimalException
from http.client import HTTPException
from pathlib import Path
from threading import Lock
from time import monotonic, sleep
from typing import TYPE_CHECKING
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

import pandas as pd

from dsc_datalake.datasets.crypto import (
    BAR_MS,
    CRYPTO_15M_CANDLES,
    CRYPTO_PERPETUAL_FUNDING,
    DAY_LAG,
    OHLC,
    crypto_15m_candles,
    crypto_perpetual_funding,
)
from dsc_datalake.sources import crypto_binance, crypto_bybit, crypto_deribit
from dsc_datalake.sources.source import FetchRequest, FetchResult, Source, SourceError

if TYPE_CHECKING:
    from dsc_datalake.data_lake import DataLake
    from dsc_datalake.storage.storage import Storage

_ROUTES = {
    "https://data-api.binance.vision": {"/api/v3/klines", "/api/v3/exchangeInfo"},
    "https://fapi.binance.com": {
        "/fapi/v1/klines",
        "/fapi/v1/fundingRate",
        "/fapi/v1/exchangeInfo",
    },
    "https://eapi.binance.com": {"/eapi/v1/klines", "/eapi/v1/exchangeInfo"},
    "https://api.bybit.com": {
        "/v5/market/kline",
        "/v5/market/funding/history",
        "/v5/market/instruments-info",
    },
    "https://history.deribit.com": {"/api/v2/public/get_last_trades_by_instrument_and_time"},
}
_ADAPTERS = {"binance": crypto_binance, "bybit": crypto_bybit, "deribit": crypto_deribit}
_DATASETS = {ds.name: ds for ds in (crypto_15m_candles, crypto_perpetual_funding)}
_MAX_BYTES = 8_000_000


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class _PublicGet:
    def __init__(self, *, approved_capture: bool = False):
        self._approved_capture = approved_capture
        self._opener = build_opener(_NoRedirect())
        self._lock = Lock()
        self._next_at: dict[str, float] = {}

    def __call__(self, host, path, params):
        if path not in _ROUTES.get(host, ()):
            raise SourceError("Crypto source refused an unapproved endpoint")
        if self._approved_capture is not True:
            raise SourceError("Online crypto capture requires explicit approved_capture=True")
        request = Request(
            host + path + "?" + urlencode(params),
            headers={"Accept": "application/json", "User-Agent": "dsc-datalake/0.3"},
            method="GET",
        )
        with self._lock:
            sleep(max(0, self._next_at.get(host, 0) - monotonic()))
            self._next_at[host] = monotonic() + 0.5
        try:
            with self._opener.open(request, timeout=25) as response:
                data = response.read(_MAX_BYTES + 1)
                if len(data) > _MAX_BYTES:
                    raise SourceError(f"{path} response exceeds {_MAX_BYTES} bytes")
                return json.loads(data, parse_float=Decimal)
        except HTTPError as error:
            request_id = error.headers.get("X-Amz-Cf-Id") if error.headers else None
            body = error.read(4096)
            error.close()
            try:
                parsed = json.loads(body)
            except (ValueError, UnicodeError):
                parsed = None
            code = parsed.get("code") if isinstance(parsed, dict) else None
            message = f"{host}{path}: HTTP {error.code}"
            if type(code) is int:
                message += f" provider code {code}"
            if (
                request_id
                and len(request_id) <= 200
                and request_id.isascii()
                and request_id.isprintable()
            ):
                message += f" request ID {request_id}"
            raise SourceError(message) from error
        except (URLError, TimeoutError, HTTPException, ValueError) as error:
            raise SourceError(
                f"{host}{path}: transport or response failure ({type(error).__name__})"
            ) from error


def _decimal(value) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (str, int, Decimal)):
        raise ValueError("Expected provider decimal, not binary float or a missing value")
    number = Decimal(value)
    if not number.is_finite():
        raise ValueError("Expected finite provider decimal")
    return number


def _normalize(rows, key, exchange, product, lo, hi, *, bars: bool) -> pd.DataFrame:
    dataset = _DATASETS[CRYPTO_15M_CANDLES if bars else CRYPTO_PERPETUAL_FUNDING]
    normalized = []
    timestamps = set()
    for row in rows:
        stamp = row["timestamp"]
        if type(stamp) is not int or not lo <= stamp < hi or stamp in timestamps:
            raise ValueError("Duplicate or out-of-window timestamp")
        timestamps.add(stamp)
        if bars and stamp % BAR_MS:
            raise ValueError("Off-grid 15-minute candle")
        moment = datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=stamp)
        result = {"instrument_id": key, "date": moment.date(), "effective_at": moment}
        if bars:
            values = {name: _decimal(row[name]) for name in (*OHLC, "volume")}
            if (
                min(values[name] for name in OHLC) <= 0
                or values["high"] < max(values["open"], values["close"], values["low"])
                or values["low"] > min(values["open"], values["close"])
                or values["volume"] < 0
            ):
                raise ValueError("Invalid trade candle OHLCV")
            count = row["trade_count"]
            if count is not None and (type(count) is not int or count < 0):
                raise ValueError("Invalid trade count")
            if product == "option" and (not count or values["volume"] <= 0):
                raise ValueError("Option candles must contain actual trades")
            turnover = row.get("quote_volume")
            if turnover is not None:
                turnover = _decimal(turnover)
                if turnover < 0:
                    raise ValueError("Negative quote volume")
            price_unit = "USDT"
            volume_unit = "base"
            if product == "option" and exchange == "binance":
                volume_unit = "native_option_quantity"
            if product == "option" and exchange == "deribit":
                native_base = key.rsplit(":", 1)[1].split("-")[0]
                price_unit = "USDC" if native_base.endswith("_USDC") else native_base
            result.update(
                values,
                trade_count=count,
                price_unit=price_unit,
                volume_unit=volume_unit,
                quote_volume=turnover,
            )
        else:
            result["rate"] = _decimal(row["rate"])
        normalized.append(result)
    if not timestamps:
        raise ValueError("Empty response has no verified coverage")
    if bars and product in ("spot", "perpetual") and len(timestamps) != (hi - lo) // BAR_MS:
        raise ValueError(
            f"Incomplete 15m grid: got {len(timestamps)}, expected {(hi - lo) // BAR_MS}"
        )
    return pd.DataFrame(normalized, columns=dataset.columns.names)


def _check_bybit_perpetual(get, symbol) -> None:
    body = get(
        "https://api.bybit.com",
        "/v5/market/instruments-info",
        {
            "category": "linear",
            "symbol": symbol,
        },
    )
    result = body.get("result") if isinstance(body, dict) and body.get("retCode") == 0 else None
    if not isinstance(result, dict) or result.get("category") != "linear":
        raise ValueError("Invalid Bybit linear instrument response")
    rows = result.get("list")
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        raise ValueError("Bybit perpetual instrument not currently catalogued")
    row = rows[0]
    if (
        row.get("symbol") != symbol
        or row.get("contractType") != "LinearPerpetual"
        or row.get("quoteCoin") != "USDT"
        or row.get("settleCoin") != "USDT"
    ):
        raise ValueError("Expected a Bybit USDT linear perpetual")


class _CryptoSource(Source):
    parser_version = "crypto-1"

    def __init__(self, start: date, end: date, get: Callable, *, fixture: bool = False):
        self.name = "crypto_fixture" if fixture else "crypto"
        self._start, self._end, self._get = start, end, get

    def settings(self) -> dict[str, str]:
        # The authorization window limits requests; widening it does not change existing rows.
        return {"product_contract": "native-trades-15m-and-funding-v1"}

    def fetch(self, request: FetchRequest) -> FetchResult:
        if not (
            request.start is not None
            and request.end is not None
            and self._start <= request.start <= request.end <= self._end
        ):
            raise SourceError("Crypto request is outside the explicit capture window")
        key = request.key["instrument_id"]
        _, exchange, product, symbol = key.split(":")
        adapter = _ADAPTERS[exchange]
        if len(request.datasets) != 1:
            raise SourceError("Crypto datasets must be fetched independently")
        (dataset,) = request.datasets
        bars = dataset == CRYPTO_15M_CANDLES
        if not bars and product != "perpetual":
            raise SourceError("Funding is only available for linear perpetuals")
        lo = int(datetime.combine(request.start, time.min, UTC).timestamp()) * 1000
        hi = (
            int(datetime.combine(request.end + timedelta(days=1), time.min, UTC).timestamp()) * 1000
        )
        routes = set()

        def get(host, path, params):
            routes.add(host + path)
            return self._get(host, path, params)

        try:
            if exchange == "binance" and product in ("option", "perpetual"):
                crypto_binance.instrument(get, product, symbol)
            if exchange == "bybit" and product == "perpetual":
                _check_bybit_perpetual(get, symbol)
            rows = (
                adapter.candles(get, product, symbol, lo, hi)
                if bars
                else adapter.funding(get, symbol, lo, hi)
            )
            table = _normalize(rows, key, exchange, product, lo, hi, bars=bars)
        except (ValueError, DecimalException, KeyError, TypeError, OverflowError) as error:
            raise SourceError(f"{key}: {error}") from error

        # No assertion of provider publication time, independent tape reconciliation or
        # historic lifecycle coverage. Sparse trade observations are not an option chain.
        evidence = (
            "Exact UTC grid; native trade candles"
            if bars and product != "option"
            else "Nonempty provider result; sparse observations, not verified historical coverage"
        )
        return FetchResult(
            {dataset: table},
            source_uri=next(iter(routes)) if len(routes) == 1 else None,
            completeness_evidence=f"{evidence}; endpoints: {', '.join(sorted(routes))}",
        )


def _window(start: date, end: date, now: datetime) -> None:
    if (
        type(start) is not date
        or type(end) is not date
        or not 0 <= (end - start).days < 31
        or end > (now - DAY_LAG).date() - timedelta(days=1)
    ):
        raise ValueError("Select 1–31 completed UTC days for crypto capture")


def _make_lake(root, storage, start, end, get, *, clock=None, fixture=False) -> DataLake:
    from dsc_datalake.data_lake import DataLake
    from dsc_datalake.settings import Settings

    if (root is None) == (storage is None):
        raise ValueError("Select exactly one explicit crypto destination")
    lake = DataLake(
        root=root, storage=storage, settings=Settings(), clock=clock, add_built_in_datasets=False
    )
    _window(start, end, lake._clock())
    source = _CryptoSource(start, end, get, fixture=fixture)
    for dataset in _DATASETS.values():
        lake.add_dataset(dataset, source)
    return lake


def crypto_lake(
    *,
    start: date,
    end: date,
    root: str | Path | None = None,
    storage: Storage | None = None,
    approved_capture: bool = False,
) -> DataLake:
    """Create an opt-in lake for explicit, authorized completed UTC capture days."""
    return _make_lake(root, storage, start, end, _PublicGet(approved_capture=approved_capture))
