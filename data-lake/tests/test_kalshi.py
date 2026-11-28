"""Synthetic wire-format fixtures, deliberately never using a real HTTP client."""

import json
from contextlib import ExitStack
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from dsc_datalake import (
    CacheMissError,
    DataLake,
    FetchFailedError,
    HistoryUnavailableError,
    kalshi_id,
)
from dsc_datalake.sources.kalshi import (
    KalshiResponse,
    kalshi_fixture_lake,
)

DAY = date(2024, 1, 1)
LAST = int(datetime(2024, 1, 2, tzinfo=UTC).timestamp())
MKT = "SYN-MARKET"
EVENT = "EVENT-NOT-FROM-MARKET"
SERIES = "SERIES-NOT-FROM-EVENT"
LIVE = f"/series/{SERIES}/markets/{MKT}/candlesticks"
ARCHIVE = f"/historical/markets/{MKT}/candlesticks"
CUT = "/historical/cutoff"
EVENT_PATH = f"/events/{EVENT}"
MARKET_PATH = f"/markets/{MKT}"
ARCH_MARKET = f"/historical/markets/{MKT}"
SMALL = "2024-01-01T00:00:00Z"
BIG = "2024-06-01T00:00:00Z"


def market(*, settled=None, result=None):
    return {
        "ticker": MKT,
        "market_type": "binary",
        "event_ticker": EVENT,
        "open_time": SMALL,
        "close_time": "2024-01-04T14:00:00Z",
        "settlement_ts": settled,
        "settlement_value_dollars": "1.0000" if result == "yes" else None,
        "status": "finalized" if result else "active",
        "result": result,
    }


def bar(*, live, quote_only=False, end=LAST, price="0.5100"):
    suffix = "_dollars" if live else ""
    ohlc = {tag + suffix: price for tag in ("open", "high", "low", "close")}
    return {
        "end_period_ts": end,
        "price": {"previous" + suffix: price} if quote_only else ohlc,
        "yes_bid": ohlc,
        "yes_ask": ohlc,
        ("volume_fp" if live else "volume"): "0.00" if quote_only else "5.25",
        ("open_interest_fp" if live else "open_interest"): "11.00",
    }


def routes(rows, *, archive=False):
    return {
        CUT: {"market_settled_ts": BIG},
        MARKET_PATH: 404 if archive else {"market": market()},
        ARCH_MARKET: {"market": market(settled="2024-01-05T14:00:00Z", result="yes")},
        EVENT_PATH: {"event": {"event_ticker": EVENT, "series_ticker": SERIES}},
        ARCHIVE if archive else LIVE: {"ticker": MKT, "candlesticks": rows},
    }


def fixture(value):
    if isinstance(value, list):
        return tuple(fixture(item) for item in value)
    if type(value) is int:
        return KalshiResponse(value, b"{}")
    return KalshiResponse(200, json.dumps(value).encode())


class Clock:
    value = datetime(2024, 7, 1, 12, 0, tzinfo=UTC)

    def __call__(self):
        return self.value


@pytest.fixture
def build():
    with ExitStack() as stack:

        def open_lake(replies, clock=None):
            clock = clock if clock is not None else Clock()
            lake = stack.enter_context(
                kalshi_fixture_lake(
                    {key: fixture(value) for key, value in replies.items()}, clock=clock
                )
            )
            simulated_get = lake._datasets["kalshi_minute_candles"][1]._get
            assert simulated_get.calls == []
            return lake, simulated_get

        yield open_lake


def test_not_registered_by_default(tmp_path):
    lake = DataLake(root=tmp_path)
    assert "kalshi_minute_candles" not in set(lake.list_datasets()["dataset"])
    with pytest.raises(KeyError, match="No dataset called"):
        lake.get_kalshi_candles(MKT, DAY, DAY)
    assert kalshi_id("market", MKT) == "kalshi:market:SYN-MARKET"
    assert kalshi_id("event", MKT) != kalshi_id("market", MKT)
    assert kalshi_id("series", MKT) != kalshi_id("event", MKT)
    with pytest.raises(ValueError):
        kalshi_id("market", "NSE:SYN")


def test_fixture_factory_rejects_callable_or_storage():
    with pytest.raises(TypeError, match="plain dict"):
        with kalshi_fixture_lake(lambda *_: None):
            pass
    with pytest.raises(TypeError, match="unexpected keyword"):
        kalshi_fixture_lake({}, root="production")


def test_old_live_window_midnight_quote_only_and_revision(build):
    clock = Clock()
    rows = [bar(live=True, quote_only=True, end=LAST - 60), bar(live=True)]
    replies = routes(rows)
    replies[LIVE] = [replies[LIVE], routes([bar(live=True, price="0.6000")])[LIVE]]
    lake, get = build(replies, clock)
    candles = lake.get_kalshi_candles(MKT, str(DAY), DAY)
    assert len(candles) == 2
    assert list(candles.date.dt.date) == [DAY, DAY]
    assert candles.end_at.iloc[1].date() == date(2024, 1, 2)
    assert candles.yes_bid_open_usd.iloc[0] == Decimal("0.5100")
    assert candles.price_previous_usd.iloc[0] == Decimal("0.5100")
    assert candles.price_open_usd.iloc[0] is None
    assert candles.volume_contracts.iloc[1] == Decimal("5.25")
    assert get.calls[-1] == (
        LIVE,
        {
            "start_ts": LAST - 86400 + 60,
            "end_ts": LAST,
            "period_interval": 1,
            "include_latest_before_start": "false",
        },
    )
    first_known = clock.value
    facts = lake.get_kalshi_market_observations(MKT, DAY, DAY, cache="offline")
    assert facts.series_id.iloc[0] == kalshi_id("series", SERIES)
    assert facts.event_id.iloc[0] == kalshi_id("event", EVENT)
    assert facts.route.iloc[0] == "live"
    assert facts.provider_bar_count.iloc[0] == 2
    assert len(get.calls) == 4
    with pytest.raises((FetchFailedError, HistoryUnavailableError)):
        lake.get_kalshi_candles(MKT, DAY, DAY, as_of=first_known - timedelta(seconds=1))
    pin = lake.snapshot("kalshi_minute_candles", keys=MKT)
    clock.value += timedelta(hours=1)
    assert lake.get_kalshi_candles(MKT, DAY, DAY, cache="refresh").price_open_usd.iloc[
        0
    ] == Decimal("0.6000")
    assert len(lake.get_kalshi_candles(MKT, DAY, DAY, as_of=first_known)) == 2
    assert len(lake.get_kalshi_candles(MKT, DAY, DAY, snapshot_id=pin)) == 2
    assert len(get.calls) == 8


def test_archive_and_settlement_is_not_close_or_observation(build):
    lake, get = build(routes([bar(live=False)], archive=True))
    facts = lake.get_kalshi_market_observations(MKT, DAY, DAY)
    assert facts.route.iloc[0] == "archive"
    assert facts.close_at.iloc[0] < facts.settled_at.iloc[0] < facts.observed_at.iloc[0]
    assert facts.result.iloc[0] == "yes"
    assert facts.settlement_value_usd.iloc[0] == Decimal("1")
    assert len(lake.get_kalshi_candles(MKT, DAY, DAY, cache="offline")) == 1
    assert get.calls[-1][0] == ARCHIVE
    assert "include_latest_before_start" not in get.calls[-1][1]


def test_migration_404_then_archive_recheck(build):
    replies = routes([bar(live=False)], archive=True)
    replies[MARKET_PATH] = [{"market": market()}, 404]
    replies[LIVE] = 404
    lake, get = build(replies)
    assert lake.get_kalshi_market_observations(MKT, DAY, DAY).route.iloc[0] == "archive"
    assert [path for path, _ in get.calls].count(CUT) == 2


def test_known_empty_distinct_from_missing(build):
    lake, _ = build(routes([]))
    assert lake.get_kalshi_candles(MKT, DAY, DAY).empty
    facts = lake.get_kalshi_market_observations(MKT, DAY, DAY, cache="offline")
    assert facts.window_status.iloc[0] == "provider_empty"
    assert facts.provider_bar_count.iloc[0] == 0


@pytest.mark.parametrize(
    "replacement",
    [
        404,
        503,
        {"ticker": "WRONG", "candlesticks": []},
        {"ticker": MKT, "candlesticks": [], "cursor": "partial"},
        {"ticker": MKT, "candlesticks": [bar(live=True, end=LAST - 86400)]},
        {"ticker": MKT, "candlesticks": [bar(live=False)]},
        {"ticker": MKT, "candlesticks": [bar(live=True), bar(live=True, price="0.6000")]},
    ],
)
def test_failure_does_not_publish_coverage(build, replacement):
    replies = routes([])
    replies[LIVE] = replacement
    lake, get = build(replies)
    with pytest.raises(FetchFailedError):
        lake.get_kalshi_candles(MKT, DAY, DAY)
    with pytest.raises(CacheMissError):
        lake.get_kalshi_market_observations(MKT, DAY, DAY, cache="offline")
    assert [path for path, _ in get.calls].count(CUT) == (2 if replacement == 404 else 1)


def test_very_recent_window_fails_closed(build):
    clock = Clock()
    clock.value = datetime(2024, 1, 2, 0, 4, 59, tzinfo=UTC)
    lake, get = build(routes([]), clock)
    with pytest.raises(ValueError, match="00:05 UTC"):
        lake.get_kalshi_candles(MKT, DAY, DAY)
    assert get.calls == []
    clock.value += timedelta(seconds=1)
    assert lake.get_kalshi_candles(MKT, DAY, DAY).empty


def test_real_factory_uses_explicit_generic_storage_without_api_call(monkeypatch, tmp_path):
    from dsc_datalake import LocalStorage, Settings, kalshi_lake
    from dsc_datalake.sources import kalshi
    from dsc_datalake.storage.copy import walk_files

    def no_network(*args, **kwargs):
        pytest.fail("Registration and offline miss must not contact Kalshi")

    monkeypatch.setattr(kalshi, "build_opener", no_network)
    storage = LocalStorage(tmp_path)
    with pytest.raises(ValueError, match="destination selected"):
        kalshi_lake(settings=Settings())
    lake = kalshi_lake(storage=storage)
    assert set(lake.list_datasets()["source"]) == {"kalshi"}
    with pytest.raises(CacheMissError):
        lake.get_kalshi_candles(MKT, DAY, DAY, cache="offline")
    assert not list(walk_files(storage))
    with pytest.raises(ValueError, match="namespace"):
        lake.storage.write_bytes("../escape", b"no")


def test_copy_rejects_ancestor_and_direct_generic_restricted_paths(tmp_path):
    from dsc_datalake import LocalStorage, copy_storage, kalshi_lake

    source = LocalStorage(tmp_path / "source")
    target = LocalStorage(tmp_path / "target")
    source.write_bytes("ordinary/data", b"ordinary")
    source.write_bytes("_restricted_kalshi/_revisions/raw.json", b"restricted")
    with pytest.raises(PermissionError, match="no files"):
        copy_storage(source, target, overwrite=True)
    assert list(target.list_folders("")) == []
    direct_local = LocalStorage(tmp_path / "source" / "_restricted_kalshi")
    portable = kalshi_lake(storage=source).storage
    for restricted in (direct_local, portable):
        with pytest.raises(PermissionError, match="restricted Kalshi"):
            copy_storage(restricted, target)
        with pytest.raises(PermissionError, match="restricted Kalshi"):
            copy_storage(target, restricted)


@pytest.mark.parametrize("status", [302, 401, 403, 429, 503])
def test_public_get_never_redirects_or_retries_on_rejection(monkeypatch, status):
    from urllib.error import HTTPError

    from dsc_datalake import SourceError
    from dsc_datalake.sources import kalshi

    received = []

    class Opener:
        def open(self, req, timeout):
            received.append((req, timeout))
            raise HTTPError(req.full_url, status, "synthetic", {}, None)

    def opener(handler):
        assert handler.redirect_request(None, None, 302, None, {}, "https://foreign") is None
        return Opener()

    monkeypatch.setattr(kalshi, "build_opener", opener)
    getter = kalshi._PublicGet()
    with pytest.raises(SourceError, match=f"HTTP {status}"):
        getter.get("/historical/cutoff", {})
    assert len(received) == 1
    req, _ = received[0]
    assert req.method == "GET"
    assert req.full_url == kalshi.KALSHI_API + "/historical/cutoff"
    assert not req.has_header("Authorization")
    assert not req.has_header("Cookie")
    with pytest.raises(SourceError, match="unapproved endpoint"):
        getter.get("/portfolio/balance", {})
    assert len(received) == 1


def test_rights_registry_is_limited_and_does_not_register():
    from dsc_datalake import load_registry

    registry = load_registry()
    for name in ("kalshi_minute_candles", "kalshi_market_observations"):
        entry = registry[name]
        assert entry.status == "Limited"
        assert entry.metadata["coverage"] is None
        assert not entry.metadata["license"]


def test_failed_refresh_preserves_accepted_revision(build):
    replies = routes([bar(live=True)])
    replies[LIVE] = [replies[LIVE], 503]
    lake, get = build(replies)
    assert len(lake.get_kalshi_candles(MKT, DAY, DAY)) == 1
    with pytest.raises(FetchFailedError):
        lake.get_kalshi_candles(MKT, DAY, DAY, cache="refresh")
    assert len(lake.get_kalshi_candles(MKT, DAY, DAY, cache="offline")) == 1
    assert len(get.calls) == 8


def test_minute_boundary_belongs_to_preceding_day_and_no_missing_rows_are_filled(build):
    day2 = DAY + timedelta(days=1)
    replies = routes([])
    replies[LIVE] = [
        {"ticker": MKT, "candlesticks": [bar(live=True), bar(live=True)]},
        {
            "ticker": MKT,
            "candlesticks": [bar(live=True, end=LAST + 60), bar(live=True, end=LAST + 180)],
        },
    ]
    lake, get = build(replies)
    rows = lake.get_kalshi_candles(MKT, DAY, day2)
    assert list(rows.date.dt.date) == [DAY, day2, day2]
    assert list(rows.end_at.astype("int64") // 1_000_000) == [LAST, LAST + 60, LAST + 180]
    reqs = [params for path, params in get.calls if path == LIVE]
    assert reqs[0]["end_ts"] + 60 == reqs[1]["start_ts"]
    assert {p["include_latest_before_start"] for p in reqs} == {"false"}


def test_generic_get_cannot_request_bulk_or_missing_ranges(build):
    lake, get = build(routes([]))
    with pytest.raises(ValueError, match="one market"):
        lake.get("kalshi_minute_candles", keys=[MKT, "SECOND"], start=DAY, end=DAY)
    with pytest.raises(ValueError, match="explicit UTC"):
        lake.get("kalshi_minute_candles", keys=MKT, start=DAY)
    assert not get.calls


def test_stale_cutoff_rediscovered_once_when_metadata_is_already_archived(build):
    replies = routes([bar(live=False)], archive=True)
    replies[CUT] = [{"market_settled_ts": SMALL}, {"market_settled_ts": BIG}]
    lake, get = build(replies)
    result = lake.get_kalshi_market_observations(MKT, DAY, DAY)
    assert result.route.iloc[0] == "archive"
    assert [p for p, _ in get.calls].count(CUT) == 2


@pytest.mark.parametrize(
    "payload",
    [
        b'{"ticker":"WRONG","ticker":"SYN-MARKET","candlesticks":[]}',
        b'{"ticker":"SYN-MARKET","candlesticks":[],"any_outer_value":NaN}',
        b'{"ticker":"SYN-MARKET","candlesticks":[],"any_outer_value":Infinity}',
    ],
)
def test_ambiguous_or_nonstandard_json_cannot_establish_coverage(payload):
    responses = {path: fixture(item) for path, item in routes([]).items()}
    responses[LIVE] = KalshiResponse(200, payload)
    with kalshi_fixture_lake(responses, clock=Clock()) as lake:
        with pytest.raises(FetchFailedError, match="valid JSON"):
            lake.get_kalshi_candles(MKT, DAY, DAY)
        with pytest.raises(CacheMissError):
            lake.get_kalshi_candles(MKT, DAY, DAY, cache="offline")


def test_portable_storage_reopens_and_resumes_without_retrieval(monkeypatch, tmp_path):
    from dsc_datalake import LocalStorage, kalshi_lake
    from dsc_datalake.sources import kalshi
    from dsc_datalake.storage.copy import walk_files

    storage = LocalStorage(tmp_path)
    replies = {path: fixture(item) for path, item in routes([bar(live=True)]).items()}
    calls = []

    def fixture_only(self, path, params):
        calls.append(path)
        return replies[path]

    monkeypatch.setattr(kalshi._PublicGet, "get", fixture_only)
    first = kalshi_lake(storage=storage)
    assert len(first.get_kalshi_candles(MKT, DAY, DAY)) == 1
    assert len(calls) == 4
    data_paths = [p for p in walk_files(storage) if not p.startswith("_locks/")]
    assert data_paths
    assert all(p.startswith("_restricted_kalshi/") for p in data_paths)
    assert any(p.endswith("/original.bin") for p in data_paths)
    second = kalshi_lake(root=tmp_path)
    assert len(second.get_kalshi_candles(MKT, DAY, DAY)) == 1
    assert len(second.get_kalshi_market_observations(MKT, DAY, DAY, cache="offline")) == 1
    assert len(calls) == 4
    assert [p for p in walk_files(storage) if not p.startswith("_locks/")] == data_paths


def test_window_companion_keeps_candle_revision_across_concurrent_refresh(build, monkeypatch):
    replies = routes([bar(live=True)])
    replies[LIVE] = [replies[LIVE], {"ticker": MKT, "candlesticks": []}]
    lake, _ = build(replies)
    retained = lake._cache.read_selection

    def after_refresh(*args, **kwargs):
        assert lake.get_kalshi_candles(MKT, DAY, DAY, cache="refresh").empty
        return retained(*args, **kwargs)

    monkeypatch.setattr(lake._cache, "read_selection", after_refresh)
    rows, facts = lake.get_kalshi_window(MKT, DAY, DAY)
    assert len(rows) == 1
    assert facts.window_status.tolist() == ["provider_rows"]
    assert facts.provider_bar_count.tolist() == [1]
    assert lake.get_kalshi_candles(MKT, DAY, DAY, cache="offline").empty
