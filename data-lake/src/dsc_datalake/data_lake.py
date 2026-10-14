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
        self._cache = Cache(self.storage, settings, clock or _utc_now)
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
            **options: Extra options for the dataset's after-read step, e.g. adjust="total_return".

        Returns:
            A DataFrame with the dataset's columns plus `fetched_at`, sorted by the unique columns.
            Days are pandas timestamps at midnight, without a time zone.
        """
        found, source = self._find(dataset)
        if options and found.after_read is None:
            raise TypeError(f"{found.name} doesn't take extra options: {sorted(options)}")
        group = self._group(found, source)
        frame = self._cache.get(
            group, source, self._make_keys(found, keys), start, end, cache=cache, on_error=on_error
        )
        if found.after_read is not None:
            frame = found.after_read(frame, ReadRequest(lake=self, cache=cache, options=options))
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
        )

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
