"""Historical index membership: who was in an index on a day, as known at a moment.

`historical_universe` is append-only. One row is one membership interval `[effective_from,
effective_to)` as one notice stated it; a null `effective_to` means no end was announced. Ending a
membership appends the same interval again with `effective_to` set and its own `announced_at` and
`available_at`, so the older row still says what was known before. A wrong start date is withdrawn
the same way, with `effective_to` equal to `effective_from`, next to the right one. The first
verified list of an index has `reason="baseline"`, and nothing can be said about any earlier date.

There is no verified source of this history yet (DSC-29), so the dataset is not built into the
lake: callers supply `events`. Never fill it from today's constituents.
"""

from __future__ import annotations

from datetime import date, datetime

import pandas as pd
import pyarrow as pa

from dsc_datalake.checks import Problem
from dsc_datalake.dataset import CacheMode, Dataset
from dsc_datalake.date_ranges import to_date
from dsc_datalake.temporal import SourceAvailabilityUnknownError, to_utc

HISTORICAL_UNIVERSE = "historical_universe"
BASELINE = "baseline"
INTERVAL = ["index_id", "instrument_id", "effective_from"]
VERSION = [*INTERVAL, "available_at"]
"""What makes a row unique: one interval, as published at one moment."""


def _latest(events: pd.DataFrame) -> pd.DataFrame:
    """The newest published version of each interval."""
    return events.sort_values("available_at", kind="stable").drop_duplicates(INTERVAL, keep="last")


def check_membership(frame: pd.DataFrame) -> list[Problem]:
    """Refuse incomplete rows, reversed intervals and one stock twice in one index at once."""
    if frame.empty:
        return []
    problems = []
    incomplete = frame[[*VERSION, "reason"]].isna().any(axis=1)
    if incomplete.any():
        problems.append(Problem("incomplete index membership rows", True, frame[incomplete]))
    reversed_ = frame["effective_to"] < frame["effective_from"]
    if reversed_.any():
        problems.append(Problem("index membership ends before it starts", True, frame[reversed_]))
    rows = _latest(frame).sort_values(INTERVAL)
    rows = rows[rows["effective_to"].isna() | (rows["effective_to"] > rows["effective_from"])]
    previous_end = rows.groupby(["index_id", "instrument_id"])["effective_to"].shift()
    repeated = rows.duplicated(["index_id", "instrument_id"])
    overlaps = repeated & (previous_end.isna() | (rows["effective_from"] < previous_end))
    if overlaps.any():
        problems.append(Problem("overlapping index memberships", True, rows[overlaps]))
    return problems


historical_universe = Dataset(
    name=HISTORICAL_UNIVERSE,
    description="Dated index membership intervals with announcement and publication times.",
    columns=pa.schema(
        [
            ("index_id", pa.string()),
            ("instrument_id", pa.string()),
            ("effective_from", pa.date32()),
            ("effective_to", pa.date32()),
            ("announced_at", pa.timestamp("us", tz="UTC")),
            ("available_at", pa.timestamp("us", tz="UTC")),
            ("reason", pa.string()),
        ]
    ),
    key_columns=["index_id"],
    unique_columns=VERSION,
    cache_mode=CacheMode.SNAPSHOT,
    checks=[check_membership],
)


def members(
    events: pd.DataFrame,
    index_id: str,
    on: str | date,
    *,
    known_at: str | datetime | None = None,
) -> pd.DataFrame:
    """The members of `index_id` on `on`, one row each, with the interval that puts them there.

    `known_at` uses only notices public by then, so a later notice never changes an earlier view.
    An index without a baseline, one whose baseline wasn't public yet, or a date before the
    baseline raises LookupError. The rows can't show how far the history was reviewed: a date
    after the last reviewed notice returns the last known members.
    """
    day = pd.Timestamp(to_date(on))
    rows = events[events["index_id"] == index_id]
    if known_at is not None:
        if rows["available_at"].isna().any():
            raise SourceAvailabilityUnknownError(
                f"{index_id} has membership notices without a publication time, so known_at "
                "can't place them"
            )
        rows = rows[rows["available_at"] <= to_utc(known_at)]
    current = _latest(rows)
    withdrawn = current.loc[current["effective_to"] == current["effective_from"], INTERVAL]
    baseline = rows[rows["reason"] == BASELINE].merge(
        withdrawn.drop_duplicates(), on=INTERVAL, how="left", indicator=True
    )
    baseline = baseline[baseline["_merge"] == "left_only"]
    seen = f" known at {known_at}" if known_at is not None else ""
    if baseline.empty:
        raise LookupError(f"No verified membership baseline for {index_id}{seen}")
    first = baseline["effective_from"].min()
    if day < pd.Timestamp(first):
        raise LookupError(
            f"{index_id} membership is verified from {pd.Timestamp(first).date()}{seen}; "
            f"{day.date()} is earlier and today's members are never used instead"
        )
    problems = check_membership(rows)
    if rows.duplicated(VERSION).any():
        problems.append(Problem("two versions published at once", True, rows))
    if problems:
        raise ValueError(f"{index_id}: " + "; ".join(p.message for p in problems))
    start, end = pd.to_datetime(current["effective_from"]), pd.to_datetime(current["effective_to"])
    found = current[(start <= day) & (end.isna() | (end > day))]
    return found.sort_values("instrument_id", ignore_index=True)
