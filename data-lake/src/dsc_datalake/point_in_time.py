"""`DataLake.at(moment)`: the lake as it stood at one moment, for backtests without lookahead.

Two rules, each enforced in one place:

1. **Versions** (`PointInTimeStorage`). Every item is read at the newest version this lake had
   stored by the moment. A correction stored on 20-Nov is invisible on 10-Nov.
2. **Publication** (`PointInTimeLake`). Rows that weren't public by the moment are left out.

Most history was downloaded long after the fact, so on most past moments the lake had stored
nothing. The *oldest* version is then used: whatever later corrections this lake saw are still
hidden, but a correction made before that first download can't be seen or undone. The column
`point_in_time_basis` says which case each row is:

- `observed`: the lake had stored this version by the moment. Nothing is assumed.
- `first_download`: the oldest version, stored later; it is assumed to equal the original.

When an even older version existed and was deleted (lakes before 0.5.0 kept two), the original
is known to be lost and the read raises. The calendar is the exception: each of its rows says
when its evidence was published, and later evidence is hidden by that. Datasets without a
publication rule aren't offered.
"""

from __future__ import annotations

from collections.abc import Iterable
from contextlib import AbstractContextManager
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pandas as pd
import pyarrow as pa

from dsc_datalake.cache_entry import ENTRY_FILE_NAME
from dsc_datalake.datasets.exchange_calendar import EXCHANGE_CALENDAR
from dsc_datalake.date_ranges import to_date
from dsc_datalake.revisions import (
    HistoryUnavailableError,
    RevisionStore,
    revision_folder,
    timestamp,
)
from dsc_datalake.storage.storage import Storage
from dsc_datalake.temporal import INDIA, known_by, to_utc

if TYPE_CHECKING:
    from dsc_datalake.data_lake import DataLake

HEAD = "/_head.json"
OBSERVED = "observed"
FIRST_DOWNLOAD = "first_download"


class NotPointInTimeError(AttributeError):
    """This read has no rule that proves what was public at a past moment."""


class PointInTimeStorage(Storage):
    """A read-only view whose version pointers lead to the version of `moment`.

    Everything above the storage reads through these pointers, so no caller can reach a later
    version by accident.
    """

    def __init__(self, backend: Storage, moment: datetime, *, self_dated: Iterable[str] = ()):
        """`self_dated` names folders whose rows each carry their own publication time, which the
        caller filters by. Only there may a later version stand in for a deleted original."""
        self._backend = backend
        self._self_dated = frozenset(self_dated)
        self._moment = moment
        self._versions = RevisionStore(backend, lambda: moment)
        self._chosen: dict[str, dict | None] = {}

    def __repr__(self) -> str:
        return f"PointInTimeStorage({self._backend!r}, {self._moment.isoformat()})"

    def basis(self, folder: str) -> str | None:
        """How the version chosen for `folder` relates to the moment; None if nothing is stored."""
        document = self._choose(folder)
        if document is None:
            return None
        return OBSERVED if timestamp(document["published_at"]) <= self._moment else FIRST_DOWNLOAD

    def _choose(self, folder: str) -> dict | None:
        if folder not in self._chosen:
            versions = self._versions.retained(folder)
            past = [v for v in versions if timestamp(v["published_at"]) <= self._moment]
            chosen = past[0] if past else (versions[-1] if versions else None)
            # A version adopted from storage older than versions may carry overwritten data.
            lost = (
                chosen is not None
                and not past
                and (chosen["parent"] is not None or chosen.get("reason") == "legacy_adoption")
            )
            if lost and folder not in self._self_dated:
                raise HistoryUnavailableError(
                    f"{folder}: the version of {self._moment.isoformat()} was deleted; the oldest "
                    f"one kept is a later correction, stored {chosen['published_at']}"
                )
            self._chosen[folder] = chosen
        return self._chosen[folder]

    def read_json(self, path: str) -> dict[str, Any] | None:
        if path.endswith(HEAD):
            document = self._choose(path.removesuffix(HEAD))
            if document is None:
                return None
            current = document["revision_id"]
            return {"current": current, "previous": None, "oldest": current}
        if path.rsplit("/", 1)[-1] == ENTRY_FILE_NAME:
            return None  # stored before versions existed, so its history is unknown
        return self._backend.read_json(path)

    def read_bytes(self, path: str) -> bytes:
        return self._backend.read_bytes(path)

    def read_table(self, path: str) -> pa.Table:
        return self._backend.read_table(path)

    def list_files(self, folder: str) -> list[str]:
        return self._backend.list_files(folder)

    def list_folders(self, folder: str) -> list[str]:
        return self._backend.list_folders(folder)

    def _refuse(self, path: str):
        raise PermissionError(f"The lake of a past moment can't be changed: {path}")

    def write_bytes(self, path: str, data: bytes) -> None:
        self._refuse(path)

    def write_table(self, path: str, table: pa.Table) -> None:
        self._refuse(path)

    def write_json(self, path: str, data: dict[str, Any]) -> None:
        self._refuse(path)

    def delete_file(self, path: str) -> None:
        self._refuse(path)

    def delete_folder(self, folder: str) -> None:
        self._refuse(folder)

    def lock(self, name: str) -> AbstractContextManager[Any]:
        self._refuse(name)


class PointInTimeLake:
    """What was known at `moment`. Make one with `DataLake.at(moment)`.

    Only reads that can be proved free of later information are here; anything else raises
    NotPointInTimeError. Nothing is ever downloaded.
    """

    def __init__(self, lake: DataLake, moment: str | datetime):
        self.moment = to_utc(moment)
        if self.moment > to_utc(lake._clock()):
            raise ValueError(f"{self.moment.isoformat()} is in the future")
        self._storage = PointInTimeStorage(
            lake.storage,
            self.moment.to_pydatetime(),
            self_dated=[revision_folder(*lake._find(EXCHANGE_CALENDAR), {})],
        )
        self._lake = lake._with_storage(
            self._storage, lambda: self.moment.to_pydatetime(), horizon=self.moment
        )

    def __repr__(self) -> str:
        return f"PointInTimeLake({self.moment.tz_convert(INDIA).isoformat()})"

    def __getattr__(self, name: str):
        if name.startswith("_"):
            raise AttributeError(name)
        raise NotPointInTimeError(
            f"{name} isn't available for a past moment: nothing proves what it showed then. "
            "Available: get_equity_prices, get_fo_prices, get_corporate_actions, "
            "get_exchange_calendar"
        )

    def get_equity_prices(
        self,
        identifiers: str | Iterable[str],
        start: str | date,
        end: str | date | None = None,
        *,
        adjust: str = "none",
        by: str = "symbol",
        on_unresolved: str = "raise",
        on_unverified_coverage: str = "warn",
    ) -> pd.DataFrame:
        """Daily bars public by the moment, adjusted only for events that had taken effect.

        As `DataLake.get_equity_prices`, with `end` at most the latest public session. Adjusted
        prices are anchored at each stock's last bar here, so a split that came later leaves no
        trace, in the returns or in the price level. Use `point_in_time_basis` to see which rows
        rest on the assumption that the first download was the original.
        """
        dataset, source = self._lake._find("nse_cm_bhavcopy")
        first, last = to_date(start), self._last_day(end, dataset, source)
        if first > last:
            raise ValueError(f"Nothing from {first} was public at {self.moment.isoformat()}")
        bars = self._lake.get_equity_prices(
            identifiers,
            first,
            last,
            adjust=adjust,
            by=by,
            on_unresolved=on_unresolved,
            on_unverified_coverage=on_unverified_coverage,
            cache="offline",
        )
        bars = self._label(bars, "date", dataset, source)
        late = bars["point_in_time_basis"].eq(FIRST_DOWNLOAD) & ~(
            bars["source_available_at"] <= self.moment
        )
        if late.any():
            # Checked rather than dropped: the anchor of adjusted prices depends on the last bar.
            days = sorted(set(bars.loc[late, "date"].dt.date))
            raise HistoryUnavailableError(
                f"{len(days)} session(s) from {days[0]} have no proof that they were public by "
                f"{self.moment.isoformat()}; end the range earlier"
            )
        return bars

    def get_fo_prices(
        self,
        underlying: str | Iterable[str] | None,
        start: str | date,
        end: str | date | None = None,
        **filters,
    ) -> pd.DataFrame:
        """Futures and options bars public by the moment; as `DataLake.get_fo_prices`.

        `filters` are `contracts`, `instrument`, `expiry`, `option_type` and `strike`.
        """
        unknown = set(filters) - {"contracts", "instrument", "expiry", "option_type", "strike"}
        if unknown:
            raise NotPointInTimeError(f"get_fo_prices can't take {sorted(unknown)} here")
        dataset, source = self._lake._find("nse_fo_session_contracts")
        first, last = to_date(start), self._last_day(end, dataset, source)
        if first > last:
            raise ValueError(f"Nothing from {first} was public at {self.moment.isoformat()}")
        bars = self._lake.get_fo_prices(underlying, first, last, cache="offline", **filters)
        return self._label(bars, "session_date", dataset, source)

    def get_corporate_actions(
        self, symbols: str | Iterable[str], start: str | date | None = None, end=None
    ) -> pd.DataFrame:
        """Entitlements (dividends, splits, bonuses and so on) whose terms were public.

        An event counts from the start of its ex-date, when the exchange itself applied it, or
        earlier when this lake or a reviewed document shows its terms earlier. An announcement
        time alone doesn't count, because it doesn't prove the terms.
        """
        ledger = self._lake.get_corporate_action_ledger(symbols, start, end, cache="offline")
        rows = ledger.entitlements
        seen = ledger.actions.drop_duplicates("action_id", keep="last")
        seen = seen.set_index("action_id")["first_seen_at"]
        today = self.moment.tz_convert(INDIA).date()
        states = []
        for row in rows.itertuples():
            effective = pd.notna(row.ex_date) and pd.Timestamp(row.ex_date).date() <= today
            first_seen = seen.get(row.action_id)
            if known_by(row.source_available_at, self.moment, first_seen) == "known":
                states.append(OBSERVED)
            else:
                states.append(FIRST_DOWNLOAD if effective else None)
        rows = rows.assign(point_in_time_basis=states)
        return rows[rows["point_in_time_basis"].notna()].reset_index(drop=True)

    def get_exchange_calendar(
        self, start: str | date, end: str | date, *, segments: Iterable[str] = ("CM", "FO")
    ) -> pd.DataFrame:
        """The calendar from the holiday lists and circulars published by the moment. Days whose
        status wasn't known yet are `unknown`, never filled in from later knowledge. Days after
        the moment aren't returned."""
        return self._lake.get_exchange_calendar(
            start, end, segments=segments, known_at=self.moment, cache="offline"
        )

    def _last_day(self, end, dataset, source) -> date:
        """The latest day to ask for. Today counts only if its file was already stored, because
        otherwise nothing shows that it was out."""
        today = self.moment.tz_convert(INDIA).date()
        key = self._lake._make_keys(dataset, today.isoformat())[0]
        stored = self._storage.basis(revision_folder(dataset, source, key)) == OBSERVED
        last = today if stored else today - timedelta(days=1)
        return last if end is None else min(last, to_date(end))

    def _label(self, bars: pd.DataFrame, column: str, dataset, source) -> pd.DataFrame:
        bases = {}
        for day in bars[column].dt.date.unique():
            key = self._lake._make_keys(dataset, day.isoformat())[0]
            bases[day] = self._storage.basis(revision_folder(dataset, source, key))
        labelled = bars.assign(point_in_time_basis=bars[column].dt.date.map(bases))
        labelled.attrs = {**bars.attrs, "point_in_time": self.moment.isoformat()}
        return labelled
