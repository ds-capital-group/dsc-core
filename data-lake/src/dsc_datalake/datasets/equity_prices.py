"""The canonical NSE equity price contract behind `DataLake.get_equity_prices`.

Pure helpers: identifier checks, one row per (query, date) by series priority, identity and
lineage columns, source availability from the reviewed publication rule, and `known_at`.
The lake method wires them to the session files, the ledger and the factor layer.
"""

from __future__ import annotations

import dataclasses
import hashlib
from collections.abc import Iterable, Mapping
from datetime import date

import pandas as pd

from dsc_datalake.datasets.equity_identity import lineage_of
from dsc_datalake.datasets.nse_bhavcopy import NSE_CM_BHAVCOPY
from dsc_datalake.datasets.security_master import AmbiguousIdentityError
from dsc_datalake.temporal import SourceAvailabilityUnknownError, known_by

EQUITY_PRICES = "equity_prices"
"""Marker in `frame.attrs["dsc_frame"]` for `get_equity_prices` results."""
ADJUSTED_EQUITY_PRICES = "adjusted_equity_prices"
"""Pin kind written by `snapshot_adjusted_equity_prices`."""
ADJUSTMENTS = ("none", "split_adjusted", "special_dividend_adjusted", "total_return")
SERIES_PRIORITY = ("EQ", "BE", "BZ")
ADJUSTED_COLUMNS = [
    "adj_open",
    "adj_high",
    "adj_low",
    "adj_close",
    "adj_volume",
    "price_factor",
    "volume_factor",
    "continuity_break",
    "action_coverage",
    "coverage_reason",
    "coverage_fact_ids",
    "factor_available_at",
    "anchor_date",
    "convention",
]


class MigrationError(ValueError):
    """A request the canonical NSE API doesn't serve, with what to use instead."""


def check_identifiers(identifiers: str | Iterable[str], by: str) -> None:
    """NSE only: `BSE:` symbols or a mix of exchanges raise MigrationError."""
    if by != "symbol":
        return
    names = [identifiers] if isinstance(identifiers, str) else list(identifiers or [])
    venues = {str(n).split(":", 1)[0].strip().upper() for n in names if ":" in str(n)}
    if venues - {"NSE"}:
        raise MigrationError(
            f"get_equity_prices serves NSE listings only, not {sorted(venues - {'NSE'})}; "
            "use get_yahoo_prices for BSE symbols, in a separate call"
        )


def select_series(bars: pd.DataFrame, priority: tuple[str, ...]) -> pd.DataFrame:
    """Exactly one row per (query, date): the highest-priority series that day.

    `series_selected_by` is `approved_alias` when an approved alias named the row's series,
    `only_series` when there was one candidate, else `series_priority`. Two candidates of the
    same priority on one date (e.g. two symbols for one ISIN) raise AmbiguousIdentityError.
    """
    if bars.empty:
        return bars.assign(series_selected_by=pd.Series(dtype=object))
    rank = {s: i for i, s in enumerate(priority)}
    frame = bars.assign(_rank=bars["series"].map(rank))
    best = frame.groupby(["query", "date"])["_rank"].transform("min")
    candidates = frame.groupby(["query", "date"])["_rank"].transform("size")
    chosen = frame[frame["_rank"] == best]
    clash = chosen.duplicated(["query", "date"], keep=False)
    if clash.any():
        first = chosen[clash].iloc[0]
        raise AmbiguousIdentityError(
            f"{first['query']} has several rows of series {first['series']} on "
            f"{pd.Timestamp(first['date']).date()} ({sorted(set(chosen[clash]['symbol']))}); "
            "one row per date can't be chosen"
        )
    chosen = chosen.assign(
        series_selected_by=[
            "approved_alias"
            if basis == "approved_alias"
            else "only_series"
            if count == 1
            else "series_priority"
            for basis, count in zip(chosen["identity_basis"], candidates[chosen.index], strict=True)
        ]
    )
    return chosen.drop(columns="_rank").reset_index(drop=True)


def flag_after_skipped(bars: pd.DataFrame, skipped: Iterable[pd.Timestamp]) -> pd.DataFrame:
    """Add `after_unverified_session` to each query's first bar after a skipped session."""
    days = sorted(pd.Timestamp(d) for d in skipped)
    if not days or bars.empty:
        return bars
    frame = bars.copy()
    for _, group in frame.groupby("query"):
        dates = group["date"]
        for day in days:
            later = dates[dates > day]
            if later.empty:
                continue
            index = later.idxmin()
            flags = [f for f in str(frame.at[index, "quality_flags"] or "").split(";") if f]
            if "after_unverified_session" not in flags:
                frame.at[index, "quality_flags"] = ";".join([*flags, "after_unverified_session"])
    return frame


def add_identity_columns(bars: pd.DataFrame, lineage_table: Mapping[str, str]) -> pd.DataFrame:
    """`lineage_id`, and pre/post-event instrument IDs (the bar's own on a bar)."""
    return bars.assign(
        lineage_id=[lineage_of(i, lineage_table) for i in bars["isin"]],
        pre_event_instrument_id=bars["instrument_id"],
        post_event_instrument_id=bars["instrument_id"],
    )


def bridge_lineages(bars: pd.DataFrame, lineage_table: Mapping[str, str]) -> pd.DataFrame:
    """Symbol rows over several ISINs of one approved lineage are one security: resolved."""
    several = bars["identity_status"] == "multiple_isins_for_symbol"
    if not several.any():
        return bars
    frame = bars.copy()
    for _, group in frame[several].groupby("query"):
        if group["lineage_id"].nunique() == 1:
            frame.loc[group.index, "identity_status"] = "resolved"
    return frame


def add_source_times(bars: pd.DataFrame, evidence) -> tuple[pd.DataFrame, set[str]]:
    """When each session file was public (approved publication rule), and the lake time."""
    times, bases, used = {}, {}, set()
    for day in pd.to_datetime(bars["date"]).dt.date.unique():
        when, basis, fact_id = evidence.publication_time(NSE_CM_BHAVCOPY, day)
        times[day], bases[day] = when, basis
        if fact_id:
            used.add(fact_id)
    days = pd.to_datetime(bars["date"]).dt.date
    frame = bars.assign(
        source_available_at=pd.to_datetime(days.map(times), utc=True),
        source_availability_basis=days.map(bases),
        lake_committed_at=bars["available_at"],
    )
    return frame, used


def apply_known_at(
    bars: pd.DataFrame, moment: pd.Timestamp | None, on_unresolved: str
) -> pd.DataFrame:
    """Drop bars not yet public at `moment`; raise or label those whose time is unknown."""
    if moment is None:
        return bars.assign(known_at_status=None)
    states = [known_by(t, moment) for t in bars["source_available_at"]]
    frame = bars.assign(known_at_status=states)
    frame = frame[frame["known_at_status"] != "not_known_at"]
    unknown = frame[frame["known_at_status"] == "source_availability_unknown"]
    if not unknown.empty and on_unresolved == "raise":
        days = pd.to_datetime(unknown["date"]).dt.date
        raise SourceAvailabilityUnknownError(
            f"{len(unknown)} bars ({days.min()} to {days.max()}) come from session files whose "
            "public time isn't covered by an approved publication rule, so known_at can't "
            "place them. Pass on_unresolved='flag' to label them instead."
        )
    return frame.reset_index(drop=True)


def terms_digest(terms: Iterable) -> str:
    """SHA-256 of the caller's terms as canonical JSON, for pins."""
    from dsc_datalake.evidence.manifest import canonical_json

    def plain(value):
        if isinstance(value, date):
            return value.isoformat()
        if isinstance(value, pd.Timestamp):
            return value.isoformat()
        if isinstance(value, tuple | list):
            return [plain(v) for v in value]
        if isinstance(value, dict):
            return {k: plain(v) for k, v in value.items()}
        return value

    items = sorted(
        ({"type": type(t).__name__, **plain(dataclasses.asdict(t))} for t in terms),
        key=lambda d: (d["symbol"], d["ex_date"], d["entitlement_type"]),
    )
    return hashlib.sha256(canonical_json(items)).hexdigest()
