"""DSC-71: quants read the shared lake with a credential that can't change it.

Each test runs twice: on a local lake behind `ReadOnlyStorage`, and on Azurite with a real
read-and-list SAS token (set DSC_DATALAKE_TEST_AZURITE=1 with Azurite running; CI does).
"""

import json
from datetime import UTC, datetime, timedelta

import pandas as pd
import pytest
from corporate_action_fixtures import FakeHttp, record
from evidence_fixtures import evidence
from nse_equity_fixtures import ACME, CalendarFiles, bar, equity_lake, serve_session
from quant_readiness_fixtures import ReadOnlyStorage, signals_of
from storage_backends import account_of, azurite_connection_string, new_container

from dsc_datalake import (
    AzureSettings,
    CacheMissError,
    DataIntegrityError,
    DataLake,
    HistoryUnavailableError,
    LocalStorage,
    ReadOnlyLakeError,
)
from dsc_datalake.sources.nse_corporate_actions import ACTIONS_URL, ANNOUNCEMENTS_URL
from dsc_datalake.storage.azure_blob_storage import (
    AzureBlobStorage,
    AzurePermissionError,
    _storage_error,
)

WEEK = ["2024-07-03", "2024-07-04", "2024-07-05", "2024-07-08", "2024-07-09"]
NOT_STORED = "2024-07-10"
ADJUSTED = {"adjust": "split_adjusted", "on_unverified_coverage": "flag"}


@pytest.fixture(params=["local", "azurite"])
def storages(request, tmp_path):
    """(a storage that can write, the same storage with a read-only credential)"""
    if request.param == "local":
        backend = LocalStorage(tmp_path / "shared")
        yield backend, ReadOnlyStorage(backend)
        return
    from azure.storage.blob import ContainerSasPermissions, generate_container_sas

    connection = azurite_connection_string()
    container = new_container(connection)
    name, url, key = account_of(connection)
    sas = generate_container_sas(
        name,
        container.container_name,
        account_key=key,
        permission=ContainerSasPermissions(read=True, list=True),
        expiry=datetime.now(UTC) + timedelta(hours=1),
    )
    shared = {"container": container.container_name, "account_url": url}
    yield (
        AzureBlobStorage.from_settings(AzureSettings(**shared, account_key=key)),
        AzureBlobStorage.from_settings(AzureSettings(**shared, sas_token=sas)),
    )
    container.delete_container()


@pytest.fixture
def http():
    http = FakeHttp()
    http.payloads[f"{ACTIONS_URL}?index=equities&symbol=ACME&"] = json.dumps(
        [record("Bonus 1:1", "08-Jul-2024", isin=ACME)]
    ).encode()
    http.payloads[f"{ANNOUNCEMENTS_URL}?index=equities&symbol=ACME&"] = b"[]"
    for day in [*WEEK, NOT_STORED]:
        serve_session(http, day, [bar("ACME", 200.0 if day < "2024-07-08" else 100.0)])
    return http


@pytest.fixture
def lakes(storages, clock, http):
    """(the operations lake, a quant's lake): one shared store, filled for WEEK."""

    def build(storage):
        return equity_lake(
            lambda **options: DataLake(
                storage=storage, clock=clock, add_built_in_datasets=False, **options
            ),
            clock,
            http,
            CalendarFiles(),
            listing={"ACME": [{"series": "EQ", "isin": ACME}]},
            equity_evidence=evidence(),
        )

    writer, reader = (build(storage) for storage in storages)
    writer.get_equity_prices("ACME", WEEK[0], WEEK[-1], **ADJUSTED)
    http.calls.clear()
    return writer, reader


def contents(storage, folder="") -> dict[str, bytes]:
    """Every stored file with its bytes, apart from lock files."""
    found = {}
    for name in storage.list_files(folder):
        path = f"{folder}/{name}".lstrip("/")
        found[path] = storage.read_bytes(path)
    for name in storage.list_folders(folder):
        path = f"{folder}/{name}".lstrip("/")
        if path != "_locks":
            found |= contents(storage, path)
    return found


# ----- What a quant can do -----


@pytest.mark.parametrize("cache", ["offline", "normal"])
@pytest.mark.parametrize("options", [{}, ADJUSTED], ids=["raw", "adjusted"])
def test_stored_data_reads_the_same_as_for_operations(lakes, http, cache, options):
    writer, reader = lakes
    mine = reader.get_equity_prices("ACME", WEEK[0], WEEK[-1], cache=cache, **options)
    theirs = writer.get_equity_prices("ACME", WEEK[0], WEEK[-1], cache="offline", **options)
    assert len(mine) == 5 and not http.calls
    pd.testing.assert_frame_equal(mine, theirs)


def test_the_other_standard_queries_work(lakes):
    _, reader = lakes
    assert len(reader.get_exchange_calendar(WEEK[0], WEEK[-1], segments="CM")) == 7
    report = reader.nse_equity_coverage("ACME", WEEK[0], WEEK[-1], cache="offline")
    assert set(report.sessions["file_status"]) == {"valid", "closed"}
    ledger = reader.get_corporate_action_ledger("ACME", cache="offline")
    assert len(ledger.actions) == 1
    assert not reader.summary("nse_cm_bhavcopy").empty


HISTORICAL = {
    "snapshot": lambda writer: {
        "snapshot_id": writer.snapshot_nse_equity_prices(WEEK[0], WEEK[-1])
    },
    "adjusted snapshot": lambda writer: {
        "adjust": "split_adjusted",
        "on_unverified_coverage": "flag",
        "snapshot_id": writer.snapshot_adjusted_equity_prices(
            "ACME", WEEK[0], WEEK[-1], convention="split_adjusted"
        ),
    },
    "observed replay": lambda writer: {"known_at": "2025-01-11T00:00:00Z"},
}


@pytest.mark.parametrize("read", HISTORICAL)
def test_historical_reads_work(lakes, read):
    """Replaying saved inputs only reads, so it mustn't need a lock file."""
    writer, reader = lakes
    options = HISTORICAL[read](writer)
    assert len(reader.get_equity_prices("ACME", WEEK[0], WEEK[-1], **options)) == 5


@pytest.mark.parametrize("read", HISTORICAL)
def test_historical_reads_work_for_operations(lakes, read):
    writer, _ = lakes
    options = HISTORICAL[read](writer)
    assert len(writer.get_equity_prices("ACME", WEEK[0], WEEK[-1], **options)) == 5


def test_offline_reads_of_missing_data_say_it_is_not_stored(lakes):
    _, reader = lakes
    with pytest.raises(CacheMissError, match=NOT_STORED):
        reader.get_equity_prices("ACME", WEEK[0], NOT_STORED, cache="offline")


# ----- Clear errors -----


def test_missing_prices_give_a_clear_read_only_error(lakes):
    """The default call on data that isn't stored: say it's missing and that this is read-only."""
    _, reader = lakes
    found = signals_of(lambda: reader.get_equity_prices("ACME", WEEK[0], NOT_STORED))
    assert found.error is not None
    text = str(found.error).lower()
    assert "read-only" in text or "read only" in text, text
    assert NOT_STORED in text, text


def test_an_action_list_that_would_be_refetched_gives_a_clear_read_only_error(lakes, http, clock):
    """Adjusted prices past the last observation re-fetch the action list, then can't store it."""
    writer, reader = lakes
    clock.set_india_time(2025, 1, 14)
    serve_session(http, "2025-01-13", [bar("ACME", 100.0)])
    writer.get_equity_prices("ACME", "2025-01-13", "2025-01-13")
    found = signals_of(
        lambda: reader.get_equity_prices("ACME", "2025-01-13", "2025-01-13", **ADJUSTED)
    )
    if found.error is None:  # reading the stored list instead is fine when it says so
        assert found.mentioning("read-only"), "the stale list was used silently"
    else:
        text = str(found.error).lower()
        assert "read-only" in text or "read only" in text, text


@pytest.mark.parametrize("action", ["refresh", "delete", "prune", "snapshot"])
def test_changing_the_lake_gives_a_clear_read_only_error(lakes, action):
    _, reader = lakes
    found = signals_of(lambda: getattr(reader, action)("nse_cm_bhavcopy", WEEK[0]))
    assert found.error is not None
    text = str(found.error).lower()
    assert "read-only" in text or "read only" in text, text


# ----- What a quant can't do -----


CHANGES = {
    "fetch": lambda lake: lake.get_equity_prices("ACME", NOT_STORED, NOT_STORED),
    "refresh through a query": lambda lake: lake.get_equity_prices(
        "ACME", WEEK[0], WEEK[0], cache="refresh"
    ),
    "refresh": lambda lake: lake.refresh("nse_cm_bhavcopy", WEEK[0]),
    "delete": lambda lake: lake.delete("nse_cm_bhavcopy", WEEK[0]),
    "prune": lambda lake: lake.prune("nse_cm_bhavcopy", WEEK[0]),
    "snapshot": lambda lake: lake.snapshot_nse_equity_prices(WEEK[0], WEEK[-1]),
}


@pytest.mark.parametrize("change", CHANGES)
def test_every_change_fails_and_leaves_the_lake_as_it_was(lakes, storages, change):
    _, reader = lakes
    before = contents(storages[0])
    with pytest.raises(Exception):  # noqa: B017 - which error is asserted above
        CHANGES[change](reader)
    assert contents(storages[0]) == before
    assert len(reader.get_equity_prices("ACME", WEEK[0], WEEK[-1], cache="offline")) == 5


def test_operations_keep_write_access(lakes):
    writer, reader = lakes
    writer.get_equity_prices("ACME", NOT_STORED, NOT_STORED)
    assert len(reader.get_equity_prices("ACME", WEEK[0], NOT_STORED, cache="offline")) == 6


# ----- Historical reads without a lock, and errors that aren't about permissions -----


def test_a_version_pruned_during_a_historical_read_is_unavailable(lakes, monkeypatch):
    writer, reader = lakes
    pin = writer.snapshot("nse_cm_bhavcopy", WEEK[0])
    read = reader._cache.revisions.read

    def expire_first(dataset, entry):
        monkeypatch.setattr(reader._cache.revisions, "read", read)
        for _ in range(2):
            writer.refresh("nse_cm_bhavcopy", WEEK[0])
        writer.prune("nse_cm_bhavcopy", WEEK[0])
        return read(dataset, entry)

    monkeypatch.setattr(reader._cache.revisions, "read", expire_first)
    with pytest.raises(HistoryUnavailableError):
        reader.get("nse_cm_bhavcopy", WEEK[0], snapshot_id=pin)


def test_a_retained_version_missing_a_file_is_damage(lakes, storages):
    writer, reader = lakes
    pin = writer.snapshot("nse_cm_bhavcopy", WEEK[0])
    part = writer.snapshot_info(pin)["selection"][0]
    document = storages[0].read_json(f"{part['folder']}/{part['revision_id']}.json")
    entry = document["entries"]["nse_cm_bhavcopy"]
    storages[0].delete_file(f"{entry['storage_folder']}/{entry['files'][0]}")
    with pytest.raises(DataIntegrityError, match="missing a data file"):
        reader.get("nse_cm_bhavcopy", WEEK[0], snapshot_id=pin)


def test_the_read_only_error_names_the_dataset_and_key(lakes, http):
    _, reader = lakes
    with pytest.raises(ReadOnlyLakeError, match=f"nse_cm_bhavcopy .*{NOT_STORED}"):
        reader.get("nse_cm_bhavcopy", NOT_STORED)
    assert not http.calls, "refused before downloading"


@pytest.mark.parametrize(
    "status, code, read_only",
    [
        (403, "AuthorizationPermissionMismatch", True),
        (403, "AuthenticationFailed", False),
        (403, "AuthorizationFailure", False),
        (500, "InternalError", False),
    ],
)
def test_other_storage_errors_are_not_called_read_only(status, code, read_only):
    from azure.core.exceptions import HttpResponseError

    error = HttpResponseError(message="refused")
    error.status_code, error.error_code = status, code
    assert isinstance(_storage_error("write", error), AzurePermissionError) is read_only
