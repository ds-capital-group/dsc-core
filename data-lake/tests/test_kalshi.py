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


def azure_selector(*, host, container="fake-lake", prefix="_restricted_kalshi", **options):
    pytest.importorskip("azure.storage.blob")
    from azure.storage.blob import ContainerClient

    from dsc_datalake.storage.azure_blob_storage import AzureBlobStorage

    return AzureBlobStorage(
        ContainerClient(f"https://{host}", container, **{"permit_redirects": False, **options}),
        prefix=prefix,
    )


def approval_fixture(**overrides):
    from dsc_datalake import KalshiAzureApproval

    return KalshiAzureApproval(
        **{
            "account": "fixtureaccount",
            "container": "fake-lake",
            "prefix": "_restricted_kalshi",
            "approval_reference": "UNIT-TEST-ONLY",
            "approved_by": "Synthetic Test",
            "approved_on": date(2024, 1, 1),
            **overrides,
        }
    )


def test_real_factory_does_not_connect_at_registration_and_checks_actual_storage(
    monkeypatch, tmp_path
):
    from dsc_datalake import LocalStorage, kalshi_azure_lake
    from dsc_datalake.sources import kalshi

    storage = azure_selector(host="fixtureaccount.blob.core.windows.net")

    def no_network(*args, **kwargs):
        pytest.fail("Registration or rejected query must not invoke a network client")

    monkeypatch.setattr(kalshi, "build_opener", no_network)
    monkeypatch.setattr(storage.container, "list_blobs", no_network)
    lake = kalshi_azure_lake(storage, approval=approval_fixture())
    assert set(lake.list_datasets()["source"]) == {"kalshi"}
    lake._cache.storage = LocalStorage(tmp_path)
    with pytest.raises(ValueError, match="storage changed"):
        lake.get_kalshi_candles(MKT, DAY, DAY, cache="offline")


@pytest.mark.parametrize(
    "host,container,prefix",
    [
        ("otheraccount.blob.core.windows.net", "fake-lake", "_restricted_kalshi"),
        ("fixtureaccount.blob.core.windows.net.example", "fake-lake", "_restricted_kalshi"),
        ("fixtureaccount.blob.core.windows.net:444", "fake-lake", "_restricted_kalshi"),
        ("fixtureaccount.blob.core.windows.net", "other-lake", "_restricted_kalshi"),
        ("fixtureaccount.blob.core.windows.net", "fake-lake", "unapproved/_restricted_kalshi"),
    ],
)
def test_reject_mismatched_azure_binding(host, container, prefix):
    from dsc_datalake import kalshi_azure_lake

    storage = azure_selector(host=host, container=container, prefix=prefix)
    with pytest.raises(ValueError, match="does not match"):
        kalshi_azure_lake(storage, approval=approval_fixture())


def test_copy_rejects_walking_parent_and_direct_azure_prefix(tmp_path):
    from dsc_datalake import LocalStorage, copy_storage

    source = LocalStorage(tmp_path / "source")
    target = LocalStorage(tmp_path / "target")
    source.write_bytes("ordinary/data", b"ordinary")
    source.write_bytes("team/_restricted_kalshi/_revisions/raw.json", b"private")
    with pytest.raises(PermissionError, match="no files"):
        copy_storage(source, target, overwrite=True)
    assert list(target.list_folders("")) == []
    storage = azure_selector(host="fixtureaccount.blob.core.windows.net")
    with pytest.raises(PermissionError, match="restricted Kalshi"):
        copy_storage(storage, target)
    with pytest.raises(PermissionError, match="restricted Kalshi"):
        copy_storage(target, storage)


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
    getter = kalshi._PublicGet(lambda: None)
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


@pytest.mark.parametrize(
    "settings",
    [
        {"secondary_hostname": "unapproved.example", "retry_to_secondary": True},
        {"secondary_hostname": "unapproved.example"},
        {"retry_to_secondary": True},
        {"permit_redirects": True},
        {"connection_verify": False},
        {"connection_verify": "/unreviewed/custom-ca.pem"},
    ],
)
def test_reject_sdk_route_changes_even_with_canonical_primary(settings):
    from dsc_datalake import kalshi_azure_lake

    storage = azure_selector(host="fixtureaccount.blob.core.windows.net", **settings)
    assert storage.container.url == "https://fixtureaccount.blob.core.windows.net/fake-lake"
    with pytest.raises(ValueError, match="redirects and secondary retries disabled"):
        kalshi_azure_lake(storage, approval=approval_fixture())


def test_same_azure_selector_renewed_approval_keeps_cache_and_original_audit(monkeypatch, tmp_path):
    from dsc_datalake import LocalStorage, Storage, kalshi_azure_lake
    from dsc_datalake.sources import kalshi
    from dsc_datalake.storage.copy import walk_files

    storage = azure_selector(host="fixtureaccount.blob.core.windows.net")
    local = LocalStorage(tmp_path)
    # All operations are redirected to pytest's local tmp directory; no real Azure/API traffic.
    for name in Storage.__abstractmethods__:
        monkeypatch.setattr(storage, name, getattr(local, name))
    replies = {path: fixture(item) for path, item in routes([bar(live=True)]).items()}
    calls = []

    def fixture_only(self, path, params):
        self.check_binding()
        calls.append(path)
        return replies[path]

    monkeypatch.setattr(kalshi._PublicGet, "get", fixture_only)
    first = kalshi_azure_lake(storage, approval=approval_fixture())
    assert len(first.get_kalshi_candles(MKT, DAY, DAY)) == 1
    assert len(calls) == 4
    before = list(walk_files(local))
    first_receipts = [p for p in before if p.endswith("/original.bin")]
    assert len(first_receipts) == 1
    first_body = local.read_bytes(first_receipts[0])
    assert json.loads(first_body)["approval"]["reference"] == "UNIT-TEST-ONLY"
    renewed = kalshi_azure_lake(
        storage,
        approval=approval_fixture(
            approval_reference="RENEWED-FIXTURE", approved_on=date(2024, 3, 1)
        ),
    )
    assert len(renewed.get_kalshi_candles(MKT, DAY, DAY)) == 1
    assert len(calls) == 4
    assert list(walk_files(local)) == before
    assert local.read_bytes(first_receipts[0]) == first_body
    assert len(renewed.get_kalshi_candles(MKT, DAY, DAY, cache="refresh")) == 1
    assert len(calls) == 8
    assert {
        json.loads(local.read_bytes(p))["approval"]["reference"]
        for p in walk_files(local)
        if p.endswith("/original.bin")
    } == {"UNIT-TEST-ONLY", "RENEWED-FIXTURE"}
