"""Contract specifications per session, amendments and calculations, built on read.

Nothing here is stored. For a session S the lake reads two whole-market files: the contract
master generated at the end of the previous FO session P(S) (terms loaded before trading on S)
and S's own bhavcopy (what was listed that session). `merge_observations` joins them per
contract; `build_specs` turns each observation into terms with a status and a reason for every
field it can't prove. Amendments come from comparing observations of one token across sessions.

Reviewed circulars (`nse_fo_evidence`) only explain or cross-check observed values. A value no
file published stays null with its reason; it is never filled from today's file or a rule.
"""

from __future__ import annotations

import numbers
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation

import pandas as pd

from dsc_datalake.datasets.exchange_calendar import (
    INDIA_TIMEZONE,
    SessionUnknownError,
    adjust_expiry,
)
from dsc_datalake.datasets.nse_fo_contracts import (
    INSTRUMENTS,
    PRODUCT_TYPES,
    index_underlying_id,
    strike_decimal,
)
from dsc_datalake.datasets.security_master import security_id
from dsc_datalake.sources.nse_calendar_evidence import ANNUAL_LISTS, EXPIRY_NOTICES, Circular
from dsc_datalake.sources.nse_fo_evidence import (
    CONTRACT_ADJUSTMENTS,
    EXPIRY_REVISIONS,
    FO_EVIDENCE_VERSION,
    INDEX_UNDERLYINGS,
    LOT_REVISIONS,
    REVIEWED_FROM,
    REVIEWED_THROUGH,
    VALUE_PER_PRICE_UNIT,
    expiry_day_rule,
    in_scope,
)

RESOLVED_LOT = ("verified_master_and_session", "contract_master", "session_file")
RESOLVED_MULTIPLIER = (
    "reviewed_contract_value_rule",
    "contract_value_rule_unreviewed_since_window",
)
FO_SEGMENT_FROM = date(2000, 6, 12)
"""NSE's first equity-derivative session (index futures); no file is requested before it."""
BEFORE_ARCHIVE = "before_archive"
PREVIOUS_SESSION_UNKNOWN = "previous_session_unknown"
CALENDAR_UNAVAILABLE = "calendar_unavailable"
BEFORE_SEGMENT = "before_fo_segment"
NOT_REQUESTED = "not_requested"
"""Master status of a price-only run: no master was asked for, so nothing is missing."""
FO_UNRESOLVED_STATUSES = frozenset({BEFORE_ARCHIVE, PREVIOUS_SESSION_UNKNOWN, CALENDAR_UNAVAILABLE})
"""No file can be named for the day (outside the archive or no previous session): reported."""

FO_SESSION_COLUMNS = [
    "date",
    "calendar_status",
    "session_type",
    "session_file_status",
    "session_file_format",
    "session_rows_in_file",
    "session_url",
    "session_sha256",
    "session_revision_id",
    "session_fetched_at",
    "session_available_at",
    "master_file_date",
    "master_file_status",
    "master_rows_in_file",
    "master_url",
    "master_sha256",
    "master_revision_id",
    "master_fetched_at",
    "master_available_at",
    "detail",
]
CLOSING_AUCTION_FROM = date(2026, 8, 3)
"""From this date FO hours include a closing auction; expiry-day cutoffs for expiring contracts
were not reviewed, so no last trading time is given from then on."""

OBSERVATION_COLUMNS = [
    "session_date",
    "contract_id",
    "contract_key",
    "instrument",
    "underlying_symbol",
    "expiry_date",
    "strike_paise",
    "option_type",
    "token",
    "session_token",
    "trading_symbol",
    "token_conflict",
    "in_session_file",
    "in_contract_master",
    "session_lot",
    "master_lot",
    "master_min_lot",
    "tick_paise",
    "settlement_code",
    "exercise_code",
    "start_date",
    "prtd_to_trad",
    "underlying_token",
    "actual_expiry_date",
    "master_file_date",
    "master_url",
    "master_sha256",
    "master_revision_id",
    "master_fetched_at",
    "master_available_at",
    "session_file_format",
    "session_url",
    "session_sha256",
    "session_revision_id",
    "session_fetched_at",
    "session_available_at",
]

CONTRACT_COLUMNS = [
    "session_date",
    "contract_id",
    "contract_key",
    "exchange",
    "segment",
    "instrument",
    "product_type",
    "underlying_kind",
    "underlying_symbol",
    "expiry_date",
    "strike",
    "strike_paise",
    "option_type",
    "option_side",
    "token",
    "trading_symbol",
    "in_session_file",
    "in_contract_master",
    "prtd_to_trad",
    "master_file_date",
    "session_file_format",
]

SPEC_COLUMNS = [
    "session_date",
    "contract_id",
    "contract_key",
    "exchange",
    "segment",
    "instrument",
    "product_type",
    "underlying_kind",
    "underlying_symbol",
    "underlying_id",
    "underlying_status",
    "underlying_basis",
    "underlying_isin",
    "expiry_date",
    "strike",
    "strike_paise",
    "option_type",
    "option_side",
    "exercise_style",
    "token",
    "trading_symbol",
    "units_per_contract",
    "lot_status",
    "lot_evidence",
    "value_per_price_unit",
    "multiplier_status",
    "multiplier_evidence",
    "currency",
    "quote_unit",
    "tick_size",
    "tick_paise",
    "tick_status",
    "settlement_method",
    "settlement_status",
    "delivery_status",
    "contract_start_date",
    "expiry_basis",
    "actual_expiry_date",
    "expiry_calendar_status",
    "expiry_rule_status",
    "expiry_rule_evidence",
    "expiry_conflict",
    "last_trading_date",
    "last_trading_time_local",
    "last_trading_status",
    "final_settlement_date",
    "final_settlement_status",
    "terms_basis",
    "master_file_date",
    "master_url",
    "master_sha256",
    "master_revision_id",
    "master_fetched_at",
    "master_available_at",
    "session_file_format",
    "session_url",
    "session_sha256",
    "session_revision_id",
    "session_fetched_at",
    "session_available_at",
    "evidence_version",
    "spec_status",
    "unresolved_fields",
]

AMENDMENT_COLUMNS = [
    "token",
    "relation",
    "field",
    "from_contract_id",
    "to_contract_id",
    "from_contract_key",
    "to_contract_key",
    "underlying_symbol",
    "before",
    "after",
    "last_session_before",
    "first_session_after",
    "effective_session",
    "boundary",
    "status",
    "detail",
    "evidence",
    "evidence_url",
    "evidence_sha256",
]

ALIAS_COLUMNS = [
    "contract_id",
    "contract_key",
    "alias_type",
    "alias",
    "first_observed_session",
    "last_observed_session",
    "sessions_observed",
]


class UnresolvedContractTermsError(ValueError):
    """A calculation needs a term that dated evidence doesn't prove; nothing is assumed."""


@dataclass(frozen=True)
class FoContract:
    """One NSE F&O contract as resolved for a session, with the evidence that saw it."""

    contract_id: str
    contract_key: str
    exchange: str
    segment: str
    instrument: str
    product_type: str
    underlying_kind: str
    underlying_symbol: str
    expiry_date: date
    strike: Decimal | None
    option_type: str | None
    option_side: str | None
    session_date: date
    token: int | None
    trading_symbol: str | None
    evidence: tuple[str, ...]


@dataclass
class FoContractCoverage:
    """What the lake could prove about contracts in a range; see docs/usage.md."""

    sessions: pd.DataFrame
    contracts: pd.DataFrame
    aliases: pd.DataFrame
    amendments: pd.DataFrame
    unresolved: pd.DataFrame
    limitations: list[str] = field(default_factory=list)


# ----- Observations -----


def merge_observations(
    session_date: date,
    session_rows: pd.DataFrame | None,
    master_rows: pd.DataFrame | None,
    session_meta: Mapping | None = None,
    master_meta: Mapping | None = None,
) -> pd.DataFrame:
    """One row per contract seen for `session_date` in its session file and/or prior master.

    The two files are joined on `contract_id`. The token and trading symbol come from the master
    (pre-session) when it has them; a token the two files disagree on sets `token_conflict`.
    """
    identity = [
        "contract_key",
        "instrument",
        "underlying_symbol",
        "expiry_date",
        "strike_paise",
        "option_type",
    ]
    session = master = None
    if session_rows is not None and not session_rows.empty:
        session = session_rows[
            ["contract_id", *identity, "token", "trading_symbol", "lot_size", "actual_expiry_date"]
        ].rename(
            columns={
                "token": "session_token",
                "trading_symbol": "session_trading_symbol",
                "lot_size": "session_lot",
            }
        )
        session = session.assign(in_session_file=True)
    if master_rows is not None and not master_rows.empty:
        master = master_rows[
            [
                "contract_id",
                *identity,
                "token",
                "trading_symbol",
                "lot_size",
                "min_lot",
                "tick_paise",
                "settlement_method",
                "exercise_style",
                "start_date",
                "prtd_to_trad",
                "underlying_token",
            ]
        ].rename(
            columns={
                "token": "master_token",
                "trading_symbol": "master_trading_symbol",
                "lot_size": "master_lot",
                "min_lot": "master_min_lot",
                "settlement_method": "settlement_code",
                "exercise_style": "exercise_code",
            }
        )
        master = master.assign(in_contract_master=True)
    if session is None and master is None:
        return pd.DataFrame(columns=OBSERVATION_COLUMNS)
    if session is None:
        frame = master
    elif master is None:
        frame = session
    else:
        frame = session.merge(master, on="contract_id", how="outer", suffixes=("", "_master"))
        for column in identity:
            frame[column] = frame[column].where(frame[column].notna(), frame[column + "_master"])
    for column in ("session_token", "master_token", "session_trading_symbol"):
        if column not in frame:
            frame[column] = None
    if "master_trading_symbol" not in frame:
        frame["master_trading_symbol"] = None
    session_token = frame["session_token"].astype("Int64")
    master_token = frame["master_token"].astype("Int64")
    frame["token"] = master_token.where(master_token.notna(), session_token)
    disagree = session_token.notna() & master_token.notna() & (session_token != master_token)
    # One token claimed by two contracts in one session (e.g. two different expiries).
    claimed = frame["token"].notna() & frame.duplicated("token", keep=False)
    frame["token_conflict"] = (disagree | claimed).fillna(False).astype(bool)
    frame["trading_symbol"] = frame["master_trading_symbol"].where(
        frame["master_trading_symbol"].notna(), frame["session_trading_symbol"]
    )
    frame = frame.assign(session_date=pd.Timestamp(session_date))
    for flag in ("in_session_file", "in_contract_master"):
        frame[flag] = frame[flag].fillna(False).astype(bool) if flag in frame else False
    for prefix, meta in (("session", session_meta or {}), ("master", master_meta or {})):
        for key in ("url", "sha256", "revision_id", "fetched_at", "available_at"):
            frame[f"{prefix}_{key}"] = meta.get(key)
    frame["session_file_format"] = (session_meta or {}).get("file_format")
    frame["master_file_date"] = (master_meta or {}).get("file_date")
    frame = frame.reindex(columns=OBSERVATION_COLUMNS)
    for column in (
        "strike_paise",
        "token",
        "session_token",
        "session_lot",
        "master_lot",
        "master_min_lot",
    ):
        frame[column] = frame[column].astype("Int64")
    for column in ("tick_paise", "prtd_to_trad", "underlying_token"):
        frame[column] = frame[column].astype("Int64")
    for column in ("expiry_date", "start_date", "actual_expiry_date"):
        frame[column] = pd.to_datetime(frame[column])
    return frame.sort_values(["underlying_symbol", "contract_key"], ignore_index=True)


def contracts_frame(observations: pd.DataFrame) -> pd.DataFrame:
    """The identity view of observations: one row per contract, stably sorted."""
    if observations.empty:
        return _empty_contracts()
    frame = observations.copy()
    frame["exchange"], frame["segment"] = "NSE", "FO"
    frame["product_type"] = frame["instrument"].map(PRODUCT_TYPES)
    frame["underlying_kind"] = frame["instrument"].map(lambda i: INSTRUMENTS[i][0])
    frame["strike"] = [strike_decimal(p) for p in frame["strike_paise"]]
    frame["option_side"] = frame["option_type"].map(_side)
    frame = frame.loc[:, CONTRACT_COLUMNS]
    return frame.sort_values(["session_date", "contract_key"], ignore_index=True)


def _empty_contracts() -> pd.DataFrame:
    frame = pd.DataFrame(columns=CONTRACT_COLUMNS)
    frame["session_date"] = pd.to_datetime(frame["session_date"])
    frame["expiry_date"] = pd.to_datetime(frame["expiry_date"])
    for column in ("strike_paise", "token", "prtd_to_trad"):
        frame[column] = frame[column].astype("Int64")
    for column in ("in_session_file", "in_contract_master"):
        frame[column] = frame[column].astype(bool)
    return frame


def _side(code) -> str | None:
    if code is None or pd.isna(code):
        return None
    return "call" if str(code).startswith("C") else "put"


# ----- Specifications -----


def build_specs(
    observations: pd.DataFrame,
    *,
    today: date,
    calendar: Mapping[date, Mapping] | None = None,
    known_at: pd.Timestamp | None = None,
    session_open: pd.Timestamp | None = None,
    underlyings: Mapping[str, tuple] | None = None,
) -> pd.DataFrame:
    """Terms applicable on each observation's session, with a status for every field.

    `calendar` maps India dates to FO calendar rows (already filtered by `known_at`). With
    `known_at`, the prior master counts as known only from `session_open` (NSE documents loading
    it before trading), the session file only from its lake commit, and circulars from the day
    after their date. `underlyings` maps a stock symbol to (underlying_id, status, isin).
    """
    if observations.empty:
        return _empty_specs()
    calendar = calendar or {}
    rows = [
        _spec(row, today, calendar, known_at, session_open, underlyings or {})
        for row in observations.to_dict("records")
    ]
    frame = pd.DataFrame(rows).reindex(columns=SPEC_COLUMNS)
    for column in ("strike_paise", "token", "units_per_contract", "tick_paise"):
        frame[column] = frame[column].astype("Int64")
    for column in (
        "session_date",
        "expiry_date",
        "actual_expiry_date",
        "contract_start_date",
        "last_trading_date",
        "final_settlement_date",
    ):
        frame[column] = pd.to_datetime(frame[column])
    frame["last_trading_time_local"] = pd.to_datetime(frame["last_trading_time_local"])
    if frame["last_trading_time_local"].dt.tz is None:
        frame["last_trading_time_local"] = frame["last_trading_time_local"].dt.tz_localize(
            INDIA_TIMEZONE
        )
    return frame.sort_values(["session_date", "contract_key"], ignore_index=True)


def _empty_specs() -> pd.DataFrame:
    frame = pd.DataFrame(columns=SPEC_COLUMNS)
    for column in ("strike_paise", "token", "units_per_contract", "tick_paise"):
        frame[column] = frame[column].astype("Int64")
    for column in (
        "session_date",
        "expiry_date",
        "actual_expiry_date",
        "contract_start_date",
        "last_trading_date",
        "final_settlement_date",
    ):
        frame[column] = pd.to_datetime(frame[column])
    frame["last_trading_time_local"] = pd.to_datetime(
        frame["last_trading_time_local"]
    ).dt.tz_localize(INDIA_TIMEZONE)
    return frame


def _known(circular: Circular, known_at) -> bool:
    if known_at is None:
        return True
    published = pd.Timestamp(circular.published + timedelta(days=1), tz=INDIA_TIMEZONE)
    return published <= known_at


def _value(value):
    return None if value is None or pd.isna(value) else value


def _spec(row, today, calendar, known_at, session_open, underlyings) -> dict:
    session = pd.Timestamp(row["session_date"]).date()
    expiry = pd.Timestamp(row["expiry_date"]).date()
    kind, product = INSTRUMENTS[row["instrument"]]
    symbol = row["underlying_symbol"]
    unresolved: list[str] = []
    master_known = bool(row["in_contract_master"]) and (
        known_at is None or (session_open is not None and session_open <= known_at)
    )
    session_known = bool(row["in_session_file"]) and (
        known_at is None
        or (
            row["session_available_at"] is not None
            and pd.notna(row["session_available_at"])
            and pd.Timestamp(row["session_available_at"]) <= known_at
        )
    )
    spec = {
        "session_date": session,
        "contract_id": row["contract_id"],
        "contract_key": row["contract_key"],
        "exchange": "NSE",
        "segment": "FO",
        "instrument": row["instrument"],
        "product_type": PRODUCT_TYPES[row["instrument"]],
        "underlying_kind": kind,
        "underlying_symbol": symbol,
        "expiry_date": expiry,
        "strike": strike_decimal(row["strike_paise"]),
        "strike_paise": _value(row["strike_paise"]),
        "option_type": _value(row["option_type"]),
        "option_side": _side(row["option_type"]),
        "token": _value(row["token"]),
        "trading_symbol": _value(row["trading_symbol"]),
        "currency": "INR",
        "quote_unit": "INR per index point" if kind == "index" else "INR per share",
        "evidence_version": FO_EVIDENCE_VERSION,
        "final_settlement_date": None,
        "final_settlement_status": "not_ingested",
        "actual_expiry_date": _value(row["actual_expiry_date"]) if session_known else None,
        "contract_start_date": _value(row["start_date"]) if master_known else None,
    }
    for prefix, known in (("master", master_known), ("session", session_known)):
        for key in ("url", "sha256", "revision_id", "fetched_at", "available_at"):
            spec[f"{prefix}_{key}"] = row[f"{prefix}_{key}"] if known else None
    spec["master_file_date"] = row["master_file_date"] if master_known else None
    spec["session_file_format"] = row["session_file_format"] if session_known else None
    if not master_known and not session_known:
        spec["terms_basis"] = "not_known_at" if known_at is not None else "no_evidence"
    else:
        spec["terms_basis"] = "pre_session_contract_master" if master_known else "session_file_only"
    if bool(row.get("token_conflict")):
        spec["token"] = None
        unresolved.append("token:conflicting_contracts_for_token")
    spec.update(_underlying(kind, symbol, underlyings))
    if spec["underlying_id"] is None:
        unresolved.append(f"underlying_id:{spec['underlying_status']}")

    # Market lot: units of the underlying per contract.
    master_lot = _value(row["master_lot"]) if master_known else None
    session_lot = _value(row["session_lot"]) if session_known else None
    lot, lot_status = None, None
    if master_lot is not None and session_lot is not None:
        if master_lot == session_lot:
            lot, lot_status = master_lot, "verified_master_and_session"
        else:
            lot_status = "conflict_master_vs_session"
    elif master_lot is not None:
        lot, lot_status = master_lot, "contract_master"
    elif session_lot is not None:
        lot, lot_status = session_lot, "session_file"
    elif session_known and row["session_file_format"] == "legacy":
        lot_status = "not_published_in_legacy_session_file"
    else:
        lot_status = _missing(known_at, row)
    if (
        master_known
        and row["master_min_lot"] is not None
        and pd.notna(row["master_min_lot"])
        and master_lot is not None
        and row["master_min_lot"] != master_lot
    ):
        lot, lot_status = None, "conflict_min_lot_vs_market_lot"
    lot_evidence = None
    if lot is not None:
        lot_evidence, conflict = _lot_evidence(row, symbol, kind, expiry, session, lot, known_at)
        if conflict:
            lot, lot_status = None, "conflict_with_reviewed_circular"
    spec.update(units_per_contract=lot, lot_status=lot_status, lot_evidence=lot_evidence)
    if lot is None:
        unresolved.append(f"units_per_contract:{lot_status}")

    # Value per quoted price unit (INR per index point or per share).
    known = [c for c, _ in VALUE_PER_PRICE_UNIT[kind] if _known(c, known_at)]
    # The rule holds from the first reviewed session until a reviewed circular changes it;
    # sessions after the review horizon say so instead of failing every current calculation.
    if (master_known or session_known) and session >= REVIEWED_FROM:
        if known:
            spec.update(
                value_per_price_unit=Decimal(1),
                multiplier_status=(
                    "reviewed_contract_value_rule"
                    if session <= REVIEWED_THROUGH
                    else "contract_value_rule_unreviewed_since_window"
                ),
                multiplier_evidence=known[0].ref,
            )
        else:
            spec.update(multiplier_status="not_known_at")
    else:
        spec.update(multiplier_status="outside_reviewed_window")
    if spec.get("value_per_price_unit") is None:
        spec["value_per_price_unit"] = None
        spec["multiplier_evidence"] = None
        unresolved.append(f"value_per_price_unit:{spec['multiplier_status']}")

    # Tick: the bid interval published in the prior master.
    tick = _value(row["tick_paise"]) if master_known else None
    spec.update(
        tick_paise=tick,
        tick_size=None if tick is None else Decimal(tick) / 100,
        tick_status="contract_master" if tick is not None else _master_missing(known_at, row),
    )
    if tick is None:
        unresolved.append(f"tick_size:{spec['tick_status']}")

    # Settlement method and delivery.
    code = _value(row["settlement_code"]) if master_known else None
    method = {"C": "cash", "P": "physical"}.get(code)
    if method is not None:
        status = "contract_master"
        if (kind == "index") != (method == "cash"):
            status = "contract_master_unexpected_for_product"
    elif code is not None:
        status = f"unrecognised_code_{code}"
    else:
        status = _master_missing(known_at, row)
    spec.update(settlement_method=method, settlement_status=status)
    spec["delivery_status"] = {
        "cash": "cash_settled",
        "physical": "physical_delivery_schedule_not_ingested",
    }.get(method, "unresolved")
    if method is None:
        unresolved.append(f"settlement_method:{status}")

    # Exercise style (options only).
    if product == "option":
        exercise = _value(row["exercise_code"]) if master_known else None
        code_style = str(row["option_type"])[1]
        style = {"E": "european", "A": "american"}.get(exercise or code_style)
        if exercise is not None and exercise != code_style:
            style = None
            unresolved.append("exercise_style:conflict_master_vs_option_code")
        spec["exercise_style"] = style
    else:
        spec["exercise_style"] = None

    spec.update(_expiry(row, kind, product, symbol, expiry, session, today, calendar, known_at))
    # Contradictory expiry evidence must never yield a confirmed last trading date.
    conflicts = []
    actual = spec["actual_expiry_date"]
    if actual is not None and pd.notna(actual) and pd.Timestamp(actual).date() != expiry:
        conflicts.append("actual_expiry_differs")
    if bool(row.get("token_conflict")):
        conflicts.append("token_claimed_by_another_contract")
    if spec["expiry_rule_status"] == "differs_from_reviewed_rule":
        conflicts.append("differs_from_reviewed_rule")
    if spec["expiry_calendar_status"] == "calendar_closed_conflict":
        conflicts.append("expiry_on_closed_day")
    if conflicts:
        spec.update(
            last_trading_date=None,
            last_trading_time_local=None,
            last_trading_status="expiry_evidence_conflict",
        )
        unresolved += [f"expiry_date:{reason}" for reason in conflicts]
    spec["expiry_conflict"] = ";".join(conflicts) or None
    if spec["last_trading_date"] is None:
        unresolved.append(f"last_trading:{spec['last_trading_status']}")
    unresolved.append("final_settlement_date:not_ingested")
    spec["expiry_basis"] = (
        "contract_master" if master_known else "session_file" if session_known else None
    )
    essential = ("units_per_contract", "value_per_price_unit", "tick_size", "settlement_method")
    missing = [name for name in essential if spec.get(name) is None]
    if spec["terms_basis"] in ("no_evidence", "not_known_at"):
        spec["spec_status"] = "unresolved"
    else:
        spec["spec_status"] = "partially_resolved" if missing or conflicts else "resolved"
    spec["unresolved_fields"] = ";".join(unresolved)
    return spec


def _missing(known_at, row) -> str:
    if known_at is not None and (row["in_contract_master"] or row["in_session_file"]):
        return "not_known_at"
    return "no_dated_evidence"


def _master_missing(known_at, row) -> str:
    if known_at is not None and row["in_contract_master"]:
        return "not_known_at"
    return "only_in_contract_master"


def _underlying(kind, symbol, underlyings) -> dict:
    if kind == "index":
        status = "reviewed_index_symbol" if symbol in INDEX_UNDERLYINGS else "unreviewed_index"
        return {
            "underlying_id": index_underlying_id(symbol),
            "underlying_status": status,
            "underlying_basis": "nse_fo_index_symbol",
            "underlying_isin": None,
        }
    found = underlyings.get(symbol)
    if found is None:
        return {
            "underlying_id": None,
            "underlying_status": "not_resolved",
            "underlying_basis": None,
            "underlying_isin": None,
        }
    underlying_id, status, isin = found
    return {
        "underlying_id": underlying_id,
        "underlying_status": status,
        "underlying_basis": "nse_cm_bhavcopy_same_session",
        "underlying_isin": isin,
    }


def resolve_stock_underlyings(cm_rows: pd.DataFrame | None, symbols, status_if_missing: str):
    """Map stock symbols to an ISIN-scoped security ID using that session's CM bhavcopy."""
    result = {}
    for symbol in symbols:
        if cm_rows is None:
            result[symbol] = (None, status_if_missing, None)
            continue
        rows = cm_rows[cm_rows["symbol"] == symbol]
        isins = sorted(set(rows["isin"].dropna()))
        if rows.empty:
            result[symbol] = (None, "symbol_not_in_cm_file", None)
        elif not isins:
            result[symbol] = (None, "isin_not_reported", None)
        elif len(isins) > 1:
            result[symbol] = (None, "multiple_isins_in_cm_file", None)
        else:
            try:
                result[symbol] = (security_id(isins[0]), "resolved", isins[0])
            except ValueError:
                result[symbol] = (None, "isin_invalid", isins[0])
    return result


def _lot_evidence(row, symbol, kind, expiry, session, lot, known_at):
    """(reviewed reference consistent with the lot, conflict?)."""
    start = row["start_date"] if row["in_contract_master"] else None
    start = None if start is None or pd.isna(start) else pd.Timestamp(start).date()
    if kind == "index":
        # Only the latest revision in force speaks: an older one's lot was superseded.
        in_force = [
            r for r in LOT_REVISIONS if r.underlying == symbol and session >= r.new_contracts_from
        ]
        if not in_force:
            return None, False
        revision = max(in_force, key=lambda r: r.new_contracts_from)
        expected = revision.expected_lot(expiry, start, session)
        if expected is None or not _known(revision.circular, known_at):
            return None, False
        return revision.circular.ref, expected != lot
    for adjustment in CONTRACT_ADJUSTMENTS:
        if adjustment.underlying != symbol or not _known(adjustment.circulars[0], known_at):
            continue
        if session >= adjustment.effective_session and lot == adjustment.new_lot:
            return adjustment.circulars[1].ref, False
    return None, False


def _expiry(row, kind, product, symbol, expiry, session, today, calendar, known_at) -> dict:
    result: dict = {}
    if expiry > today:
        result["expiry_calendar_status"] = "source_published_future"
    else:
        found = calendar.get(expiry)
        if found is None:
            result["expiry_calendar_status"] = "calendar_unavailable"
        else:
            result["expiry_calendar_status"] = {
                "open": "calendar_open_session",
                "closed": "calendar_closed_conflict",
            }.get(found["trading_status"], "calendar_unknown")
    rule_status, rule_evidence = "not_checked_options", None
    if product == "future":
        rule_status, rule_evidence = _rule_check(
            symbol, kind, expiry, session, today, calendar, known_at
        )
    result.update(expiry_rule_status=rule_status, expiry_rule_evidence=rule_evidence)
    found = calendar.get(expiry)
    if result["expiry_calendar_status"] != "calendar_open_session":
        status = {
            "source_published_future": "future_session_unconfirmed",
            "calendar_closed_conflict": "expiry_on_closed_day",
        }.get(result["expiry_calendar_status"], "expiry_session_unverified")
        result.update(last_trading_date=None, last_trading_time_local=None)
        result["last_trading_status"] = status
    elif expiry >= CLOSING_AUCTION_FROM:
        result.update(last_trading_date=expiry, last_trading_time_local=None)
        result["last_trading_status"] = "expiry_day_cutoff_unreviewed_closing_auction"
    else:
        close = found.get("close_local")
        result["last_trading_date"] = expiry
        if close is None or pd.isna(close):
            result["last_trading_time_local"] = None
            result["last_trading_status"] = "expiry_day_hours_unknown"
        else:
            result["last_trading_time_local"] = pd.Timestamp(close).tz_convert(INDIA_TIMEZONE)
            result["last_trading_status"] = "fo_close_on_expiry_day"
    return result


def _rule_check(symbol, kind, expiry, session, today, calendar, known_at):
    rule = expiry_day_rule(symbol, kind, expiry, session)
    if rule is None or not _known(rule.circular, known_at):
        return "no_reviewed_rule", None
    scheduled = _last_weekday(expiry.year, expiry.month, rule.weekday)
    if scheduled <= today:
        frame = pd.DataFrame(
            [
                dict(row, session_date=pd.Timestamp(day), segment="FO")
                for day, row in calendar.items()
                if scheduled - timedelta(days=14) <= day <= scheduled
            ]
        )
        try:
            expected = adjust_expiry(
                frame, symbol, scheduled, notices=EXPIRY_NOTICES, known_at=known_at
            ).effective
            basis = "fo_calendar"
        except (SessionUnknownError, KeyError):
            return "rule_holiday_unknown", rule.circular.ref
    else:
        holidays = next(
            (a.days for a in ANNUAL_LISTS if a.year == scheduled.year and a.segment == "FO"),
            None,
        )
        if holidays is None:
            return "rule_holiday_unknown", rule.circular.ref
        expected = scheduled
        while expected in holidays or expected.weekday() >= 5:
            expected -= timedelta(days=1)
        basis = "published_annual_holiday_list"
    status = "matches_reviewed_rule" if expected == expiry else "differs_from_reviewed_rule"
    return status, f"{rule.circular.ref} (last {_DAYS[rule.weekday]}; {basis})"


_DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def _last_weekday(year: int, month: int, weekday: int) -> date:
    last = (date(year + month // 12, month % 12 + 1, 1)) - timedelta(days=1)
    return last - timedelta(days=(last.weekday() - weekday) % 7)


# ----- Aliases and amendments -----


def alias_intervals(observations: pd.DataFrame) -> pd.DataFrame:
    """Dated token and trading-symbol aliases: first/last session each was observed per contract."""
    if observations.empty:
        return pd.DataFrame(columns=ALIAS_COLUMNS)
    frames = []
    for alias_type, column in (("token", "token"), ("trading_symbol", "trading_symbol")):
        rows = observations.dropna(subset=[column])
        if rows.empty:
            continue
        grouped = rows.groupby(["contract_id", "contract_key", column], as_index=False).agg(
            first_observed_session=("session_date", "min"),
            last_observed_session=("session_date", "max"),
            sessions_observed=("session_date", "nunique"),
        )
        grouped["alias_type"] = alias_type
        grouped["alias"] = grouped.pop(column).astype(str)
        frames.append(grouped)
    if not frames:
        return pd.DataFrame(columns=ALIAS_COLUMNS)
    frame = pd.concat(frames, ignore_index=True).loc[:, ALIAS_COLUMNS]
    return frame.sort_values(
        ["contract_key", "alias_type", "first_observed_session", "alias"], ignore_index=True
    )


def _lot_of(row):
    for column in ("master_lot", "session_lot"):
        value = row[column]
        if value is not None and pd.notna(value):
            return int(value)
    return None


def find_amendments(
    observations: pd.DataFrame, previous_session, closed_day=None, expiry_conflicts=None
) -> pd.DataFrame:
    """Term changes of one token between consecutive observed sessions, with reviewed evidence.

    `previous_session(day)` returns the previous FO session per the calendar, or None if unknown;
    a change is `exact` only when the two observations are consecutive sessions.
    `closed_day(day)` returns True/False for a closed/open FO day, or None if unknown; an expiry
    change is `reviewed` only if the new date is the circular's weekday, or that weekday moved
    back over days proven closed, and the new date is not itself closed, a future's expiry stays
    in its month, and `expiry_conflicts` (from `build_specs`, keyed by contract ID and session)
    has no conflict for the new contract. Otherwise it is `contradicts_reviewed_circular`, with
    the reason in `detail`, so the report never accepts a date the specifications reject. A token that
    reappears on a different contract is an identity amendment only if the old contract had not
    expired, the underlying and instrument are unchanged and only the expiry or strike moved;
    otherwise it is a reuse and nothing is linked.
    """
    if observations.empty:
        return pd.DataFrame(columns=AMENDMENT_COLUMNS)
    frame = observations.dropna(subset=["token"]).sort_values(
        ["token", "session_date"], kind="stable"
    )
    records = frame.to_dict("records")
    rows = []
    for before, after in zip(records, records[1:], strict=False):
        token = before["token"]
        if after["token"] != token:
            continue
        first = pd.Timestamp(before["session_date"]).date()
        second = pd.Timestamp(after["session_date"]).date()
        if first == second:
            continue  # Two contracts claim one token in a session: a conflict, not a change.
        boundary = "exact" if previous_session(second) == first else "bracketed"
        base = {
            "token": int(token),
            "from_contract_id": before["contract_id"],
            "to_contract_id": after["contract_id"],
            "from_contract_key": before["contract_key"],
            "to_contract_key": after["contract_key"],
            "underlying_symbol": after["underlying_symbol"],
            "last_session_before": first,
            "first_session_after": second,
            "effective_session": second if boundary == "exact" else None,
            "boundary": boundary,
        }
        if before["contract_id"] == after["contract_id"]:
            rows += _term_changes(base, before, after)
            continue
        expiry = pd.Timestamp(before["expiry_date"]).date()
        same_family = (
            before["underlying_symbol"] == after["underlying_symbol"]
            and before["instrument"] == after["instrument"]
            and _same(before["option_type"], after["option_type"])
        )
        if expiry <= first or not same_family:
            continue  # The old contract expired (or it's another product): a token reuse.
        change = _identity_change(
            base, before, after, closed_day or (lambda day: None), expiry_conflicts or {}
        )
        rows.append(change)
        terms = _term_changes(dict(base, relation=change["relation"]), before, after)
        rows += [dict(row, relation=change["relation"]) for row in terms]
    if not rows:
        return pd.DataFrame(columns=AMENDMENT_COLUMNS)
    result = pd.DataFrame(rows).reindex(columns=AMENDMENT_COLUMNS)
    for column in ("last_session_before", "first_session_after", "effective_session"):
        result[column] = pd.to_datetime(result[column])
    return result.sort_values(
        ["first_session_after", "underlying_symbol", "token", "field"], ignore_index=True
    )


def _same(a, b) -> bool:
    return (pd.isna(a) and pd.isna(b)) or a == b


def _term_changes(base, before, after) -> list[dict]:
    rows = []
    kind = INSTRUMENTS[after["instrument"]][0]
    first, second = base["last_session_before"], base["first_session_after"]
    changes = {
        "units_per_contract": (_lot_of(before), _lot_of(after)),
        "tick_paise": (_value(before["tick_paise"]), _value(after["tick_paise"])),
        "settlement_method": (_value(before["settlement_code"]), _value(after["settlement_code"])),
    }
    for name, (old, new) in changes.items():
        if old is None or new is None or old == new:
            continue
        circular, excerpt = None, None
        if name == "units_per_contract":
            circular = _lot_change_evidence(after, kind, int(old), int(new), first, second)
        rows.append(
            dict(
                base,
                relation="same_contract",
                field=name,
                before=str(old),
                after=str(new),
                status="reviewed" if circular else "unexplained",
                evidence=circular.ref if circular else excerpt,
                evidence_url=circular.url if circular else None,
                evidence_sha256=circular.sha256 if circular else None,
            )
        )
    return rows


def _lot_change_evidence(row, kind, old, new, first, second) -> Circular | None:
    symbol = row["underlying_symbol"]
    if kind == "index":
        for revision in LOT_REVISIONS:
            if (
                revision.underlying == symbol
                and (revision.old_lot, revision.new_lot) == (old, new)
                and revision.existing_from_eod is not None
                and first <= revision.existing_from_eod < second
            ):
                return revision.circular
        return None
    for adjustment in CONTRACT_ADJUSTMENTS:
        if (
            adjustment.underlying == symbol
            and (adjustment.old_lot, adjustment.new_lot) == (old, new)
            and first < adjustment.effective_session <= second
        ):
            return adjustment.circulars[1]
    return None


def _on_revised_weekday(revision, new_expiry: date, closed_day) -> bool:
    """The new expiry is the revision's weekday, or that weekday moved back over closed days."""
    gap = (revision.new_weekday - new_expiry.weekday()) % 7
    return all(closed_day(new_expiry + timedelta(days=n)) is True for n in range(1, gap + 1))


def _identity_change(base, before, after, closed_day, expiry_conflicts) -> dict:
    kind = INSTRUMENTS[after["instrument"]][0]
    symbol = after["underlying_symbol"]
    first, second = base["last_session_before"], base["first_session_after"]
    old_expiry = pd.Timestamp(before["expiry_date"]).date()
    new_expiry = pd.Timestamp(after["expiry_date"]).date()
    old_strike, new_strike = _value(before["strike_paise"]), _value(after["strike_paise"])
    circular, relation, status, detail = None, "token_reassigned", "unexplained", None
    if old_expiry != new_expiry and old_strike == new_strike:
        relation = "expiry_revised"
        contradicted = None
        for revision in EXPIRY_REVISIONS:
            if not in_scope(revision, symbol, kind) or not first <= revision.eod < second:
                continue
            if revision.expiries_after is not None and old_expiry <= revision.expiries_after:
                continue
            if abs((old_expiry - new_expiry).days) > 7:
                continue
            if not _on_revised_weekday(revision, new_expiry, closed_day):
                contradicted = contradicted or revision.circular
                continue
            if revision.status == "deferred":
                status = "matches_deferred_circular_only"
                continue
            circular, status = revision.circular, "reviewed"
            break
        if circular is None and status == "unexplained" and contradicted is not None:
            # Name the circular the change disagrees with; it is evidence, not an explanation.
            circular, status = contradicted, "contradicts_reviewed_circular"
            detail = "new expiry is not the circular's weekday"
        if status in ("reviewed", "matches_deferred_circular_only"):
            future = INSTRUMENTS[after["instrument"]][1] == "future"
            spec_conflict = expiry_conflicts.get(
                (after["contract_id"], pd.Timestamp(after["session_date"]))
            )
            if closed_day(new_expiry) is True:
                detail = "new expiry is a closed FO day"
            elif future and (new_expiry.year, new_expiry.month) != (
                old_expiry.year,
                old_expiry.month,
            ):
                detail = "moves a monthly future into another month"
            elif spec_conflict:
                detail = f"new contract's expiry evidence conflicts: {spec_conflict}"
            if detail is not None:
                status = "contradicts_reviewed_circular"
    elif old_expiry == new_expiry and old_strike is not None and old_strike != new_strike:
        relation = "strike_adjusted"
        for adjustment in CONTRACT_ADJUSTMENTS:
            tick = _value(after["tick_paise"]) or 5
            if (
                adjustment.underlying == symbol
                and first < adjustment.effective_session <= second
                and abs(int(old_strike) / adjustment.strike_divisor - int(new_strike)) <= tick
            ):
                circular, status = adjustment.circulars[1], "reviewed"
                break
    return dict(
        base,
        relation=relation,
        field="identity",
        before=before["contract_key"],
        after=after["contract_key"],
        status=status,
        detail=detail,
        evidence=circular.ref if circular else None,
        evidence_url=circular.url if circular else None,
        evidence_sha256=circular.sha256 if circular else None,
    )


# ----- Calculations -----


def _decimal(value, name: str) -> Decimal:
    if isinstance(value, bool):
        raise ValueError(f"{name} can't be a boolean")
    try:
        # float() first: numpy 2 writes repr(np.float64(1.5)) as "np.float64(1.5)".
        number = Decimal(repr(float(value)) if isinstance(value, float) else str(value))
    except InvalidOperation:
        raise ValueError(f"{name} must be a number, not {value!r}") from None
    if not number.is_finite():
        raise ValueError(f"{name} must be finite, not {value!r}")
    return number


def _spec_row(spec) -> Mapping:
    if isinstance(spec, pd.DataFrame):
        if len(spec) != 1:
            raise ValueError("Pass one specification row, not a frame of several")
        return spec.iloc[0]
    if not isinstance(spec, Mapping | pd.Series):
        raise TypeError("spec must be a row from get_fo_contract_specs")
    return spec


def _units(spec) -> tuple[Decimal, Decimal]:
    lot, value = spec.get("units_per_contract"), spec.get("value_per_price_unit")
    if spec.get("lot_status") not in RESOLVED_LOT or lot is None or pd.isna(lot):
        raise UnresolvedContractTermsError(
            f"{spec.get('contract_key')}: units per contract unresolved "
            f"({spec.get('lot_status')}); no default lot is used"
        )
    if spec.get("multiplier_status") not in RESOLVED_MULTIPLIER or value is None:
        raise UnresolvedContractTermsError(
            f"{spec.get('contract_key')}: value per price unit unresolved "
            f"({spec.get('multiplier_status')}); no default multiplier is used"
        )
    return Decimal(int(lot)), Decimal(value)


def _whole(value, name: str) -> Decimal:
    """A signed whole number, including NumPy integers from a DataFrame; never a bool."""
    if isinstance(value, bool) or not isinstance(value, numbers.Integral):
        raise ValueError(f"{name} must be a whole number, not {value!r}")
    return Decimal(int(value))


def _contracts(contracts) -> Decimal:
    return _whole(contracts, "contracts")


def _positive_price(value, name: str, *, allow_zero: bool) -> Decimal:
    number = _decimal(value, name)
    if number < 0 or (number == 0 and not allow_zero):
        raise ValueError(f"{name} must be {'non-negative' if allow_zero else 'positive'}")
    return number


def fo_notional(spec, price, contracts: int = 1) -> Decimal:
    """Futures notional in INR: price x value per price unit x units per contract x contracts.

    `contracts` is signed (negative for a short position) and the result carries its sign;
    `price` must be positive.
    """
    spec = _spec_row(spec)
    if spec.get("instrument") not in ("FUTIDX", "FUTSTK"):
        raise ValueError("fo_notional is for futures; use fo_premium_value for options")
    units, value = _units(spec)
    return _positive_price(price, "price", allow_zero=False) * value * units * _contracts(contracts)


def fo_premium_value(spec, premium, contracts: int = 1) -> Decimal:
    """Option premium cash value in INR. Not delta-adjusted exposure to the underlying.

    `contracts` is signed (negative for written options); `premium` must not be negative.
    """
    spec = _spec_row(spec)
    if spec.get("instrument") not in ("OPTIDX", "OPTSTK"):
        raise ValueError("fo_premium_value is for options; use fo_notional for futures")
    units, value = _units(spec)
    premium = _positive_price(premium, "premium", allow_zero=True)
    return premium * value * units * _contracts(contracts)


def fo_tick_value(spec, contracts: int = 1, ticks: int = 1) -> Decimal:
    """INR value of `ticks` minimum price moves: tick x value per price unit x units x contracts.

    `contracts` and `ticks` are signed, so a short position or a down move gives a negative value.
    """
    spec = _spec_row(spec)
    units, value = _units(spec)
    tick = spec.get("tick_size")
    if spec.get("tick_status") != "contract_master" or tick is None or pd.isna(tick):
        raise UnresolvedContractTermsError(
            f"{spec.get('contract_key')}: tick size unresolved ({spec.get('tick_status')})"
        )
    return Decimal(tick) * value * units * _contracts(contracts) * _whole(ticks, "ticks")


def requires_delivery(spec) -> bool:
    """True if holding through expiry leads to physical delivery; raises when unproven.

    Never says a position is safe to carry: unresolved settlement raises, and physical delivery
    returns True even though the delivery schedule and cutoffs are not ingested.
    """
    spec = _spec_row(spec)
    method = spec.get("settlement_method")
    if method == "cash":
        return False
    if method == "physical":
        return True
    raise UnresolvedContractTermsError(
        f"{spec.get('contract_key')}: settlement method unresolved "
        f"({spec.get('settlement_status')}); can't say whether expiry leads to delivery"
    )


def previous_open_session(calendar: Mapping[date, Mapping], day: date, lookback: int = 10):
    """The last FO session strictly before `day`: (date, None), or (None, reason)."""
    for offset in range(1, lookback + 1):
        when = day - timedelta(days=offset)
        row = calendar.get(when)
        if row is None:
            return None, "calendar_unavailable"
        status = row["trading_status"]
        if status == "open":
            return when, None
        if status != "closed":
            return None, "previous_session_unknown"
    return None, "no_session_in_lookback"


def session_open(calendar: Mapping[date, Mapping], day: date) -> pd.Timestamp | None:
    row = calendar.get(day)
    if row is None or row["trading_status"] != "open" or pd.isna(row.get("open_utc")):
        return None
    return pd.Timestamp(row["open_utc"])


def to_moment(value: str | datetime | None) -> pd.Timestamp | None:
    if value is None:
        return None
    moment = pd.Timestamp(value)
    if moment.tzinfo is None:
        raise ValueError("known_at must be timezone-aware")
    return moment.tz_convert("UTC")
