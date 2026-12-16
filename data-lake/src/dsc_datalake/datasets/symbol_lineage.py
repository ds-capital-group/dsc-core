"""NSE symbol changes as dated observations, and the rename chains they imply.

NSE's `symbolchange.csv` lists every ticker rename (old symbol, new symbol, effective date) as
one cumulative file. It is observed once per India day, like the security master, so a pin or
`as_of` read can say which list it followed. The file carries no ISINs, so a rename is only
*evidence*: a hop is followed only when the CM bhavcopies on each side of its effective date
show the same ISIN (or an approved `security_lineage` fact joins the two). See
`DataLake.nse_symbol_lineage`.

Corporate actions need this because NSE serves a renamed stock's whole history under its
current symbol only: LTI's actions are under LTM (LTI -> LTIM on 5-Dec-2022, LTIM -> LTM on
27-Feb-2026), and asking for LTI or LTIM returns nothing.
"""

from __future__ import annotations

import hashlib
from datetime import date, datetime, time, timedelta

import pandas as pd
import pyarrow as pa

from dsc_datalake.checks import Problem
from dsc_datalake.dataset import CacheMode, Dataset
from dsc_datalake.datasets.security_master import AmbiguousIdentityError

NSE_SYMBOL_CHANGES = "nse_symbol_changes"
SYMBOL_CHANGES_URL = "https://nsearchives.nseindia.com/content/equities/symbolchange.csv"
LINEAGE_VERSION = "1"
"""Rules for following renames. Part of adjusted-price pin versions."""

ISIN_FROM = date(2011, 6, 22)
"""First CM bhavcopy with an ISIN column; a rename before it can't be checked from files."""
SEARCH_DAYS = timedelta(days=30)
"""How far each side of a rename the CM files are searched for the old and new symbol.

About 20 sessions each way, so a stock suspended or untraded for a few days around the date,
or an effective date a day off, still finds its bars."""

ISIN_VERIFIED = "isin_verified"
LINEAGE_VERIFIED = "lineage_verified"
ISIN_CHANGED = "isin_changed"
NOT_TRADED_NEAR_RENAME = "not_traded_near_rename"
NO_ISIN = "no_isin"
NOT_STORED = "not_stored"
CURRENTLY_LISTED = "currently_listed"
NOT_RENAMED = "not_renamed"
FOLLOWED = frozenset({ISIN_VERIFIED, LINEAGE_VERIFIED})
"""Hop statuses that move `ledger_symbol` on; any other stops the chain at that hop."""

LINEAGE_COLUMNS = [
    "requested_symbol",
    "hop",
    "old_symbol",
    "new_symbol",
    "effective_date",
    "company_name",
    "isin_before",
    "isin_after",
    "status",
    "ledger_symbol",
]


def check_symbol_changes(frame: pd.DataFrame) -> list[Problem]:
    if frame.empty:
        return []
    bad = frame["old_symbol"].fillna("").eq("") | frame["new_symbol"].fillna("").eq("")
    bad |= frame["old_symbol"] == frame["new_symbol"]
    bad |= frame["effective_date"].isna()
    return [Problem("invalid symbol change rows", True, frame[bad])] if bad.any() else []


nse_symbol_changes = Dataset(
    name=NSE_SYMBOL_CHANGES,
    description=(
        "NSE's cumulative list of equity ticker renames, observed once per India day; "
        "evidence only, since it carries no ISINs."
    ),
    columns=pa.schema(
        [
            ("observation_date", pa.date32()),
            ("old_symbol", pa.string()),
            ("new_symbol", pa.string()),
            ("effective_date", pa.date32()),
            ("company_name", pa.string()),
            ("available_at", pa.timestamp("us", tz="UTC")),
            ("evidence_url", pa.string()),
            ("evidence_sha256", pa.string()),
        ]
    ),
    key_columns=[],
    unique_columns=["observation_date", "old_symbol", "new_symbol", "effective_date"],
    cache_mode=CacheMode.DATE_RANGE,
    date_column="observation_date",
    day_complete_at=time(0),
    checks=[check_symbol_changes],
)


def parse_symbol_changes(rows: pd.DataFrame, *, raw: bytes, observed_at: datetime) -> pd.DataFrame:
    """Typed rows of one `symbolchange.csv` (already read by `read_csv`).

    Exact repeats collapse. A row whose date doesn't parse raises ValueError: a partly
    readable rename list would silently drop renames. Rows whose old and new symbol are the
    same rename nothing (NSE lists some since late 2026) and are dropped.
    """
    observed_day = pd.Timestamp(observed_at).tz_convert("Asia/Kolkata").date()
    frame = pd.DataFrame(
        {
            "observation_date": observed_day,
            "old_symbol": rows["OLD SYMBOL"].str.strip().str.upper(),
            "new_symbol": rows["NEW SYMBOL"].str.strip().str.upper(),
            "effective_date": pd.to_datetime(
                rows["EFFECTIVE DATE"].str.strip(), format="%d-%b-%Y", errors="raise"
            ).dt.date,
            "company_name": rows["NAME OF THE COMPANY"].str.strip().replace("", None),
            "available_at": pd.Timestamp(observed_at).tz_convert("UTC"),
            "evidence_url": SYMBOL_CHANGES_URL,
            "evidence_sha256": hashlib.sha256(raw).hexdigest(),
        }
    )
    frame = frame[frame["old_symbol"] != frame["new_symbol"]]
    key = ["old_symbol", "new_symbol", "effective_date"]
    return frame.drop_duplicates(key).loc[:, nse_symbol_changes.columns.names]


def rename_chain(changes: pd.DataFrame, symbol: str, on: date | None = None) -> list[dict]:
    """The renames a ticker went through after `on`, in effective-date order.

    Each hop must take effect after the previous one, so a ticker NSE later reused for another
    company starts a new chain only from dates after that reuse. Two different next symbols for
    one step raise AmbiguousIdentityError; pass `on` (the date the ticker is used for) to
    choose. Cycles stop.
    """
    rows = changes.drop_duplicates(["old_symbol", "new_symbol", "effective_date"])
    hops, seen = [], {symbol}
    current, after = symbol, on
    while True:
        nexts = rows[rows["old_symbol"] == current]
        if after is not None:
            nexts = nexts[pd.to_datetime(nexts["effective_date"]) > pd.Timestamp(after)]
        if nexts.empty:
            return hops
        first = nexts[nexts["effective_date"] == nexts["effective_date"].min()]
        if first["new_symbol"].nunique() > 1:
            # Two renames on one day can't be told apart by any date.
            raise AmbiguousIdentityError(
                f"NSE lists {current} renamed to {sorted(set(first['new_symbol']))} on the same "
                "day; reconcile the list before following it"
            )
        if on is None and nexts["new_symbol"].nunique() > 1:
            raise AmbiguousIdentityError(
                f"NSE lists {current} renamed to {sorted(set(nexts['new_symbol']))}; pass the date "
                "the ticker is used for to choose"
            )
        hop = first.iloc[0]
        hops.append(
            {
                "old_symbol": current,
                "new_symbol": hop["new_symbol"],
                "effective_date": pd.Timestamp(hop["effective_date"]).date(),
                "company_name": hop["company_name"],
            }
        )
        if hop["new_symbol"] in seen:
            return hops
        seen.add(hop["new_symbol"])
        current, after = hop["new_symbol"], pd.Timestamp(hop["effective_date"]).date()
