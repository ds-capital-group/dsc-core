"""Backups and moves between providers: `mirror_storage` and `verify_lake`."""

import pandas as pd
import pytest
from fake_source import ALL_TEST_DATASETS, FakeSource
from storage_backends import azure_storage, azurite_connection_string, new_container

from dsc_datalake import DataLake, LocalStorage, mirror_storage, verify_lake


@pytest.fixture
def source(tmp_path):
    return LocalStorage(tmp_path / "lake")


@pytest.fixture(params=["local", "azure"])
def target(request, tmp_path):
    if request.param == "local":
        yield LocalStorage(tmp_path / "backup")
        return
    connection_string = azurite_connection_string()
    container = new_container(connection_string)
    yield azure_storage(connection_string, container.container_name)
    container.delete_container()


def lake_on(storage, clock, fetcher=None):
    lake = DataLake(storage=storage, clock=clock, add_built_in_datasets=False)
    for dataset in ALL_TEST_DATASETS:
        lake.add_dataset(dataset, fetcher or FakeSource())
    return lake


def apples(lake, **options):
    return lake.get("daily_values", keys="apple", start="2025-01-01", end="2025-01-05", **options)


def data_file(storage):
    return next(p for p in storage.walk_files() if p.endswith(".parquet") and "receipts" not in p)


def test_a_mirror_reads_like_the_lake_and_a_rerun_copies_nothing(source, target, clock):
    expected = apples(lake_on(source, clock))
    first = mirror_storage(source, target)
    assert first.copied > 0 and first.unchanged == 0
    pd.testing.assert_frame_equal(apples(lake_on(target, clock), cache="offline"), expected)
    assert verify_lake(target).ok
    again = mirror_storage(source, target)
    assert (again.copied, again.unchanged) == (0, first.copied)


def test_a_rerun_brings_new_versions_and_never_deletes(source, target, clock):
    fetcher = FakeSource()
    lake = lake_on(source, clock, fetcher)
    apples(lake)
    mirror_storage(source, target)
    before = set(target.walk_files())
    for multiplier in (2, 3):
        fetcher.multiplier = multiplier
        clock.advance(hours=1)
        newest = apples(lake, cache="refresh")
    lake.prune("daily_values", keys="apple")
    mirror_storage(source, target)
    assert before <= set(target.walk_files())
    assert not before <= set(source.walk_files())  # the lake itself pruned the oldest version
    pd.testing.assert_frame_equal(apples(lake_on(target, clock), cache="offline"), newest)
    found = verify_lake(target, against=source)
    # The backup still reaches the version the lake pruned, so reads of that time still work.
    assert found.ok and found.versions == 3 and verify_lake(source).versions == 2


def test_a_copy_cut_short_doesnt_pass_against_the_lake(source, target, clock):
    lake = lake_on(source, clock)
    apples(lake)
    lake.get("daily_values", keys="banana", start="2025-01-01", end="2025-01-05")
    mirror_storage(source, target)
    assert verify_lake(target, against=source).ok
    heads = sorted(p for p in target.walk_files() if p.endswith("_head.json"))
    assert len(heads) >= 2
    target.delete_file(heads[-1])
    assert verify_lake(target).ok  # consistent on its own
    assert not verify_lake(target, against=source).ok


def test_an_interrupted_mirror_never_shows_a_half_copied_version(source, target, clock):
    apples(lake_on(source, clock))
    read = source.read_bytes
    broken = data_file(source)

    def failing(path):
        if path == broken:
            raise OSError("connection lost")
        return read(path)

    source.read_bytes = failing
    with pytest.raises(OSError, match="connection lost"):
        mirror_storage(source, target, workers=1)
    assert not [p for p in target.walk_files() if p.endswith("_head.json")]
    source.read_bytes = read
    mirror_storage(source, target)
    assert verify_lake(target).ok


def test_a_version_committed_during_the_listing_asks_for_a_rerun(source, target, clock):
    fetcher = FakeSource()
    lake = lake_on(source, clock, fetcher)
    apples(lake)
    walk = source.walk_files

    def walk_then_commit(folder=""):
        found = list(walk(folder))
        fetcher.multiplier = 2
        clock.advance(hours=1)
        apples(lake, cache="refresh")
        return iter(found)

    source.walk_files = walk_then_commit
    with pytest.raises(RuntimeError, match="run the mirror again"):
        mirror_storage(source, target)
    assert not [p for p in target.walk_files() if p.endswith("_head.json")]


def test_verification_finds_damage_missing_files_and_missing_versions(source, clock):
    lake = lake_on(source, clock)
    apples(lake)
    whole = verify_lake(source)
    assert whole.ok and whole.files > 0 and whole.bytes > 0 and whole.unhashed == 0
    path = data_file(source)
    good = source.read_bytes(path)
    source.write_bytes(path, good[:-1] + b"x")
    assert verify_lake(source).problems == [f"{path}: content doesn't match its recorded hash"]
    source.delete_file(path)
    assert verify_lake(source).problems == [f"{path}: can't be read (FileNotFoundError)"]
    source.write_bytes(path, good)
    head = next(p for p in source.walk_files() if p.endswith("_head.json"))
    manifest = f"{head.rsplit('/', 1)[0]}/{source.read_json(head)['current']}.json"
    source.delete_file(manifest)
    assert f"{manifest}: committed version is missing" in verify_lake(source).problems


def test_damage_to_an_old_version_is_found(source, clock):
    fetcher = FakeSource()
    lake = lake_on(source, clock, fetcher)
    apples(lake)
    oldest = data_file(source)
    for multiplier in (2, 3, 4):
        fetcher.multiplier = multiplier
        clock.advance(hours=1)
        apples(lake, cache="refresh")
    assert verify_lake(source).versions == 4
    source.write_bytes(oldest, b"damaged")
    assert verify_lake(source).problems == [f"{oldest}: content doesn't match its recorded hash"]


def test_an_empty_lake_is_not_reported_as_verified(source):
    assert not verify_lake(source).ok


def test_a_kept_production_run_is_verified_too(source, clock):
    lake = lake_on(source, clock)
    apples(lake)
    head = next(p for p in source.walk_files("_revisions") if p.endswith("_head.json"))
    lake._cache.revisions.archive(head.rsplit("/", 1)[0], source.read_json(head)["current"])
    kept = next(p for p in source.walk_files("_run_inputs") if p.endswith(".parquet"))
    assert verify_lake(source).ok
    source.write_bytes(kept, b"damaged")
    assert verify_lake(source).problems == [f"{kept}: content doesn't match its recorded hash"]


def test_restricted_kalshi_files_stay_where_they_are(source, target, clock):
    apples(lake_on(source, clock))
    source.write_json("_restricted_kalshi/item/_key.json", {"key": 1})
    assert mirror_storage(source, target).restricted == 1
    assert not list(target.walk_files("_restricted_kalshi"))
