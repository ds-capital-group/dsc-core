"""Request-horizon action coverage: may an adjusted row be trusted to have every event?

A row dated `d`, adjusted to anchor `A`, has the request horizon `[lo, hi]` with
`lo = min(d, A)` and `hi = max(d, A)` (a row may be dated after an early anchor). It is
`verified` only when all of these hold:

- an approved `action_coverage` fact for the row's lineage has `verified_from <= lo` and
  `verified_through >= hi`, and its families include every family the convention needs;
- that coverage cites an approved `action_census` covering those families and years;
- no factor in `(lo, hi]` is unresolved, a known gap, conflicting, not provably public at
  `known_at`, or of another security, and no price jump there is unexplained (price_jumps.py);
- no session in `(lo, hi]` is failed or unresolved.

Without any coverage fact the row is `exchange_ledger_only`: the NSE feed is all there is,
and it doesn't serve every historical action. A coverage fact that doesn't reach is
`unverified` and raises `ActionCoverageError`. By default (`on_unverified_coverage="warn"`)
`exchange_ledger_only` rows come back labelled with one `ActionCoverageWarning`; "raise"
refuses them too, and "flag" labels everything silently. See `enforce_coverage`.
"""

from __future__ import annotations

import warnings
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date

import pandas as pd

from dsc_datalake.datasets.corporate_actions import CAPITAL_EVENTS, SHARE_EVENTS
from dsc_datalake.datasets.equity_identity import lineage_of
from dsc_datalake.datasets.nse_equity_prices import FAILED_STATUSES, UNRESOLVED_STATUSES
from dsc_datalake.datasets.price_jumps import UNEXPLAINED_PRICE_JUMP
from dsc_datalake.temporal import latest

COVERAGE_VERSION = "coverage-3"
"""Version of the coverage rules. Pins record it."""

COVERAGE_STATUSES = ("verified", "exchange_ledger_only", "unverified")

NSE_LEDGER_FLOOR = date(2005, 1, 1)
"""Earliest ex-date seen in sampled NSE corporate-action responses. Informational only: it is
not proof that NSE serves every action after it, so it never makes a row verified."""

NEEDED_FAMILIES = {
    "split_adjusted": (*SHARE_EVENTS, *CAPITAL_EVENTS),
    "special_dividend_adjusted": (*SHARE_EVENTS, *CAPITAL_EVENTS, "cash_dividend"),
    "total_return": (*SHARE_EVENTS, *CAPITAL_EVENTS, "cash_dividend"),
}


class ActionCoverageError(LookupError):
    """Adjusted rows whose action history isn't verified over their request horizon."""

    def __init__(self, rows: pd.DataFrame):
        self.rows = rows
        reasons = rows.groupby(["action_coverage", "coverage_reason"]).size()
        listed = "; ".join(f"{s} ({r}): {n} rows" for (s, r), n in reasons.items())
        super().__init__(
            f"Adjusted rows lack verified action coverage: {listed}. Pass "
            "on_unverified_coverage='flag' to label them instead."
        )


class ActionCoverageWarning(UserWarning):
    """Adjusted rows rest on NSE's action list alone: nobody has reviewed that it's complete."""


ON_UNVERIFIED_COVERAGE = ("warn", "raise", "flag")


def check_coverage_mode(value: str) -> None:
    if value not in ON_UNVERIFIED_COVERAGE:
        raise ValueError(f"on_unverified_coverage must be one of {ON_UNVERIFIED_COVERAGE}")


def enforce_coverage(rows: pd.DataFrame, mode: str, *, names: str) -> None:
    """Apply `on_unverified_coverage` to labelled rows; `names` is the column to list.

    "warn" accepts only `exchange_ledger_only` rows. An `unverified` row has a known problem (an
    unresolved event, an unreadable session, coverage that stops short), so it raises.
    """
    if mode == "flag":
        return
    uncovered = rows[rows["action_coverage"] != "verified"]
    refused = (
        uncovered
        if mode == "raise"
        else uncovered[uncovered["action_coverage"] != "exchange_ledger_only"]
    )
    if not refused.empty:
        raise ActionCoverageError(refused)
    if not uncovered.empty:
        found = sorted(set(uncovered[names].astype(str)))
        listed = ", ".join(found[:5]) + (f" and {len(found) - 5} more" if len(found) > 5 else "")
        warnings.warn(
            f"No reviewed action coverage for {listed}: the adjusted prices use NSE's "
            "corporate-action list alone, which may miss events. Those rows have "
            "action_coverage='exchange_ledger_only'. Pass on_unverified_coverage='raise' to "
            "refuse them or 'flag' to silence this.",
            ActionCoverageWarning,
            stacklevel=3,
        )


@dataclass(frozen=True)
class CoverageWindow:
    lineage_id: str
    verified_from: date
    verified_through: date
    families: frozenset[str]
    census_families: frozenset[str]
    census_years: tuple[int, int] | None
    fact_ids: tuple[str, ...]


def coverage_windows(evidence, lineage_table: Mapping[str, str]) -> list[CoverageWindow]:
    """Approved coverage facts with the census each cites (empty census when unapproved)."""
    censuses = {f.fact_id: f for f in evidence.facts("action_census")}
    windows = []
    for fact in evidence.facts("action_coverage"):
        census = censuses.get(fact.get("census"))
        windows.append(
            CoverageWindow(
                lineage_id=lineage_of(fact.get("isin"), lineage_table),
                verified_from=date.fromisoformat(fact.get("verified_from")),
                verified_through=date.fromisoformat(fact.get("verified_through")),
                families=frozenset(fact.get("families")),
                census_families=frozenset(census.get("families")) if census else frozenset(),
                census_years=(int(census.get("years_from")), int(census.get("years_to")))
                if census
                else None,
                fact_ids=(fact.fact_id, census.fact_id) if census else (fact.fact_id,),
            )
        )
    return windows


BLOCKING_FACTOR_STATUSES = ("unresolved",)


def horizon(day, anchor) -> tuple[pd.Timestamp, pd.Timestamp]:
    """(lo, hi): the dates between a row and its anchor, in order."""
    day, anchor = pd.Timestamp(day), pd.Timestamp(anchor)
    return min(day, anchor), max(day, anchor)


def factor_availability(dates: Iterable, anchor, factors: pd.DataFrame) -> list:
    """For each date, when the last applied factor between it and the anchor became public."""
    applied = factors[(factors["status"] == "applied") & factors["in_convention"]]
    ex = pd.to_datetime(applied["ex_date"])
    return [
        latest(
            applied.loc[ex.between(*horizon(day, anchor), inclusive="right"), "factor_available_at"]
        )
        for day in pd.to_datetime(pd.Series(dates))
    ]


def row_coverage(
    rows: pd.DataFrame,
    *,
    anchor: pd.Timestamp,
    factors: pd.DataFrame,
    sessions: pd.DataFrame,
    windows: Iterable[CoverageWindow],
    convention: str,
    lineage_id: str | None,
    blocked_sessions: Iterable[pd.Timestamp] = (),
) -> pd.DataFrame:
    """`action_coverage`, `coverage_reason` and `coverage_fact_ids` for each row's date."""
    needed = frozenset(NEEDED_FAMILIES[convention])
    windows = [w for w in windows if lineage_id is not None and w.lineage_id == lineage_id]
    blocking = factors[
        (factors["status"].isin(BLOCKING_FACTOR_STATUSES) & factors["in_convention"])
        | (factors["status_reason"] == "identity_mismatch")
    ]
    break_days = sorted(pd.Timestamp(d) for d in blocking["ex_date"].dropna())
    jumps = set(
        pd.to_datetime(blocking.loc[blocking["status_reason"] == UNEXPLAINED_PRICE_JUMP, "ex_date"])
    )
    bad_sessions = sorted(
        {pd.Timestamp(d) for d in blocked_sessions}
        | {
            pd.Timestamp(d)
            for d in sessions.loc[
                sessions["file_status"].isin(FAILED_STATUSES | UNRESOLVED_STATUSES), "date"
            ]
        }
    )
    anchor = pd.Timestamp(anchor)
    statuses, reasons, cited = [], [], []
    for day in pd.to_datetime(rows["date"]):
        lo, hi = horizon(day, anchor)
        breaks = [d for d in break_days if lo < d <= hi]
        holes = [d for d in bad_sessions if lo < d <= hi]
        status, reason, ids = "unverified", None, ()
        if breaks:
            kind = "unresolved_factor" if breaks[0] not in jumps else UNEXPLAINED_PRICE_JUMP
            reason = f"{kind}:{breaks[0].date()}"
        elif holes:
            reason = f"unverified_session:{holes[0].date()}"
        elif not windows:
            status, reason = "exchange_ledger_only", "no_action_coverage"
        else:
            reason = _window_reason(windows, lo.date(), hi.date(), needed, after=day > anchor)
            if reason is None:
                status = "verified"
                ids = next(
                    w.fact_ids
                    for w in windows
                    if _window_reason([w], lo.date(), hi.date(), needed) is None
                )
        statuses.append(status)
        reasons.append(reason)
        cited.append(";".join(ids))
    return pd.DataFrame(
        {"action_coverage": statuses, "coverage_reason": reasons, "coverage_fact_ids": cited},
        index=rows.index,
    )


def _window_reason(
    windows, lo: date, hi: date, needed: frozenset, *, after: bool = False
) -> str | None:
    """None when one window covers [lo, hi] fully, else why the closest one doesn't.

    `after` says the row is dated after its anchor, so `hi` is the row, not the anchor.
    """
    reason = "no_window_reaches"
    for window in windows:
        if window.verified_from > lo:
            reason = "anchor_before_verified_from" if after else "row_before_verified_from"
        elif window.verified_through < hi:
            reason = "row_after_verified_through" if after else "anchor_after_verified_through"
        elif not needed <= window.families:
            reason = "families_missing:" + ",".join(sorted(needed - window.families))
        elif window.census_years is None:
            reason = "census_missing"
        elif not needed <= window.census_families:
            reason = "census_families_missing:" + ",".join(sorted(needed - window.census_families))
        elif not (window.census_years[0] <= lo.year and hi.year <= window.census_years[1]):
            reason = "census_years_missing"
        else:
            return None
    return reason
