"""Daily NSE futures and options bars, built on read from the stored F&O bhavcopy session files.

Nothing here is stored. `DataLake.get_fo_prices` reads one `nse_fo_session_contracts` item per
session (the same file DSC-32 reads for contract identity) and this module labels each row.

**Prices** are NSE's published values, never adjusted. What the DSC-33 probe found in real files
decides the rules (see docs/evidence/dsc-33-fo-prices-sample.json):

- Untraded contracts are listed with zero open, high and low and the previous close carried
  forward in `close` (and often `last`). A row with zero contracts traded therefore has no
  traded price: open, high, low, close and last are NaN and `bar_status="no_trades_reported"`.
- A zero in a traded-price field or the underlying price is NSE's "no value" marker.
- `close` is not always a trade: legacy files write the settlement price there for some
  futures (flagged `outside_high_low` when it lies outside the day's range).
- A zero futures settlement is a marker too. Before expiry a zero option settlement is a value:
  files from 2015 to 2026 carry 0 for deep out-of-the-money options, traded (at 0.05-2.00) or
  not, so it is kept and flagged `zero_settlement`.
- On an option's own expiry session the settlement field holds the underlying's settlement price
  (2024 files) or 0 (2015 files, in or out of the money), never the option's premium. It is moved
  to `underlying_settlement_price` and the option's `settlement_price` is NaN.

**Units** come from `FO_UNITS`, per file format. Raw counts keep the file's unit in `*_raw`
columns named by `*_raw_unit`; the `*_contracts` columns are always in contracts and are null
when the session lot can't convert them exactly. Turnover is NSE's turnover in rupees; for options
NSE reports notional value ((strike + premium) x quantity), not premium paid.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field

import numpy as np
import pandas as pd
import pyarrow as pa

from dsc_datalake.datasets.nse_equity_prices import (
    CLOSED,
    FAILED_STATUSES,
    FUTURE,
    NOT_YET_AVAILABLE,
    PROVIDER_GAP_REVIEWED,
    SESSION_COLUMNS,
    UNRESOLVED_STATUSES,
    VALID,
)
from dsc_datalake.datasets.nse_fo_contracts import (
    INSTRUMENTS,
    PRODUCT_TYPES,
    expiry_session,
    strike_decimal,
)

NSE_FO_PRICES = "nse_fo_prices"
"""Marker in `frame.attrs["dsc_frame"]`; this is a query result, not a stored dataset."""

FO_UNITS = {
    "legacy": {
        "volume": "contracts",
        "turnover": "inr_lakh",
        "open_interest": "underlying_units",
        "change_in_oi": "underlying_units",
    },
    "udiff": {
        "volume": "contracts",
        "turnover": "inr",
        "open_interest": "underlying_units",
        "change_in_oi": "underlying_units",
    },
}
"""Units of the stored counts per file format. Verified on the same sessions in both formats
(28/29-Feb-2024): CONTRACTS == TtlTradgVol, OPEN_INT == OpnIntrst and CHG_IN_OI ==
ChngInOpnIntrst on every row, open interest a whole multiple of the session lot on 99.99% of
rows, and TtlTrfVal / VAL_INLAKH about 100,000."""

TURNOVER_TO_INR = {"inr": 1.0, "inr_lakh": 100_000.0}
TRADED_PRICES = ["open", "high", "low", "close", "last", "prev_close", "underlying_price"]
PUBLISHED_PRICES = [*TRADED_PRICES, "settlement_price"]
NOT_IN_LEGACY = {"last", "prev_close", "underlying_price", "trades"}
"""Fields legacy files don't have: null, but not flagged as unpublished."""

_TS = pa.timestamp("us", tz="UTC")
FO_BAR_SCHEMA = pa.schema(
    [
        pa.field("session_date", pa.date32(), nullable=False),
        pa.field("contract_id", pa.string(), nullable=False),
        pa.field("contract_key", pa.string(), nullable=False),
        pa.field("exchange", pa.string(), nullable=False),
        pa.field("segment", pa.string(), nullable=False),
        pa.field("instrument", pa.string(), nullable=False),
        pa.field("product_type", pa.string(), nullable=False),
        pa.field("underlying_kind", pa.string(), nullable=False),
        pa.field("underlying_symbol", pa.string(), nullable=False),
        pa.field("expiry_date", pa.date32(), nullable=False),
        ("actual_expiry_date", pa.date32()),  # UDiFF only
        ("strike", pa.decimal128(14, 2)),  # options only
        ("strike_paise", pa.int64()),
        ("option_type", pa.string()),
        ("option_side", pa.string()),
        ("token", pa.int64()),  # UDiFF only
        ("trading_symbol", pa.string()),  # UDiFF only
        ("session_lot", pa.int64()),  # UDiFF only
        ("open", pa.float64()),
        ("high", pa.float64()),
        ("low", pa.float64()),
        ("close", pa.float64()),
        ("last", pa.float64()),
        ("prev_close", pa.float64()),
        ("underlying_price", pa.float64()),
        ("settlement_price", pa.float64()),
        ("underlying_settlement_price", pa.float64()),
        ("contracts_traded", pa.int64()),
        ("volume_raw", pa.int64()),
        ("volume_raw_unit", pa.string()),
        ("turnover_inr", pa.float64()),
        ("trades", pa.int64()),
        ("open_interest_contracts", pa.int64()),
        ("change_in_oi_contracts", pa.int64()),
        ("open_interest_raw", pa.int64()),
        ("change_in_oi_raw", pa.int64()),
        ("oi_raw_unit", pa.string()),
        pa.field("price_unit", pa.string(), nullable=False),
        pa.field("currency", pa.string(), nullable=False),
        pa.field("granularity", pa.string(), nullable=False),
        pa.field("price_basis", pa.string(), nullable=False),
        pa.field("bar_status", pa.string(), nullable=False),
        pa.field("quality_flags", pa.string(), nullable=False),
        pa.field("expiry_session", pa.bool_(), nullable=False),
        ("calendar_status", pa.string()),
        ("session_type", pa.string()),
        ("session_open_utc", _TS),
        ("session_close_utc", _TS),
        pa.field("file_format", pa.string(), nullable=False),
        pa.field("evidence_url", pa.string(), nullable=False),
        pa.field("evidence_sha256", pa.string(), nullable=False),
        ("revision_id", pa.string()),
        pa.field("fetched_at", _TS, nullable=False),
        pa.field("available_at", _TS, nullable=False),
        pa.field("availability_basis", pa.string(), nullable=False),
    ]
)
FO_BAR_COLUMNS = FO_BAR_SCHEMA.names
SPEC_JOIN_COLUMNS = [
    "underlying_id",
    "underlying_status",
    "underlying_basis",
    "underlying_isin",
    "exercise_style",
    "units_per_contract",
    "lot_status",
    "lot_evidence",
    "value_per_price_unit",
    "multiplier_status",
    "quote_unit",
    "tick_size",
    "tick_status",
    "settlement_method",
    "settlement_status",
    "delivery_status",
    "last_trading_date",
    "last_trading_status",
    "expiry_conflict",
    "master_file_date",
    "evidence_version",
    "spec_status",
    "unresolved_fields",
]
"""Specification columns `get_fo_prices(with_specs=True)` appends, from the same session's terms
(see `fo_contract_specs.SPEC_COLUMNS`). `settlement_method` is the contract's cash or physical
settlement; the bar's own `settlement_price` is the bhavcopy's price and is unrelated."""
DATE_COLUMNS = ["session_date", "expiry_date", "actual_expiry_date"]
UNITS = {
    **{c: "price_unit" for c in ("open", "high", "low", "close", "last", "prev_close")},
    "settlement_price": "price_unit",
    "strike": "price_unit",
    "strike_paise": "price_unit x 100 (paise or hundredths of an index point)",
    "underlying_price": "the underlying's price_unit",
    "underlying_settlement_price": "the underlying's price_unit",
    "session_lot": "underlying units per contract",
    "contracts_traded": "contracts",
    "volume_raw": "volume_raw_unit",
    "turnover_inr": "INR (options: notional, not premium)",
    "trades": "trades (count)",
    "open_interest_contracts": "contracts",
    "change_in_oi_contracts": "contracts",
    "open_interest_raw": "oi_raw_unit",
    "change_in_oi_raw": "oi_raw_unit",
}
"""Unit of every quantity column; a value naming another column means "the unit it gives"."""


def build_fo_bars(
    rows: pd.DataFrame, sessions: pd.DataFrame, *, include_published: bool = False
) -> pd.DataFrame:
    """Label stored session-file rows as bars (see `FO_BAR_COLUMNS`). Values are never adjusted.

    `rows` are `nse_fo_session_contracts` rows (with `fetched_at`) for any number of sessions;
    `sessions` is the per-day table from `DataLake._fo_price_sessions` and supplies calendar
    hours, the revision and its commit time.
    """
    if rows is None or rows.empty:
        return _typed(pd.DataFrame(columns=FO_BAR_COLUMNS), include_published)
    rows = rows.reset_index(drop=True).copy()
    if include_published:
        rows = rows.assign(**rows[PUBLISHED_PRICES].add_prefix("published_"))
    flags: list[list[str]] = [[] for _ in range(len(rows))]

    def flag(mask, label: str) -> None:
        for index in np.flatnonzero(np.asarray(mask, dtype=bool)):
            flags[index].append(label)

    legacy = (rows["file_format"] == "legacy").to_numpy()
    rows["session_date"] = pd.to_datetime(rows["trade_date"])
    rows["exchange"], rows["segment"] = "NSE", "FO"
    rows["product_type"] = rows["instrument"].map(PRODUCT_TYPES)
    rows["underlying_kind"] = rows["instrument"].map(lambda i: INSTRUMENTS[i][0])
    rows["strike"] = [strike_decimal(p) for p in rows["strike_paise"]]
    rows["option_side"] = rows["option_type"].map(_side)
    rows["session_lot"] = rows["lot_size"]
    rows["expiry_session"] = expiry_session(rows).to_numpy()
    option = rows["instrument"].isin(["OPTIDX", "OPTSTK"]).to_numpy()

    volume = rows["volume"].astype("Float64")
    untraded = (volume == 0).fillna(False).to_numpy(bool)
    for column in TRADED_PRICES:
        values = rows[column].astype(float)
        infinite = np.isinf(values).to_numpy()
        zero = (values == 0).to_numpy()
        missing = values.isna().to_numpy()
        flag(infinite, f"non_finite:{column}")
        flag(zero, f"zero_sentinel:{column}")
        if column not in NOT_IN_LEGACY:
            flag(missing, f"not_published:{column}")
        else:
            flag(missing & ~legacy, f"not_published:{column}")
        values = values.where(~infinite & ~zero)
        if column in ("open", "high", "low", "close", "last"):
            # An untraded row's close/last is the previous close carried forward.
            flag(untraded & values.notna().to_numpy(), f"stale_price_dropped:{column}")
            values = values.where(~untraded)
        rows[column] = values

    settle = rows["settlement_price"].astype(float)
    expiring_option = option & rows["expiry_session"].to_numpy(bool)
    infinite, zero = np.isinf(settle).to_numpy(), (settle == 0).to_numpy()
    # Before expiry a zero option settlement is NSE's theoretical value of a deep
    # out-of-the-money option; for a future, or in an expiring option's field, it is a marker.
    sentinel = zero & (~option | expiring_option)
    flag(infinite, "non_finite:settlement_price")
    flag(sentinel, "zero_sentinel:settlement_price")
    flag(zero & ~sentinel, "zero_settlement")
    flag(settle.isna().to_numpy(), "not_published:settlement_price")
    settle = settle.where(~infinite & ~sentinel)
    flag(expiring_option & settle.notna().to_numpy(), "settlement_is_underlying_price")
    rows["underlying_settlement_price"] = settle.where(expiring_option)
    rows["settlement_price"] = settle.where(~expiring_option)

    units = rows["file_format"].map(FO_UNITS)
    rows["volume_raw"] = rows["volume"]
    rows["volume_raw_unit"] = units.map(lambda u: u["volume"])
    rows["open_interest_raw"] = rows["open_interest"]
    rows["change_in_oi_raw"] = rows["change_in_oi"]
    rows["oi_raw_unit"] = units.map(lambda u: u["open_interest"])
    flag(volume.isna().to_numpy(bool), "not_published:volume")
    lot = exact_int64(rows["session_lot"])
    lot = lot.where(lot > 0)
    for target, raw, unit in (
        ("contracts_traded", "volume_raw", "volume_raw_unit"),
        ("open_interest_contracts", "open_interest_raw", "oi_raw_unit"),
        ("change_in_oi_contracts", "change_in_oi_raw", "oi_raw_unit"),
    ):
        # Integer arithmetic throughout: a count above 2**53 must not pass through a float.
        values = exact_int64(rows[raw])
        in_contracts = (rows[unit] == "contracts").to_numpy()
        exact = (lot.notna() & ((values % lot) == 0)).fillna(False)
        converted = (values // lot).where(exact)
        result = values.where(in_contracts, converted)
        # Only a published lot that doesn't divide is a row problem; legacy files have no lot.
        unresolved = values.notna() & result.isna() & lot.notna()
        flag(unresolved.to_numpy(bool), f"unit_unresolved:{target}")
        rows[target] = result
    factor = units.map(lambda u: TURNOVER_TO_INR[u["turnover"]])
    rows["turnover_inr"] = (rows["turnover"].astype(float) * factor).round(2)

    traded = ~untraded & volume.notna().to_numpy(bool)
    ohlc_missing = rows[["open", "high", "low", "close"]].isna().any(axis=1).to_numpy()
    rows["bar_status"] = np.select(
        [volume.isna().to_numpy(bool), untraded, ohlc_missing],
        ["volume_not_published", "no_trades_reported", "prices_missing"],
        "traded",
    )
    allowance = 1e-6 * rows["high"].abs()
    outside = (rows[["open", "close"]].max(axis=1) > rows["high"] + allowance) | (
        rows[["open", "close"]].min(axis=1) < rows["low"] - allowance
    )
    flag(traded & outside.fillna(False).to_numpy(bool), "outside_high_low")

    rows["price_unit"] = np.where(
        rows["underlying_kind"] == "index", "index_points", "inr_per_share"
    )
    rows["currency"], rows["granularity"], rows["price_basis"] = "INR", "1d", "raw"
    info = sessions.set_index("date")
    for column in ("calendar_status", "session_type", "session_open_utc", "session_close_utc"):
        rows[column] = rows["session_date"].map(info[column]) if column in info else None
    rows["revision_id"] = rows["session_date"].map(info["revision_id"])
    committed = rows["session_date"].map(info["available_at"])
    rows["availability_basis"] = np.where(committed.notna(), "lake_commit", "lake_receipt")
    rows["available_at"] = committed.where(committed.notna(), rows["fetched_at"])
    rows["quality_flags"] = [";".join(f) for f in flags]
    rows = rows.sort_values(["session_date", "contract_key"], ignore_index=True)
    return _typed(rows, include_published)


# ----- Coverage -----

CONTRACT_COVERAGE_COLUMNS = [
    "contract_id",
    "contract_key",
    "instrument",
    "underlying_symbol",
    "expiry_date",
    "strike",
    "option_type",
    "contract_status",
    "first_observed",
    "last_observed",
    "sessions_present",
    "traded_sessions",
    "no_trade_sessions",
    "gap_sessions",
    "unverified_sessions",
    "contract_complete",
]
GAP_COLUMNS = ["contract_id", "contract_key", "session_date", "reason"]
ABSENT = "absent_from_valid_file"
LIMITATIONS = (
    "First/last observed sessions are the requested sessions with a bar, not listing or "
    "last-trading dates; gaps are counted only inside that observed span.",
    "Untraded contracts have no traded price: open/high/low/close/last are NaN and only the "
    "settlement price (if published) remains.",
    "An expiring option's settlement field is the underlying's settlement price (2024 files) "
    "or 0 (2015 files); it is reported as underlying_settlement_price, not as a premium.",
    "Open interest is published in underlying units; contracts are derived only where the "
    "session's own lot (UDiFF files, from 2024) divides it exactly.",
    "Option turnover is NSE's notional value ((strike + premium) x quantity), not premium paid.",
)


@dataclass
class FoPriceCoverage:
    """What the lake could prove about F&O prices in a range; see docs/usage.md.

    `summary` is about the whole-market files; `contracts` and `gaps` are about each contract
    inside its observed span. A complete market file set can still leave a contract with gaps.
    """

    sessions: pd.DataFrame
    summary: dict
    contracts: pd.DataFrame
    gaps: pd.DataFrame
    limitations: list[str] = field(default_factory=list)


def build_fo_price_coverage(
    sessions: pd.DataFrame,
    bars: pd.DataFrame,
    not_observed: Iterable[tuple[str, str]] = (),
    limitations: Iterable[str] = (),
) -> FoPriceCoverage:
    """Summarise market-file completeness and per-contract gaps. Nothing is inferred or filled.

    `not_observed` are requested (contract_id, as given) pairs no session file listed; they get
    a row with zero sessions instead of an error.
    """
    days = sessions.set_index("date")["file_status"]
    counts = days.value_counts()
    failed = int(days.isin(FAILED_STATUSES).sum())
    unresolved = int(days.isin(UNRESOLVED_STATUSES).sum())
    reviewed_gaps = int(counts.get(PROVIDER_GAP_REVIEWED, 0))
    pending = int(days.isin({FUTURE, NOT_YET_AVAILABLE}).sum())
    summary = {
        "requested_days": len(days),
        "closed_days": int(counts.get(CLOSED, 0)),
        "expected_sessions": int((~days.isin({CLOSED, FUTURE, NOT_YET_AVAILABLE})).sum()),
        "valid_files": int(counts.get(VALID, 0)),
        "failed_days": failed,
        "unresolved_days": unresolved,
        "reviewed_gap_days": reviewed_gaps,
        "not_yet_available_days": pending,
        # A day that can't be final yet is not covered, so a range reaching past now is never
        # complete even though nothing failed.
        "market_files_complete": failed == 0 and unresolved == 0 and pending == 0,
        # Every file NSE has, with the missing ones only where an approved fact names them.
        "market_files_complete_except_reviewed_gaps": (
            failed == 0 and unresolved == reviewed_gaps and pending == 0
        ),
    }
    ordered = days.sort_index()
    rows, gaps = [], []
    for contract, own in bars.groupby("contract_id", sort=False):
        present = set(own["session_date"])
        first, last = own["session_date"].min(), own["session_date"].max()
        span = ordered[(ordered.index >= first) & (ordered.index <= last)]
        absent = [d for d, s in span.items() if s == VALID and d not in present]
        unverified = [
            (d, s) for d, s in span.items() if s in FAILED_STATUSES or s in UNRESOLVED_STATUSES
        ]
        head = own.iloc[0]
        for day in absent:
            gaps.append((contract, head.contract_key, day, ABSENT))
        for day, status in unverified:
            gaps.append((contract, head.contract_key, day, status))
        rows.append(
            {
                "contract_id": contract,
                "contract_key": head.contract_key,
                "instrument": head.instrument,
                "underlying_symbol": head.underlying_symbol,
                "expiry_date": head.expiry_date,
                "strike": head.strike,
                "option_type": head.option_type,
                "contract_status": "observed",
                "first_observed": first,
                "last_observed": last,
                "sessions_present": len(present),
                "traded_sessions": int((own["bar_status"] == "traded").sum()),
                "no_trade_sessions": int((own["bar_status"] == "no_trades_reported").sum()),
                "gap_sessions": len(absent),
                "unverified_sessions": len(unverified),
                "contract_complete": not absent and not unverified,
            }
        )
    for contract, given in not_observed:
        rows.append(
            {
                "contract_id": contract,
                "contract_key": given if str(given).startswith("NSE:FO:") else None,
                "contract_status": "not_observed",
                "first_observed": pd.NaT,
                "last_observed": pd.NaT,
                "sessions_present": 0,
                "traded_sessions": 0,
                "no_trade_sessions": 0,
                "gap_sessions": 0,
                "unverified_sessions": 0,
                "contract_complete": False,
            }
        )
    contracts = pd.DataFrame(rows, columns=CONTRACT_COVERAGE_COLUMNS)
    contracts = contracts.sort_values(["contract_status", "contract_key"], ignore_index=True)
    gap_frame = pd.DataFrame(gaps, columns=GAP_COLUMNS)
    gap_frame = gap_frame.sort_values(["contract_key", "session_date"], ignore_index=True)
    return FoPriceCoverage(
        sessions=sessions.loc[:, SESSION_COLUMNS].reset_index(drop=True),
        summary=summary,
        contracts=contracts,
        gaps=gap_frame,
        limitations=[*LIMITATIONS, *limitations],
    )


def exact_int64(values) -> pd.Series:
    """Whole numbers as nullable Int64 without passing through a float (exact to 2**63 - 1)."""
    series = pd.Series(values)
    if isinstance(series.dtype, pd.Int64Dtype):
        return series
    return pd.Series(
        pd.array([None if pd.isna(v) else int(v) for v in series], dtype="Int64"),
        index=series.index,
    )


def _side(option_type) -> str | None:
    if option_type is None or pd.isna(option_type):
        return None
    return "call" if str(option_type).startswith("C") else "put"


def _typed(frame: pd.DataFrame, include_published: bool) -> pd.DataFrame:
    schema = FO_BAR_SCHEMA
    if include_published:
        schema = pa.schema([*schema, *[(f"published_{c}", pa.float64()) for c in PUBLISHED_PRICES]])
    frame = frame.reindex(columns=schema.names)
    for column in DATE_COLUMNS:
        frame[column] = pd.to_datetime(frame[column]).dt.date
    for column in ("session_open_utc", "session_close_utc", "fetched_at", "available_at"):
        frame[column] = pd.to_datetime(frame[column], utc=True)
    for name in schema.names:
        if schema.field(name).type == pa.int64():
            frame[name] = exact_int64(frame[name])
    frame["expiry_session"] = frame["expiry_session"].astype(bool)
    table = pa.Table.from_pandas(frame, schema=schema, preserve_index=False, safe=True)
    result = table.to_pandas(types_mapper={pa.int64(): pd.Int64Dtype()}.get)
    for column in DATE_COLUMNS:
        result[column] = pd.to_datetime(result[column]).astype("datetime64[ns]")
    result.attrs = {
        "dsc_frame": NSE_FO_PRICES,
        "price_basis": "raw",
        "granularity": "1d",
        "currency": "INR",
        "units": dict(UNITS),
    }
    return result
