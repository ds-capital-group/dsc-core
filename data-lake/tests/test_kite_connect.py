"""Kite parsing, request limits, errors and persisted candle cache, without network access."""

import base64
import json
from datetime import date
from urllib.error import HTTPError, URLError

import pandas as pd
import pytest

from dsc_datalake import (
    CacheMissError,
    FetchFailedError,
    FetchRequest,
    HistoryUnavailableError,
)
from dsc_datalake.datasets import STOCK_PRICE_CANDLES, stock_price_candles
from dsc_datalake.datasets.stock_candles import clean_granularity
from dsc_datalake.sources import (
    KiteConnectSource,
    SourceError,
    TemporarySourceError,
    UnknownKeyError,
)
from dsc_datalake.sources.kite_connect import parse_candles

INSTRUMENTS = b"instrument_token,tradingsymbol,exchange,segment,instrument_type\n738561,RELIANCE,NSE,NSE,EQ\n81153,RELIANCE,BSE,BSE,EQ\n"


def response(candles):
    return json.dumps({"status": "success", "data": {"candles": candles}}).encode()


def candle(stamp="2025-01-02T09:15:00+05:30", close=100):
    return [stamp, close, close + 1, close - 1, close, 1000]


def request(start=date(2025, 1, 1), end=date(2025, 1, 3), granularity="5m"):
    return FetchRequest(
        (STOCK_PRICE_CANDLES,), {"symbol": "NSE:RELIANCE", "granularity": granularity}, start, end
    )


@pytest.fixture
def fake_kite(monkeypatch):
    source = KiteConnectSource(seconds_between_calls=0, first_retry_wait_seconds=0)
    calls = []
    outcomes = []

    def get(path, params=None):
        calls.append((path, params))
        if path in ("/instruments/NSE", "/instruments/BSE"):
            return INSTRUMENTS
        outcome = (
            outcomes.pop(0)
            if outcomes
            else response([candle(params["from"][:10] + "T09:15:00+05:30")])
        )
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(source, "_get", get)
    return source, calls, outcomes


def test_kite_chunks_inclusive_days_and_preserves_response_bytes(fake_kite):
    source, calls, outcomes = fake_kite
    result = source.fetch(request(end=date(2025, 3, 2)))
    downloads = [(p, q) for p, q in calls if q]
    assert len(downloads) == 3
    assert [(q["from"], q["to"]) for _, q in downloads] == [
        ("2025-01-01 00:00:00", "2025-01-30 23:59:59"),
        ("2025-01-31 00:00:00", "2025-03-01 23:59:59"),
        ("2025-03-02 00:00:00", "2025-03-02 23:59:59"),
    ]
    assert downloads[0][0] == "/instruments/historical/738561/5minute"
    assert downloads[0][1]["continuous"] == downloads[0][1]["oi"] == 0
    frame = result.tables[STOCK_PRICE_CANDLES]
    assert len(frame) == 3
    assert str(frame.timestamp.dt.tz) == "UTC"
    assert frame.timestamp.iloc[0] == pd.Timestamp("2025-01-01T03:45:00Z")
    bundle = json.loads(result.raw_payload)
    assert bundle["instrument"]["tradingsymbol"] == "RELIANCE"
    assert len(bundle["instrument_list_sha256"]) == 64
    assert (
        json.loads(base64.b64decode(bundle["responses"][0]["body_base64"]))["status"] == "success"
    )
    assert result.published_at is result.completeness_evidence is None


@pytest.mark.parametrize(
    "granularity,interval",
    [
        ("1m", "minute"),
        ("3m", "3minute"),
        ("5m", "5minute"),
        ("10m", "10minute"),
        ("15m", "15minute"),
        ("30m", "30minute"),
        ("60m", "60minute"),
        ("1d", "day"),
    ],
)
def test_each_interval_uses_the_provider_endpoint(fake_kite, granularity, interval):
    source, calls, _ = fake_kite
    source.fetch(request(granularity=granularity))
    assert calls[-1][0].endswith("/" + interval)


@pytest.mark.parametrize(
    "raw,clean", [("1h", "60m"), ("minute", "1m"), (" 5MINUTE ", "5m"), ("day", "1d")]
)
def test_granularity_aliases(raw, clean):
    assert clean_granularity(raw) == clean


def test_unknown_granularity():
    with pytest.raises(ValueError, match="granularity"):
        clean_granularity("2m")


@pytest.mark.parametrize(
    "raw",
    [
        b"{}",
        b"null",
        b"bad",
        b'{"status":"error","message":"secret"}',
        response([["2025-01-02", 1, 2, 1, 2, 10]]),
        response([["2025-01-02T09:15:00+05:30", 1, 2]]),
        response([candle("2024-12-01T09:15:00+05:30")]),
    ],
)
def test_malformed_responses_do_not_become_empty_success(fake_kite, raw):
    source, _, outcomes = fake_kite
    outcomes.append(raw)
    with pytest.raises(SourceError, match="malformed"):
        source.fetch(request())


def test_successful_empty_result_is_cacheable(fake_kite, make_lake):
    source, calls, outcomes = fake_kite
    outcomes.append(response([]))
    lake = make_lake()
    lake.add_dataset(stock_price_candles, source)
    assert lake.get_stock_prices("RELIANCE", "2025-01-01", "2025-01-03", granularity="5m").empty
    assert lake.get_stock_prices("RELIANCE", "2025-01-01", "2025-01-03", granularity="5m").empty
    assert len(calls) == 2


def test_current_instruments_resolve_exact_exchange_and_only_eq(fake_kite):
    source, _, _ = fake_kite
    result = source.fetch(
        FetchRequest(
            (STOCK_PRICE_CANDLES,),
            {"symbol": "BSE:RELIANCE", "granularity": "1d"},
            date(2025, 1, 1),
            date(2025, 1, 2),
        )
    )
    assert result.tables[STOCK_PRICE_CANDLES].instrument_token.iloc[0] == 81153
    with pytest.raises(UnknownKeyError):
        source.fetch(
            FetchRequest(
                (STOCK_PRICE_CANDLES,),
                {"symbol": "NSE:UNKNOWN", "granularity": "1m"},
                date(2025, 1, 1),
                date(2025, 1, 2),
            )
        )


@pytest.mark.parametrize(
    "raw", [b"", b"status,error", INSTRUMENTS + b"738562,RELIANCE,NSE,NSE,EQ\n"]
)
def test_invalid_or_ambiguous_instruments_are_rejected(fake_kite, monkeypatch, raw):
    source, _, _ = fake_kite
    monkeypatch.setattr(source, "_get", lambda *args: raw)
    with pytest.raises(SourceError):
        source.fetch(request())


def test_intraday_timestamps_keep_session_date_across_utc_midnight():
    key = {"symbol": "NSE:RELIANCE", "granularity": "1d"}
    frame = parse_candles([candle("2025-01-02T00:00:00+05:30")], key, 738561)
    assert frame.date.iloc[0] == pd.Timestamp("2025-01-02")
    assert frame.timestamp.iloc[0] == pd.Timestamp("2025-01-01T18:30:00Z")


def test_persisted_cache_can_be_read_without_credentials(fake_kite, make_lake, clock, monkeypatch):
    source, calls, _ = fake_kite
    lake = make_lake()
    lake.add_dataset(stock_price_candles, source)
    before = lake.get_stock_prices("reliance", "2025-01-01", "2025-01-03", granularity="5m")
    restarted = make_lake()
    restarted.add_dataset(stock_price_candles, KiteConnectSource())
    for name in ("DSC_KITE_API_KEY", "DSC_KITE_ACCESS_TOKEN", "DSC_KITE_CREDENTIALS"):
        monkeypatch.delenv(name, raising=False)
    clock.advance(days=60)
    pd.testing.assert_frame_equal(
        before, restarted.get_stock_prices("RELIANCE", "2025-01-01", "2025-01-03", granularity="5m")
    )
    assert len(calls) == 2
    with pytest.raises(CacheMissError):
        restarted.get_stock_prices(
            "RELIANCE", "2025-01-01", "2025-01-03", granularity="1m", cache="offline"
        )


def test_gap_fetches_only_missing_days(fake_kite, make_lake):
    source, calls, _ = fake_kite
    lake = make_lake()
    lake.add_dataset(stock_price_candles, source)
    lake.get_stock_prices("RELIANCE", "2025-01-02", "2025-01-03", granularity="5m")
    lake.get_stock_prices("RELIANCE", "2025-01-01", "2025-01-05", granularity="5m")
    assert [(q["from"][:10], q["to"][:10]) for _, q in calls if q] == [
        ("2025-01-02", "2025-01-03"),
        ("2025-01-01", "2025-01-01"),
        ("2025-01-04", "2025-01-05"),
    ]


def test_later_chunk_failure_publishes_no_coverage(fake_kite, make_lake, clock):
    clock.set_india_time(2025, 2, 1)
    source, calls, outcomes = fake_kite
    outcomes.extend([response([candle()]), TemporarySourceError("rate limit")])
    lake = make_lake()
    lake.add_dataset(stock_price_candles, source)
    with pytest.raises(FetchFailedError):
        lake.get_stock_prices("RELIANCE", "2024-12-25", "2025-01-31", granularity="1m")
    assert lake.summary(STOCK_PRICE_CANDLES).empty


@pytest.mark.parametrize(
    "bad",
    [
        candle(close=float("inf")),
        ["2025-01-02T09:15:00+05:30", 100, 101, 99, 100, -1],
        candle() + [0],
    ],
)
def test_invalid_candles_never_publish_coverage(fake_kite, make_lake, bad):
    source, _, outcomes = fake_kite
    outcomes.append(response([bad]))
    lake = make_lake()
    lake.add_dataset(stock_price_candles, source)
    with pytest.raises(FetchFailedError):
        lake.get_stock_prices("RELIANCE", "2025-01-01", "2025-01-03", granularity="5m")
    assert lake.summary(STOCK_PRICE_CANDLES).empty


def test_http_signing_retries_and_redaction(monkeypatch):
    import dsc_datalake.sources.kite_connect as module

    calls = []
    outcomes = [
        HTTPError("secret-url", 429, "secret-body", {}, None),
        URLError("secret-url"),
        b"ok",
    ]

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self):
            return b"ok"

    class Opener:
        def open(self, request, timeout):
            calls.append((request, timeout))
            result = outcomes.pop(0)
            if isinstance(result, Exception):
                raise result
            return Response()

    monkeypatch.setattr(module, "build_opener", lambda *args: Opener())
    source = KiteConnectSource(
        api_key="private-key",
        access_token="private-token",
        seconds_between_calls=0,
        first_retry_wait_seconds=0,
    )
    assert source._get("/instruments/NSE") == b"ok"
    assert len(calls) == 3
    assert calls[0][0].get_header("Authorization") == "token private-key:private-token"
    assert "private" not in json.dumps(source.settings())
    assert "private" not in repr(source)
    outcomes.append(HTTPError("private-key", 403, "private-token", {}, None))
    with pytest.raises(SourceError, match="renew the login") as error:
        source._get("/instruments/NSE")
    assert "private" not in str(error.value)
    assert len(calls) == 4  # Auth failures aren't retried.


def test_credentials_file_reread_does_not_change_source_settings(tmp_path, monkeypatch):
    for name in ("DSC_KITE_API_KEY", "DSC_KITE_ACCESS_TOKEN", "DSC_KITE_CREDENTIALS"):
        monkeypatch.delenv(name, raising=False)
    path = tmp_path / "credentials.json"
    path.write_text(json.dumps({"api_key": "a", "access_token": "b"}))
    source = KiteConnectSource(credentials_file=path)
    assert source._credentials() == ("a", "b")
    settings = source.settings()
    path.write_text(json.dumps({"api_key": "a", "access_token": "c"}))
    assert source._credentials() == ("a", "c")
    assert source.settings() == settings


def test_bad_credentials_are_actionable_and_do_not_leak_paths(tmp_path, monkeypatch):
    for name in ("DSC_KITE_API_KEY", "DSC_KITE_ACCESS_TOKEN", "DSC_KITE_CREDENTIALS"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(SourceError, match="credentials missing"):
        KiteConnectSource()._credentials()
    path = tmp_path / "secret-name.json"
    path.write_text("null")
    with pytest.raises(SourceError) as error:
        KiteConnectSource(credentials_file=path)._credentials()
    assert "secret-name" not in str(error.value)


def test_unsupported_provider_or_adjustment_fails_before_fetch(fake_kite, make_lake):
    source, calls, _ = fake_kite
    lake = make_lake()
    lake.add_dataset(stock_price_candles, source)
    for options in (
        {"source": "other"},
        {"granularity": "2m"},
        {"granularity": "1m", "source": "yahoo_finance"},
        {"granularity": "5m", "adjust": "total_return"},
    ):
        with pytest.raises(ValueError):
            lake.get_stock_prices("RELIANCE", "2025-01-01", "2025-01-03", **options)
    assert calls == []


def test_default_daily_api_remains_yahoo_while_explicit_kite_day_uses_own_cache(
    fake_kite, make_lake
):
    from test_indian_stocks import FakeStockSource

    from dsc_datalake.datasets import stock_corporate_actions, stock_daily_prices

    source, calls, _ = fake_kite
    lake = make_lake()
    yahoo = FakeStockSource()
    lake.add_dataset(stock_daily_prices, yahoo)
    lake.add_dataset(stock_corporate_actions, yahoo)
    lake.add_dataset(stock_price_candles, source)
    daily = lake.get_stock_prices("RELIANCE", "2025-01-01", "2025-01-03")
    kite_day = lake.get_stock_prices("RELIANCE", "2025-01-01", "2025-01-03", source="kite_connect")
    assert "timestamp" not in daily.columns
    assert kite_day.granularity.tolist() == ["1d"]
    assert len(yahoo.calls) == 1
    assert calls[-1][0].endswith("/day")


def test_today_is_not_cached_as_complete_during_the_session(fake_kite, make_lake, clock):
    source, calls, _ = fake_kite
    lake = make_lake()
    lake.add_dataset(stock_price_candles, source)
    clock.set_india_time(2025, 1, 10, 12)
    assert lake.get_stock_prices("RELIANCE", "2025-01-10", "2025-01-10", granularity="5m").empty
    assert calls == []


def test_candle_pins_asof_and_two_version_retention_are_per_interval(fake_kite, make_lake, clock):
    source, calls, _ = fake_kite
    lake = make_lake()
    lake.add_dataset(stock_price_candles, source)
    key = {"symbol": "RELIANCE", "granularity": "5m"}
    original = lake.get_stock_prices("RELIANCE", "2025-01-01", "2025-01-03", granularity="5m")
    pin = lake.snapshot(STOCK_PRICE_CANDLES, keys=key)
    asof = lake.history(STOCK_PRICE_CANDLES, keys=key).iloc[0].published_at
    clock.advance(hours=1)
    lake.get_stock_prices("RELIANCE", "2025-01-01", "2025-01-03", granularity="5m", cache="refresh")
    pd.testing.assert_frame_equal(
        original,
        lake.get_stock_prices(
            "RELIANCE", "2025-01-01", "2025-01-03", granularity="5m", snapshot_id=pin
        ),
    )
    pd.testing.assert_frame_equal(
        original,
        lake.get_stock_prices("RELIANCE", "2025-01-01", "2025-01-03", granularity="5m", as_of=asof),
    )
    clock.advance(hours=1)
    lake.get_stock_prices("RELIANCE", "2025-01-01", "2025-01-03", granularity="1m")
    assert len(lake.history(STOCK_PRICE_CANDLES, keys=key)) == 2
    clock.advance(hours=1)
    lake.get_stock_prices("RELIANCE", "2025-01-01", "2025-01-03", granularity="5m", cache="refresh")
    count = len(calls)
    with pytest.raises(HistoryUnavailableError):
        lake.get_stock_prices(
            "RELIANCE", "2025-01-01", "2025-01-03", granularity="5m", snapshot_id=pin
        )
    assert len(calls) == count
    assert len(lake.history(STOCK_PRICE_CANDLES, keys=key)) == 2


def test_index_segment_cannot_be_used_as_equity(fake_kite, monkeypatch):
    source, _, _ = fake_kite
    raw = b"instrument_token,tradingsymbol,exchange,segment,instrument_type\n12345,RELIANCE,NSE,INDICES,EQ\n"
    monkeypatch.setattr(source, "_get", lambda *args: raw)
    with pytest.raises(UnknownKeyError):
        source.fetch(request())


def test_partial_http_body_is_a_retryable_failure(monkeypatch):
    from http.client import IncompleteRead

    import dsc_datalake.sources.kite_connect as module

    class Opener:
        def open(self, *args, **kwargs):
            raise IncompleteRead(b"partial body containing a private value")

    monkeypatch.setattr(module, "build_opener", lambda *args: Opener())
    source = KiteConnectSource(
        api_key="key", access_token="token", attempts=1, seconds_between_calls=0
    )
    with pytest.raises(TemporarySourceError) as error:
        source._get("/instruments/NSE")
    assert "private" not in str(error.value)
