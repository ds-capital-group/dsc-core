"""DataLake: the one class you use.

    from dsc_datalake import DataLake

    lake = DataLake()
    prices = lake.get("stock_daily_prices", keys=["RELIANCE"], start="2024-01-01", end="2024-12-31")

Ask for data with `get`. If it's stored, it comes straight from storage. If it isn't, the lake
logs a cache miss, fetches only the missing part from the dataset's source, stores it and
returns it.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pandas as pd

from dsc_datalake.cache import Cache
from dsc_datalake.dataset import NAME_PATTERN, Dataset, ReadRequest
from dsc_datalake.datasets import STOCK_DAILY_PRICES
from dsc_datalake.datasets import add_built_in_datasets as add_built_ins
from dsc_datalake.datasets.security_master import (
    SECURITY_MASTER,
    SecurityIdentity,
    resolve_security,
)
from dsc_datalake.date_ranges import to_date
from dsc_datalake.settings import Settings
from dsc_datalake.sources.source import Source
from dsc_datalake.storage.local_storage import LocalStorage
from dsc_datalake.storage.storage import Storage

Keys = str | dict[str, str] | Iterable[str | dict[str, str]] | None


class DataLake:
    """Ask for data and get it from storage, fetching only what's missing."""

    def __init__(
        self,
        root: str | Path | None = None,
        *,
        settings: Settings | None = None,
        storage: Storage | None = None,
        clock: Callable[[], datetime] | None = None,
        add_built_in_datasets: bool = True,
    ):
        """
        Args:
            root: Folder to store data in. Defaults to DSC_DATALAKE_ROOT, or ~/lake-data.
            settings: Other settings. Defaults to reading DSC_DATALAKE_* environment variables.
            storage: Where to store files. Defaults to LocalStorage in `root`.
            clock: Returns the current time. Only tests need to change this.
            add_built_in_datasets: Add the Indian stock datasets that come with the lake.
        """
        settings = settings or Settings.from_environment()
        if root is not None:
            settings = replace(settings, root=Path(root).expanduser())
        self.settings = settings
        self.storage = storage or LocalStorage(
            settings.root, lock_timeout_seconds=settings.lock_timeout_seconds
        )
        self._clock = clock or _utc_now
        self._cache = Cache(self.storage, settings, self._clock)
        self._datasets: dict[str, tuple[Dataset, Source]] = {}
        if add_built_in_datasets:
            add_built_ins(self)

    def __repr__(self) -> str:
        return f"DataLake({self.storage!r})"

    # ----- Datasets -----

    def add_dataset(self, dataset: Dataset, source: Source) -> None:
        """Make a dataset available, filled by `source`."""
        if not NAME_PATTERN.match(source.name or ""):
            raise ValueError(
                f"Source name {source.name!r} must use only lowercase letters, digits and _"
            )
        if dataset.name in self._datasets:
            raise ValueError(f"A dataset called {dataset.name!r} has already been added")
        self._datasets[dataset.name] = (dataset, source)

    def list_datasets(self) -> pd.DataFrame:
        """A table of every dataset this lake knows, with its source and how it is cached."""
        rows = [
            {
                "dataset": dataset.name,
                "source": source.name,
                "cache_mode": dataset.cache_mode.value,
                "key_columns": dataset.key_columns,
                "fetched_with": dataset.fetched_with,
                "description": dataset.description,
            }
            for dataset, source in self._datasets.values()
        ]
        columns = ["dataset", "source", "cache_mode", "key_columns", "fetched_with", "description"]
        return pd.DataFrame(rows, columns=columns)

    # ----- Getting data -----

    def get(
        self,
        dataset: str,
        keys: Keys = None,
        start: str | date | None = None,
        end: str | date | None = None,
        *,
        cache: str = "normal",
        on_error: str = "raise",
        snapshot_id: str | None = None,
        as_of: str | datetime | None = None,
        **options: Any,
    ) -> pd.DataFrame:
        """Return rows of `dataset`, fetching and storing whatever isn't stored yet.

        Args:
            dataset: The dataset's name, e.g. "stock_daily_prices".
            keys: What to get, e.g. ["RELIANCE", "TCS"]. Leave out for datasets without keys.
            start, end: First and last day wanted, both included (DATE_RANGE datasets only).
            cache: "normal" uses what's stored and fetches what's missing. "refresh" always
                fetches again. "offline" never fetches and raises CacheMissError instead.
            on_error: "raise" raises FetchFailedError if any key fails. "skip" returns the
                keys that worked and logs the ones that didn't.
            snapshot_id: Pin currently retained group revisions; never fetches missing history.
            as_of: Select the retained version recorded by an aware timestamp. Mutually
                exclusive with snapshot_id. Only current and previous versions are readable.
            **options: Extra options for the dataset's after-read step, e.g. adjust="total_return".

        Returns:
            A DataFrame with the dataset's columns plus `fetched_at`, sorted by the unique columns.
            Days are pandas timestamps at midnight, without a time zone.
        """
        found, source = self._find(dataset)
        if options and found.after_read is None:
            raise TypeError(f"{found.name} doesn't take extra options: {sorted(options)}")
        group = self._group(found, source)
        made_keys = self._make_keys(found, keys)
        if snapshot_id is not None and as_of is not None:
            raise ValueError("Use snapshot_id or as_of, not both")
        if snapshot_id is not None or as_of is not None:
            if cache not in ("normal", "offline"):
                raise ValueError("Historical reads never refresh or fetch")
            frame = self._cache.historical(
                found,
                source,
                made_keys,
                start,
                end,
                snapshot_id=snapshot_id,
                as_of=as_of,
                on_error=on_error,
            )
        else:
            frame = self._cache.get(
                group, source, made_keys, start, end, cache=cache, on_error=on_error
            )
        selection = frame.attrs.pop("_dsc_selection", [])
        if found.after_read is not None:

            def read_related(name, *, keys, start, end):
                related, related_source = self._find(name)
                return self._cache.read_selection(
                    related,
                    related_source,
                    self._make_keys(related, keys),
                    start,
                    end,
                    selection,
                    on_error=on_error,
                )

            frame = found.after_read(
                frame,
                ReadRequest(lake=self, cache=cache, options=options, read_related=read_related),
            )
        frame.attrs.pop("_dsc_selection", None)
        return frame

    def get_stock_prices(
        self,
        symbols: Keys,
        start: str | date,
        end: str | date,
        *,
        adjust: str = "none",
        cache: str = "normal",
        on_error: str = "raise",
        snapshot_id: str | None = None,
        as_of: str | datetime | None = None,
    ) -> pd.DataFrame:
        """Daily prices for Indian stocks: a shortcut for `get("stock_daily_prices", ...)`.

        Args:
            symbols: e.g. ["RELIANCE", "TCS", "BSE:INFY"]. Without an exchange, NSE is used.
            start, end: First and last day wanted, both included.
            adjust: "none" gives Yahoo's prices, which already include splits and bonus issues.
                "total_return" also adjusts for dividends.
            cache, on_error: As for `get`.
        """
        return self.get(
            STOCK_DAILY_PRICES,
            keys=symbols,
            start=start,
            end=end,
            cache=cache,
            on_error=on_error,
            adjust=adjust,
            snapshot_id=snapshot_id,
            as_of=as_of,
        )

    def get_security_master(
        self,
        on: str | date | None = None,
        *,
        cache: str = "normal",
        snapshot_id: str | None = None,
        as_of: str | datetime | None = None,
    ) -> pd.DataFrame:
        """Equity identity evidence for one observation date; defaults to today in India.

        A missing historical day fails rather than substituting today's security list.
        No age refresh or daily job is used. Missing current-day evidence fetches on demand.
        """
        dataset, _ = self._find(SECURITY_MASTER)
        day = to_date(on) if on is not None else self._clock().astimezone(dataset.timezone).date()
        return self.get(
            SECURITY_MASTER, start=day, end=day, cache=cache, snapshot_id=snapshot_id, as_of=as_of
        )

    def resolve_security(
        self,
        identifier: str,
        on: str | date,
        *,
        exchange: str = "NSE",
        series: str | None = None,
        cache: str = "normal",
        snapshot_id: str | None = None,
        as_of: str | datetime | None = None,
    ) -> SecurityIdentity:
        """Resolve dated symbol/ISIN evidence, refusing missing or ambiguous identities.

        This is separate from the legacy Yahoo symbol cleaner and does not change price keys.
        Historical knowledge selection uses the same retained snapshot/as_of rules as get.
        """
        frame = self.get_security_master(on, cache=cache, snapshot_id=snapshot_id, as_of=as_of)
        return resolve_security(
            frame, identifier, on, exchange=exchange, series=series, known_at=as_of
        )

    def snapshot(self, dataset: str, keys: Keys = None) -> str:
        """Pin currently stored keys, including their fetched-together partners. Never fetches.

        Each pinned key expires when its group revision leaves the current-plus-previous window.
        """
        found, source = self._find(dataset)
        return self._cache.snapshot(
            self._group(found, source), source, self._make_keys(found, keys)
        )

    def snapshot_info(self, snapshot_id: str) -> dict:
        """Return the immutable pin metadata; data availability follows retention, not pin age."""
        return self._cache.snapshot_info(snapshot_id)

    def history(self, dataset: str, keys: Keys = None) -> pd.DataFrame:
        """List the current and previous committed revision for each key."""
        found, source = self._find(dataset)
        return self._cache.history(found, source, self._make_keys(found, keys))

    def receipts(self, dataset: str, keys: Keys = None) -> list[dict]:
        """List response receipts, including whether original payloads are still retained."""
        found, source = self._find(dataset)
        return self._cache.receipts(found, source, self._make_keys(found, keys))

    def prune(self, dataset: str, keys: Keys = None) -> None:
        """Retry cleanup: keep only current and previous data/payloads. Pins do not extend retention."""
        found, source = self._find(dataset)
        self._cache.prune(found, source, self._make_keys(found, keys))

    def refresh(self, dataset: str, keys: Keys = None) -> None:
        """Fetch everything stored for `keys` again, ignoring what's stored."""
        found, source = self._find(dataset)
        self._cache.refresh(self._group(found, source), source, self._make_keys(found, keys))

    def delete(self, dataset: str, keys: Keys = None) -> None:
        """Remove what's stored for `keys`.

        Datasets fetched together are deleted together, e.g. deleting a stock's prices also
        deletes its corporate actions.
        """
        found, source = self._find(dataset)
        self._cache.delete(self._group(found, source), source, self._make_keys(found, keys))

    def summary(self, dataset: str) -> pd.DataFrame:
        """A table with one row per stored key: which days are stored, how many rows, and when."""
        found, source = self._find(dataset)
        return self._cache.summary(found, source)

    # ----- Helpers -----

    def _find(self, name: str) -> tuple[Dataset, Source]:
        try:
            return self._datasets[name]
        except KeyError:
            known = ", ".join(sorted(self._datasets)) or "none"
            raise KeyError(f"No dataset called {name!r}. Known datasets: {known}") from None

    def _group(self, dataset: Dataset, source: Source) -> list[Dataset]:
        """The dataset, followed by the datasets that are fetched together with it."""
        group = [dataset]
        for name in dataset.fetched_with:
            partner, partner_source = self._find(name)
            if partner_source is not source:
                raise ValueError(
                    f"{dataset.name} and {name} are fetched together, so they must use the same source"
                )
            if (
                partner.key_columns != dataset.key_columns
                or partner.keep_one_continuous_range != dataset.keep_one_continuous_range
            ):
                raise ValueError(
                    f"{dataset.name} and {name} are fetched together, so they need the same "
                    "key_columns and keep_one_continuous_range"
                )
            if set([partner.name, *partner.fetched_with]) != set(
                [dataset.name, *dataset.fetched_with]
            ):
                raise ValueError("Fetched-together datasets must declare the same complete group")
            if partner.cache_mode != dataset.cache_mode:
                raise ValueError("Fetched-together datasets must use the same cache mode")
            group.append(partner)
        return group

    @staticmethod
    def _make_keys(dataset: Dataset, keys: Keys) -> list[dict[str, str]]:
        """Turn the keys the user passed into standard keys, without duplicates."""
        if not dataset.key_columns:
            if keys not in (None, [], ()):
                raise ValueError(f"{dataset.name} is stored as a single item and doesn't take keys")
            return [{}]
        if keys is None:
            raise ValueError(f"{dataset.name} needs keys ({', '.join(dataset.key_columns)})")
        if isinstance(keys, str | dict):
            keys = [keys]
        made: list[dict[str, str]] = []
        for value in keys:
            key = dataset.make_key(value)
            if key not in made:
                made.append(key)
        if not made:
            raise ValueError(f"{dataset.name} needs at least one key")
        return made


def to_wide(
    frame: pd.DataFrame, column: str, *, key_column: str = "symbol", date_column: str = "date"
) -> pd.DataFrame:
    """One row per day and one column per key, e.g. closing prices with one column per stock."""
    return frame.pivot(index=date_column, columns=key_column, values=column).sort_index()


def _utc_now() -> datetime:
    return datetime.now(UTC)
