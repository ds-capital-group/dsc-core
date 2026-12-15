"""Warnings about what a `get_equity_prices` result leaves out or can't vouch for.

A query with no rows, a range cut short by a ticker rename and an action list older than the
prices all return plausible data, so the caller is told. These are pure helpers; the lake
supplies the rename list and the ISIN check. Nothing here changes a row or fails a read.
"""

from __future__ import annotations

import warnings
from collections.abc import Callable, Iterable
from datetime import date

import pandas as pd

from dsc_datalake.datasets.nse_equity_prices import VALID
from dsc_datalake.datasets.symbol_lineage import FOLLOWED, ISIN_CHANGED

MAX_HOPS = 20


class IncompletePricesWarning(UserWarning):
    """Prices came back, but fewer than asked for, or adjusted with an old action list."""


def warn_incomplete(message: str) -> None:
    warnings.warn(message, IncompletePricesWarning, stacklevel=4)


def read_days(sessions: pd.DataFrame) -> list[pd.Timestamp]:
    """The days whose session file was read, in order."""
    return sorted(pd.to_datetime(sessions.loc[sessions["file_status"] == VALID, "date"]))


def short_queries(queries: Iterable[str], bars: pd.DataFrame, days: list) -> dict[str, tuple]:
    """{query: (first bar, last bar)} for queries that don't reach both ends of `days`.

    Both are None for a query with no bars. With no session file read there is nothing to say.
    """
    if not days:
        return {}
    spans = bars.groupby("query")["date"].agg(["min", "max"]) if len(bars) else pd.DataFrame()
    found = {}
    for query in queries:
        if query not in spans.index:
            found[query] = (None, None)
        elif spans.at[query, "min"] > days[0] or spans.at[query, "max"] < days[-1]:
            found[query] = (spans.at[query, "min"], spans.at[query, "max"])
    return found


def other_symbols(
    changes: pd.DataFrame, query: str, span: tuple, days: list, check: Callable[[dict], str]
) -> list[tuple[str, str, date, bool]]:
    """Symbols the same stock used on the days of `days` that `query` has no bar for.

    Returns (old symbol, new symbol, effective date, proven) per rename, oldest first. `check`
    gives a hop's `nse_symbol_lineage` status: a changed ISIN is another security and ends the
    chain; one the stored files can't check is kept but not `proven`.
    """
    changes = changes.assign(_on=pd.to_datetime(changes["effective_date"]))
    first, last = span

    def hops(column: str, other: str, newest_first: bool, missing: Callable) -> list:
        chain, current, bound, seen = [], query, None, {query}
        while len(chain) < MAX_HOPS:
            rows = changes[(changes[column] == current) & changes["_on"].map(missing).astype(bool)]
            if bound is not None:
                rows = rows[rows["_on"] < bound if newest_first else rows["_on"] > bound]
            for row in rows.sort_values("_on", ascending=not newest_first).to_dict("records"):
                hop = {
                    "old_symbol": row["old_symbol"],
                    "new_symbol": row["new_symbol"],
                    "effective_date": row["_on"].date(),
                }
                status = check(hop) if row[other] not in seen else ISIN_CHANGED
                if status != ISIN_CHANGED:
                    break
            else:
                return chain
            chain.append((*hop.values(), status in FOLLOWED))
            current, bound = hop[other], row["_on"]
            seen.add(current)
        return chain

    # A rename matters only if a session that was read, and that the query misses, is beyond it.
    before = [d for d in days if first is None or d < first]
    after = [d for d in days if last is None or d > last]
    earlier = hops("new_symbol", "old_symbol", True, lambda on: bool(before) and before[0] < on)
    later = hops("old_symbol", "new_symbol", False, lambda on: bool(after) and on <= after[-1])
    return earlier[::-1] + later


def missing_rows_message(
    query: str, span: tuple, days: list, by: str, renames: list, *, checked: bool = True
) -> str | None:
    """What to tell the caller about one short query, or None when nothing is known missing.

    `checked=False` says renames couldn't be looked up, so a short range may be one.
    """
    unchecked = "; NSE's current rename list couldn't be read, so rows under another symbol can't be ruled out"
    asked = f"{days[0].date()} to {days[-1].date()}"
    if span[0] is None:
        text = f"{query} has no rows in the sessions read from {asked} (by={by!r})"
        if not renames:
            text += "; check the identifier, or whether it traded then in these series"
            return text if checked else text + unchecked
    elif not renames and checked:
        return None
    else:
        text = f"{query} only has rows from {span[0].date()} to {span[1].date()} of {asked}"
        if not renames:
            return text + unchecked
    listed = ", ".join(
        f"{old} -> {new} on {on}" + ("" if proven else " (ISIN not checked)")
        for old, new, on, proven in renames
    )
    text = (
        f"{text}; the stock traded under another symbol: {listed}. Query its ISIN with "
        "by='isin' to get every symbol's rows"
    )
    return text if checked else text + unchecked


def stale_actions_message(query: str, ledger_symbol: str, observed: date, through: date) -> str:
    shown = query if query == ledger_symbol else f"{query} (actions under {ledger_symbol})"
    return (
        f"Adjusted prices of {shown} run to {through}, but its corporate action list was last "
        f"fetched on {observed}; later events are missing from the adjustment. Read online or "
        "refresh the list first"
    )
