"""Reproducible reads, crash publication, receipts, kept history and explicit pruning."""

import hashlib
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta

import pandas as pd
import pytest
from fake_source import ALL_TEST_DATASETS, DAILY_VALUES, FakeSource

from dsc_datalake import (
    CacheMissError,
    DataIntegrityError,
    FetchFailedError,
    FetchResult,
    HistoryUnavailableError,
)
from dsc_datalake.revisions import revision_folder


@pytest.fixture
def source():
    return FakeSource()


@pytest.fixture
def lake(make_lake, source):
    lake = make_lake()
    for dataset in ALL_TEST_DATASETS:
        lake.add_dataset(dataset, source)
    return lake


def get(lake, **options):
    return lake.get("daily_values", keys="apple", start="2025-01-01", end="2025-01-05", **options)


def files(lake):
    return lake.storage.list_files("daily_values/fake/%61%70%70%6C%65")


def test_pin_and_as_of_reproduce_the_previous_revision(lake, source, clock):
    before = get(lake)
    first_time = clock()
    pin = lake.snapshot("daily_values", keys="apple")
    calls = len(source.calls)
    clock.advance(hours=1)
    source.multiplier = 2
    latest = get(lake, cache="refresh")
    assert not latest.equals(before)
    pd.testing.assert_frame_equal(before, get(lake, snapshot_id=pin))
    pd.testing.assert_frame_equal(before, get(lake, as_of=first_time))
    assert len(source.calls) == calls + 1
    assert len(lake.history("daily_values", keys="apple")) == 2


def test_every_version_stays_readable_until_it_is_pruned(lake, source, clock):
    first = get(lake)
    oldest_files = set(files(lake)) - {"_key.json"}
    old_receipt = lake.receipts("daily_values", keys="apple")[0]
    oldest_time = clock()
    expired = lake.snapshot("daily_values", keys="apple")
    clock.advance(hours=1)
    source.multiplier = 2
    previous = get(lake, cache="refresh")
    previous_pin = lake.snapshot("daily_values", keys="apple")
    clock.advance(hours=1)
    source.multiplier = 3
    get(lake, cache="refresh")
    pd.testing.assert_frame_equal(first, get(lake, snapshot_id=expired))
    pd.testing.assert_frame_equal(first, get(lake, as_of=oldest_time))
    assert len(lake.history("daily_values", keys="apple")) == 3
    lake.prune("daily_values", keys="apple")
    assert not oldest_files.intersection(files(lake))
    assert len([name for name in files(lake) if name.endswith(".parquet")]) == 2
    assert lake.storage.list_files(old_receipt["payload_folder"]) == ["receipt.json"]
    pd.testing.assert_frame_equal(previous, get(lake, snapshot_id=previous_pin))
    with pytest.raises(HistoryUnavailableError, match="expired"):
        get(lake, snapshot_id=expired)
    with pytest.raises(HistoryUnavailableError):
        get(lake, as_of=oldest_time)
    assert len(lake.history("daily_values", keys="apple")) == 2
    assert len(source.calls) == 3


def test_history_before_first_ingestion_never_falls_back_to_new_download(lake, source, clock):
    get(lake)
    with pytest.raises(HistoryUnavailableError):
        get(lake, as_of=clock() - timedelta(days=1))
    assert len(source.calls) == 1


def test_history_rejects_missing_ranges_and_incompatible_schema(lake, source, make_lake):
    get(lake)
    pin = lake.snapshot("daily_values", keys="apple")
    with pytest.raises(CacheMissError, match="Historical coverage"):
        lake.get(
            "daily_values", keys="apple", start="2024-12-01", end="2025-01-05", snapshot_id=pin
        )
    other = make_lake()
    other.add_dataset(replace(DAILY_VALUES, version=2), source)
    with pytest.raises(ValueError, match="historical schema"):
        get(other, snapshot_id=pin)
    assert len(source.calls) == 1


def test_invalid_history_selectors_and_unknown_keys(lake, clock):
    get(lake)
    pin = lake.snapshot("daily_values", keys="apple")
    with pytest.raises(ValueError, match="not both"):
        get(lake, snapshot_id=pin, as_of=clock())
    with pytest.raises(ValueError, match="timezone-aware"):
        get(lake, as_of="2025-01-10")
    with pytest.raises(ValueError, match="never refresh"):
        get(lake, snapshot_id=pin, cache="refresh")
    with pytest.raises(ValueError, match="snapshot_id"):
        get(lake, snapshot_id="../outside")
    with pytest.raises(HistoryUnavailableError):
        lake.get("daily_values", keys="pear", start="2025-01-01", end="2025-01-05", snapshot_id=pin)


def test_receipt_records_request_original_tables_hash_and_unknown_publication(lake, source):
    original_fetch = source.fetch

    def fetch(request):
        result = original_fetch(request)
        result.raw_payload = b"provider original response"
        result.raw_media_type = "application/octet-stream"
        result.source_uri = "https://user:password@example.com/data?token=secret#fragment"
        result.completeness_evidence = "provider completed request, calendar not reconciled"
        return result

    source.fetch = fetch
    get(lake)
    receipt = lake.receipts("daily_values", keys="apple")[0]
    assert receipt["request"]["key"] == {"item": "apple"}
    assert receipt["request"]["start"] == "2025-01-01"
    assert receipt["row_counts"] == {"daily_values": 5}
    assert receipt["published_at"] is None
    assert receipt["source_uri"] == "https://example.com/data"
    assert receipt["parser_version"] == "1"
    assert receipt["payload_retained"]
    for payload in receipt["payloads"]:
        raw = lake.storage.read_bytes(f"{receipt['payload_folder']}/{payload['file']}")
        assert hashlib.sha256(raw).hexdigest() == payload["sha256"]


def test_explicitly_incomplete_response_never_establishes_coverage(lake, source):
    fetch = source.fetch
    source.fetch = lambda request: FetchResult(fetch(request).tables, complete=False)
    with pytest.raises(FetchFailedError, match="incomplete"):
        get(lake)
    assert lake.summary("daily_values").empty
    assert lake.history("daily_values", keys="apple").empty
    with pytest.raises(CacheMissError):
        get(lake, cache="offline")


def test_empty_success_is_a_version_with_coverage_and_a_receipt(lake, source):
    source.only_days = set()
    assert get(lake).empty
    pin = lake.snapshot("daily_values", keys="apple")
    assert get(lake, snapshot_id=pin).empty
    assert lake.summary("daily_values").rows.tolist() == [0]
    assert lake.receipts("daily_values", keys="apple")[0]["completeness_evidence"] is None


def test_monthly_updates_reuse_untouched_partitions(lake, source):
    lake.get("daily_values", keys="apple", start="2024-11-01", end="2025-01-05")
    folder = revision_folder(DAILY_VALUES, source, {"item": "apple"})
    before = lake._cache.revisions.resolve(folder)["entries"]["daily_values"]
    get(lake, cache="refresh")
    after = lake._cache.revisions.resolve(folder)["entries"]["daily_values"]
    untouched = {name for name, period in before["file_periods"].items() if period != "2025-01"}
    assert len(untouched) == 2
    assert untouched.issubset(after["files"])
    assert set(before["files"]) != set(after["files"])


def test_delete_is_a_tombstone_without_destroying_the_previous_pin(lake, clock):
    before = get(lake)
    pin = lake.snapshot("daily_values", keys="apple")
    clock.advance(hours=1)
    deleted_at = clock()
    lake.delete("daily_values", keys="apple")
    assert lake.summary("daily_values").empty
    pd.testing.assert_frame_equal(before, get(lake, snapshot_id=pin))
    with pytest.raises(HistoryUnavailableError, match="deleted"):
        get(lake, as_of=deleted_at)
    get(lake)
    pd.testing.assert_frame_equal(before, get(lake, snapshot_id=pin))
    lake.prune("daily_values", keys="apple")
    with pytest.raises(HistoryUnavailableError):
        get(lake, snapshot_id=pin)


def test_corrupt_payload_is_detected_in_pinned_reads(lake):
    get(lake)
    pin = lake.snapshot("daily_values", keys="apple")
    file = next(name for name in files(lake) if name.endswith(".parquet"))
    lake.storage.write_bytes(f"daily_values/fake/%61%70%70%6C%65/{file}", b"corrupted")
    with pytest.raises(DataIntegrityError, match="hash mismatch"):
        get(lake, snapshot_id=pin)


def test_snapshot_dataset_obeys_same_retention(lake, source, clock):
    before = lake.get("fruit_prices")
    pin = lake.snapshot("fruit_prices")
    time = clock()
    clock.advance(hours=1)
    source.multiplier = 2
    lake.refresh("fruit_prices")
    pd.testing.assert_frame_equal(before, lake.get("fruit_prices", snapshot_id=pin))
    pd.testing.assert_frame_equal(before, lake.get("fruit_prices", as_of=time))
    clock.advance(hours=1)
    lake.refresh("fruit_prices")
    pd.testing.assert_frame_equal(before, lake.get("fruit_prices", as_of=time))
    lake.prune("fruit_prices")
    with pytest.raises(HistoryUnavailableError):
        lake.get("fruit_prices", snapshot_id=pin)


def test_multikey_snapshot_never_fetches_and_contains_partners(lake, source):
    lake.get("paired_values", keys=["apple", "pear"], start="2024-12-01", end="2024-12-05")
    pin = lake.snapshot("paired_values", keys=["pear", "apple"])
    result = lake.get(
        "paired_events",
        keys=["apple", "pear"],
        start="2024-12-01",
        end="2024-12-05",
        snapshot_id=pin,
    )
    assert len(result) == 10
    assert len(source.calls) == 2
    assert lake.snapshot_info(pin)["retention"] == "all_versions"


def test_concurrent_reads_and_refresh_keep_a_complete_group(lake, source):
    lake.get("paired_values", keys="apple", start="2024-12-01", end="2024-12-05")

    def work(index):
        return lake.get(
            "paired_values",
            keys="apple",
            start="2024-12-01",
            end="2024-12-05",
            cache="refresh" if index % 2 else "normal",
        )

    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(work, range(8)))
    assert all(len(result) == 5 for result in results)
    assert len(lake.history("paired_values", keys="apple")) == 5  # one fetch, four refreshes


def test_as_of_skip_handles_keys_without_recorded_history(lake, source, clock):
    get(lake)
    result = lake.get(
        "daily_values",
        keys=["apple", "pear"],
        start="2025-01-01",
        end="2025-01-05",
        as_of=clock(),
        on_error="skip",
    )
    assert result.item.unique().tolist() == ["apple"]
    assert len(source.calls) == 1


def test_failed_response_payloads_are_removed_but_metadata_remains(lake, source):
    fetch = source.fetch
    source.fetch = lambda request: FetchResult(fetch(request).tables, complete=False)
    with pytest.raises(FetchFailedError):
        get(lake)
    receipt = lake.receipts("daily_values", keys="apple")[0]
    assert not receipt["payload_retained"]
    assert lake.storage.list_files(receipt["payload_folder"]) == ["receipt.json"]


def test_verified_future_publication_is_not_visible_to_earlier_as_of(lake, source, clock):
    fetch = source.fetch

    def future(request):
        result = fetch(request)
        result.published_at = (clock() + timedelta(hours=1)).isoformat()
        return result

    source.fetch = future
    get(lake)
    with pytest.raises(HistoryUnavailableError):
        get(lake, as_of=clock())
    assert len(get(lake, as_of=clock() + timedelta(hours=1))) == 5


def test_cleanup_failure_does_not_rollback_a_published_revision(lake, source, clock, monkeypatch):
    get(lake)
    clock.advance(hours=1)
    get(lake, cache="refresh")
    clock.advance(hours=1)
    delete = lake.storage.delete_file

    def blocked(path):
        raise PermissionError("file in use")

    monkeypatch.setattr(lake.storage, "delete_file", blocked)
    source.multiplier = 3
    assert get(lake, cache="refresh").value.tolist() == pytest.approx(
        [day.toordinal() * 3 for day in get(lake).date.dt.date]
    )
    monkeypatch.setattr(lake.storage, "delete_file", delete)
    lake.prune("daily_values", keys="apple")
    assert len([file for file in files(lake) if file.endswith(".parquet")]) == 2


def test_schema_and_source_setting_changes_keep_old_pin_explicit(lake, source, clock):
    before = get(lake)
    pin = lake.snapshot("daily_values", keys="apple")
    clock.advance(hours=1)
    source.mode = "new_source_contract"
    source.multiplier = 2
    get(lake)
    pd.testing.assert_frame_equal(before, get(lake, snapshot_id=pin))


def test_legacy_cache_is_adopted_without_refetch_and_not_backdated(lake, source, clock):
    get(lake)
    folder = revision_folder(DAILY_VALUES, source, {"item": "apple"})
    document = lake._cache.revisions.resolve(folder)
    data = document["entries"]["daily_values"]
    data.pop("storage_folder", None)
    data.pop("file_hashes", None)
    data.pop("file_periods", None)
    lake.storage.write_json("daily_values/fake/%61%70%70%6C%65/_cache_entry.json", data)
    lake.storage.delete_file(f"{folder}/_head.json")
    assert len(get(lake)) == 5
    clock.advance(hours=1)
    pin = lake.snapshot("daily_values", keys="apple")
    assert len(get(lake, snapshot_id=pin)) == 5
    with pytest.raises(HistoryUnavailableError):
        get(lake, as_of=clock() - timedelta(minutes=30))
    assert len(source.calls) == 1
    # Nor does a backtest take the adopted data as the original download.
    from dsc_datalake.point_in_time import PointInTimeStorage

    past = PointInTimeStorage(lake.storage, clock() - timedelta(minutes=30))
    with pytest.raises(HistoryUnavailableError):
        past.read_json(f"{folder}/_head.json")


def test_missing_file_in_a_retained_pin_is_integrity_failure(lake):
    get(lake)
    pin = lake.snapshot("daily_values", keys="apple")
    file = next(name for name in files(lake) if name.endswith(".parquet"))
    lake.storage.delete_file(f"daily_values/fake/%61%70%70%6C%65/{file}")
    with pytest.raises(DataIntegrityError, match="missing a data file"):
        get(lake, snapshot_id=pin)


def test_composite_instrument_keys_keep_independent_retention(make_lake, source, clock):
    import pyarrow as pa

    from dsc_datalake import CacheMode, Dataset

    dataset = Dataset(
        name="contracts",
        columns=pa.schema(
            [
                ("venue", pa.string()),
                ("instrument_id", pa.string()),
                ("date", pa.date32()),
                ("value", pa.float64()),
            ]
        ),
        key_columns=["venue", "instrument_id"],
        unique_columns=["venue", "instrument_id", "date"],
        cache_mode=CacheMode.DATE_RANGE,
        date_column="date",
    )
    source.fetch = lambda request: FetchResult(
        {
            "contracts": pd.DataFrame(
                {
                    "venue": [request.key["venue"]],
                    "instrument_id": [request.key["instrument_id"]],
                    "date": [request.start],
                    "value": [source.multiplier],
                }
            )
        }
    )
    lake = make_lake()
    lake.add_dataset(dataset, source)

    def read(instrument, **options):
        return lake.get(
            "contracts",
            keys={"instrument_id": instrument, "venue": "NSE"},
            start="2025-01-01",
            end="2025-01-01",
            **options,
        )

    read("A")
    before_b = read("B")
    pin = lake.snapshot(
        "contracts",
        keys=[{"instrument_id": "A", "venue": "NSE"}, {"instrument_id": "B", "venue": "NSE"}],
    )
    for factor in (2, 3):
        clock.advance(hours=1)
        source.multiplier = factor
        read("A", cache="refresh")
    lake.prune("contracts", keys={"instrument_id": "A", "venue": "NSE"})
    with pytest.raises(HistoryUnavailableError):
        read("A", snapshot_id=pin)
    pd.testing.assert_frame_equal(before_b, read("B", snapshot_id=pin))


def test_a_failed_fetch_never_costs_an_older_version(lake, source, clock):
    first, first_time = get(lake), clock()
    for multiplier in (2, 3):
        clock.advance(hours=1)
        source.multiplier = multiplier
        get(lake, cache="refresh")
    fetch = source.fetch
    source.fetch = lambda request: FetchResult(fetch(request).tables, complete=False)
    with pytest.raises(FetchFailedError):
        get(lake, cache="refresh")
    pd.testing.assert_frame_equal(first, get(lake, as_of=first_time))


def test_a_lake_that_dropped_versions_before_0_5_says_so_and_keeps_the_rest(lake, source, clock):
    """Heads written before 0.5.0 name no `oldest`, and their older data is already deleted."""
    get(lake)
    lost = clock()
    clock.advance(hours=1)
    source.multiplier = 2
    second, second_time = get(lake, cache="refresh"), clock()
    clock.advance(hours=1)
    source.multiplier = 3
    get(lake, cache="refresh")
    lake.prune("daily_values", keys="apple")
    path = f"{revision_folder(DAILY_VALUES, source, {'item': 'apple'})}/_head.json"
    head = lake.storage.read_json(path)
    lake.storage.write_json(path, {k: head[k] for k in ("current", "previous")})
    clock.advance(hours=1)
    source.multiplier = 4
    get(lake, cache="refresh")
    pd.testing.assert_frame_equal(second, get(lake, as_of=second_time))
    assert len(lake.history("daily_values", keys="apple")) == 3
    with pytest.raises(HistoryUnavailableError):
        get(lake, as_of=lost)
