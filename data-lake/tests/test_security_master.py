"""Dated identity evidence must not turn today's symbols into historical truth."""

import base64
import hashlib
import json
from datetime import UTC, date, datetime
from urllib.error import HTTPError, URLError

import pandas as pd
import pytest

from dsc_datalake import (
    AmbiguousIdentityError,
    FetchFailedError,
    FetchRequest,
    HistoryUnavailableError,
    UnknownIdentityError,
    resolve_security,
)
from dsc_datalake.checks import find_problems, fix_column_types
from dsc_datalake.datasets import SECURITY_MASTER, security_master
from dsc_datalake.datasets.security_master import clean_isin, listing_id, security_id
from dsc_datalake.sources import SourceError, TemporarySourceError
from dsc_datalake.sources.nse_security_master import (
    NSE_FILES,
    NseSecurityMasterSource,
    parse_equities,
)

NOW = datetime(2025, 1, 10, 10, tzinfo=UTC)
EQUITIES = b"SYMBOL,NAME OF COMPANY, SERIES, DATE OF LISTING, PAID UP VALUE, MARKET LOT, ISIN NUMBER, FACE VALUE\nRELIANCE,Reliance Industries Limited,EQ,29-NOV-1995,10,1,INE002A01018,10\nTCS,Tata Consultancy Services Limited,EQ,25-AUG-2004,1,1,INE467B01029,1\n"
SYMBOLS = b"NAME OF THE COMPANY,OLD SYMBOL,NEW SYMBOL,EFFECTIVE DATE\nCompany,OLD,NEW,01-JAN-2020\n"
NAMES = b"SYMBOL,OLD NAME OF THE COMPANY,NEW NAME OF THE COMPANY,EFFECTIVE DATE\nNEW,Old Name,New Name,01-JAN-2020\n"


def master(raw=EQUITIES, observed_at=NOW):
    return fix_column_types(parse_equities(raw, observed_at=observed_at), security_master)


@pytest.fixture
def fake_nse(monkeypatch, clock):
    source = NseSecurityMasterSource(clock=clock, first_retry_wait_seconds=0)
    calls = []
    payloads = {
        NSE_FILES["equities"]: EQUITIES,
        NSE_FILES["symbol_changes"]: SYMBOLS,
        NSE_FILES["name_changes"]: NAMES,
    }

    def download(url):
        calls.append(url)
        result = payloads[url]
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(source, "_download", download)
    return source, calls, payloads


@pytest.fixture
def identity_lake(make_lake, fake_nse):
    source, _, _ = fake_nse
    lake = make_lake()
    lake.add_dataset(security_master, source)
    return lake


@pytest.mark.parametrize("isin", ["INE002A01018", "INE467B01029", "INE466L01038"])
def test_security_ids_are_deterministic_and_not_tickers(isin):
    assert clean_isin(isin.lower()) == isin
    assert security_id(isin) == security_id(isin.lower())
    assert security_id(isin).startswith("sec_")


@pytest.mark.parametrize("isin", ["", "RELIANCE", "INE002A01019", "123456789012", "IN E002A01018"])
def test_bad_isins_are_not_ids(isin):
    with pytest.raises(ValueError):
        security_id(isin)


def test_nse_list_records_observation_not_invented_alias_or_issuer_history():
    frame = master()
    assert len(frame) == 2
    assert frame.issuer_id.isna().all()
    assert frame.delisting_date.isna().all()
    assert frame.available_at.iloc[0] == pd.Timestamp(NOW)
    assert str(frame.available_at.dt.tz) == "UTC"
    assert frame.validity_basis.unique().tolist() == ["observed_day"]
    assert pd.Timestamp(frame.valid_from.iloc[0]) == pd.Timestamp("2025-01-10")
    assert pd.Timestamp(frame.valid_to.iloc[0]) == pd.Timestamp("2025-01-11")
    assert pd.Timestamp(frame.listing_date.iloc[0]) == pd.Timestamp("1995-11-29")
    assert frame.evidence_sha256.iloc[0] == hashlib.sha256(EQUITIES).hexdigest()
    assert not find_problems(frame, security_master, {})


def test_current_ticker_cannot_resolve_a_past_session():
    frame = master()
    assert resolve_security(frame, "RELIANCE", "2025-01-10").isin == "INE002A01018"
    assert resolve_security(frame, "INE002A01018", "2025-01-10").symbol == "RELIANCE"
    with pytest.raises(UnknownIdentityError):
        resolve_security(frame, "RELIANCE", "2020-01-01")
    with pytest.raises(UnknownIdentityError):
        resolve_security(frame, "RELIANCE", "2025-01-11")


def test_rename_retains_security_and_venue_listing_ids():
    before = master().iloc[[0]].copy()
    before["symbol"] = "OLD"
    before["validity_basis"] = "verified_interval"
    before["valid_from"] = pd.Timestamp("2020-01-01")
    before["valid_to"] = pd.Timestamp("2023-01-01")
    after = before.copy()
    after["symbol"] = "NEW"
    after["valid_from"] = pd.Timestamp("2023-01-01")
    after["valid_to"] = pd.Timestamp("2026-01-01")
    frame = pd.concat([before, after], ignore_index=True)
    old = resolve_security(frame, "OLD", "2022-12-31")
    new = resolve_security(frame, "NEW", "2023-01-01")
    assert old.instrument_id == new.instrument_id
    assert old.listing_id == new.listing_id
    with pytest.raises(UnknownIdentityError):
        resolve_security(frame, "OLD", "2023-01-01")


def test_ticker_reuse_does_not_join_unrelated_securities():
    frame = master()
    frame["symbol"] = "REUSED"
    frame["validity_basis"] = "verified_interval"
    frame.loc[0, ["valid_from", "valid_to"]] = [
        pd.Timestamp("2020-01-01"),
        pd.Timestamp("2023-01-01"),
    ]
    frame.loc[1, ["valid_from", "valid_to"]] = [
        pd.Timestamp("2023-01-01"),
        pd.Timestamp("2026-01-01"),
    ]
    assert (
        resolve_security(frame, "REUSED", "2022-12-31").instrument_id
        != resolve_security(frame, "REUSED", "2023-01-01").instrument_id
    )


def test_share_classes_have_distinct_ids_even_with_a_verified_common_issuer():
    frame = master()
    frame["issuer_id"] = "issuer_explicitly_verified"
    frame["company_name"] = "Same issuer"
    first = resolve_security(frame, "RELIANCE", "2025-01-10")
    second = resolve_security(frame, "TCS", "2025-01-10")
    assert first.issuer_id == second.issuer_id
    assert first.instrument_id != second.instrument_id


def test_same_security_on_two_venues_has_separate_listing_ids():
    first = master().iloc[[0]].copy()
    second = first.copy()
    second["exchange"] = "BSE"
    second["listing_id"] = second.instrument_id.map(lambda i: listing_id(i, "BSE"))
    frame = pd.concat([first, second], ignore_index=True)
    nse = resolve_security(frame, "RELIANCE", "2025-01-10")
    bse = resolve_security(frame, "RELIANCE", "2025-01-10", exchange="BSE")
    assert nse.instrument_id == bse.instrument_id
    assert nse.listing_id != bse.listing_id


def test_unknown_isin_change_is_not_a_smooth_continuation():
    frame = master()
    frame["company_name"] = "Same company name"
    assert frame.instrument_id.nunique() == 2
    # Merger/demerger/predecessor relationships need separate reviewed evidence.
    assert frame.issuer_id.isna().all()


def test_delisted_evidence_resolves_only_before_exclusive_end():
    frame = master().iloc[[0]].copy()
    frame["validity_basis"] = "verified_interval"
    frame["valid_from"] = pd.Timestamp("2020-01-01")
    frame["valid_to"] = pd.Timestamp("2026-01-01")
    frame["delisting_date"] = pd.Timestamp("2024-01-01")
    assert resolve_security(frame, "RELIANCE", "2023-12-31").symbol == "RELIANCE"
    with pytest.raises(UnknownIdentityError):
        resolve_security(frame, "RELIANCE", "2024-01-01")


def test_ambiguous_alias_or_series_is_an_error():
    frame = master()
    frame["symbol"] = "SAME"
    with pytest.raises(AmbiguousIdentityError):
        resolve_security(frame, "SAME", "2025-01-10")
    frame.loc[1, "series"] = "BE"
    assert resolve_security(frame, "SAME", "2025-01-10", series="BE").isin == "INE467B01029"


def test_evidence_knowledge_time_never_becomes_listing_date():
    frame = master()
    with pytest.raises(UnknownIdentityError):
        resolve_security(frame, "TCS", "2025-01-10", known_at="2025-01-10T09:59:59Z")
    assert resolve_security(frame, "TCS", "2025-01-10", known_at=NOW).issuer_id is None
    with pytest.raises(ValueError, match="timezone-aware"):
        resolve_security(frame, "TCS", "2025-01-10", known_at="2025-01-10")
    with pytest.raises(ValueError, match="disagree"):
        resolve_security(frame, "BSE:TCS", "2025-01-10")


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"<html>blocked</html>",
        EQUITIES.replace(b"ISIN NUMBER", b"BROKEN"),
        EQUITIES + b"truncated,row\n",
        EQUITIES.replace(b"INE002A01018", b"INE002A01019"),
    ],
)
def test_bad_equity_file_is_not_successful_empty_coverage(raw):
    with pytest.raises(SourceError):
        parse_equities(raw, observed_at=NOW)


def test_source_preserves_three_original_files_without_guessing_rename_links(fake_nse, clock):
    source, calls, _ = fake_nse
    result = source.fetch(
        FetchRequest((SECURITY_MASTER,), {}, date(2025, 1, 10), date(2025, 1, 10))
    )
    assert calls == list(NSE_FILES.values())
    bundle = json.loads(result.raw_payload)
    assert bundle["unresolved_evidence"] == ["symbol_changes", "name_changes"]
    assert base64.b64decode(bundle["files"]["equities"]["body_base64"]) == EQUITIES
    assert bundle["files"]["symbol_changes"]["rows"] == 1
    assert result.published_at is result.completeness_evidence is None
    assert "OLD" not in result.tables[SECURITY_MASTER].symbol.tolist()


def test_historical_miss_is_rejected_before_any_network_request(fake_nse):
    source, calls, _ = fake_nse
    with pytest.raises(SourceError, match="cannot establish missing historical"):
        source.fetch(FetchRequest((SECURITY_MASTER,), {}, date(2020, 1, 1), date(2020, 1, 1)))
    assert calls == []


def test_current_day_master_is_a_cache_miss_not_a_daily_scheduled_refresh(
    identity_lake, fake_nse, clock
):
    source, calls, _ = fake_nse
    first = identity_lake.get_security_master()
    assert len(calls) == 3
    pd.testing.assert_frame_equal(first, identity_lake.get_security_master())
    assert len(calls) == 3
    clock.advance(days=1)
    # Asking for a new observation day fills only that missing day.
    second = identity_lake.get_security_master()
    assert len(calls) == 6
    assert second.observation_date.iloc[0] == pd.Timestamp("2025-01-11")
    pd.testing.assert_frame_equal(first, identity_lake.get_security_master("2025-01-10"))
    assert len(calls) == 6


def test_older_observed_securities_survive_removal_and_restart(
    identity_lake, fake_nse, clock, make_lake
):
    source, calls, payloads = fake_nse
    before = identity_lake.resolve_security("TCS", "2025-01-10")
    payloads[NSE_FILES["equities"]] = (
        EQUITIES.splitlines(keepends=True)[0] + EQUITIES.splitlines(keepends=True)[1]
    )
    clock.advance(days=1)
    identity_lake.get_security_master()
    with pytest.raises(UnknownIdentityError):
        identity_lake.resolve_security("TCS", "2025-01-11")
    restarted = make_lake()
    restarted.add_dataset(security_master, source)
    assert restarted.resolve_security("TCS", "2025-01-10", cache="offline") == before
    # Disappearance is not a verified delisting date.
    assert restarted.get_security_master("2025-01-10", cache="offline").delisting_date.isna().all()


def test_no_knowledge_before_ingestion_and_pruned_pins_expire(identity_lake, fake_nse, clock):
    _, calls, _ = fake_nse
    first = identity_lake.get_security_master()
    pin = identity_lake.snapshot(SECURITY_MASTER)
    recorded = identity_lake.history(SECURITY_MASTER).iloc[0].published_at
    with pytest.raises(HistoryUnavailableError):
        identity_lake.get_security_master("2025-01-10", as_of="2020-01-01T00:00:00Z")
    pd.testing.assert_frame_equal(
        first, identity_lake.get_security_master("2025-01-10", as_of=recorded)
    )
    for _ in range(2):
        clock.advance(minutes=1)
        identity_lake.get_security_master(cache="refresh")
    count = len(calls)
    identity_lake.prune(SECURITY_MASTER)
    with pytest.raises(HistoryUnavailableError):
        identity_lake.get_security_master("2025-01-10", snapshot_id=pin)
    assert len(calls) == count
    assert len(identity_lake.history(SECURITY_MASTER)) == 2


def test_no_current_list_substitution_for_uncached_past_day(identity_lake, fake_nse):
    _, calls, _ = fake_nse
    with pytest.raises(FetchFailedError, match="cannot establish missing historical"):
        identity_lake.get_security_master("2020-01-01")
    assert calls == []
    assert identity_lake.summary(SECURITY_MASTER).empty


def test_download_or_change_file_failure_cannot_publish_partial_coverage(identity_lake, fake_nse):
    _, _, payloads = fake_nse
    payloads[NSE_FILES["name_changes"]] = SourceError("not available")
    with pytest.raises(FetchFailedError):
        identity_lake.get_security_master()
    assert identity_lake.summary(SECURITY_MASTER).empty


def test_duplicate_alias_evidence_is_rejected_before_publication(identity_lake, fake_nse):
    _, _, payloads = fake_nse
    payloads[NSE_FILES["equities"]] = EQUITIES + EQUITIES.splitlines(keepends=True)[1]
    with pytest.raises(FetchFailedError):
        identity_lake.get_security_master()
    assert identity_lake.summary(SECURITY_MASTER).empty


def test_nse_http_failures_are_explicit_and_sanitized(monkeypatch):
    import dsc_datalake.sources.nse_security_master as module

    results = [HTTPError("private", 429, "private", {}, None), URLError("private"), b"csv"]

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self):
            return b"csv"

    class Opener:
        def open(self, *args, **kwargs):
            result = results.pop(0)
            if isinstance(result, Exception):
                raise result
            return Response()

    monkeypatch.setattr(module, "build_opener", lambda *args: Opener())
    source = NseSecurityMasterSource(first_retry_wait_seconds=0)
    assert source._download(NSE_FILES["equities"]) == b"csv"
    results.append(HTTPError("private", 404, "private", {}, None))
    with pytest.raises(SourceError) as error:
        source._download(NSE_FILES["equities"])
    assert "private" not in str(error.value)
    results.append(URLError("private"))
    source.attempts = 1
    with pytest.raises(TemporarySourceError):
        source._download(NSE_FILES["equities"])


def test_clock_rollover_rejects_ambiguous_observation_day(fake_nse, clock, monkeypatch):
    source, _, _ = fake_nse
    moments = iter([clock.now, clock.now + pd.Timedelta(days=1)])
    source.clock = lambda: next(moments)
    with pytest.raises(SourceError, match="day changed"):
        source.fetch(FetchRequest((SECURITY_MASTER,), {}, date(2025, 1, 10), date(2025, 1, 10)))


def test_naive_source_clock_is_not_interpreted_in_local_machine_time():
    source = NseSecurityMasterSource(clock=lambda: datetime(2025, 1, 10))
    with pytest.raises(ValueError, match="timezone-aware"):
        source.fetch(FetchRequest((SECURITY_MASTER,), {}, date(2025, 1, 10), date(2025, 1, 10)))
