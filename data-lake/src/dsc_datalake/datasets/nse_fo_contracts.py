"""NSE equity-derivative (F&O) contract evidence and the contract identity model.

Two whole-market files are stored, each fetched once per date and shared by every contract:

- `nse_fo_contract_master`: NSE's end-of-day contract master `NSE_FO_contract_DDMMYYYY`. The file
  for date D is generated after D's session and applies to trading in the next session. It is the
  only dated source of tick size, settlement method, exercise style and contract start date.
- `nse_fo_session_contracts`: the F&O bhavcopy for one session (legacy or UDiFF): identity
  columns plus NSE's raw daily prices, settlement price, volume, turnover and open interest
  (version 2, DSC-33). UDiFF files also give the token and the market lot that session. Values
  are stored as published; `nse_fo_prices` turns them into labelled bars on read.

Contract identity is derived from exchange-published terms only:

    NSE:FO:<IDX|STK>:<underlying symbol>:<FUT|OPT>:<expiry>[:<strike>:<CE|PE>]

`contract_id` is a UUID5 of that key. Lot, tick and token changes never change it; an expiry or
strike change (re-dating, corporate-action adjustment) gives a new ID, linked to the old one by
evidence rather than merged. Strikes are exact paise integers, written with two decimals.
"""

from __future__ import annotations

import re
import uuid
from datetime import date
from decimal import Decimal, InvalidOperation

import numpy as np
import pandas as pd
import pyarrow as pa

from dsc_datalake.checks import Problem
from dsc_datalake.dataset import CacheMode, Dataset

NSE_FO_CONTRACT_MASTER = "nse_fo_contract_master"
NSE_FO_SESSION_CONTRACTS = "nse_fo_session_contracts"
NSE_FO_CONTRACTS = "nse_fo_contracts"
"""Name of the read-only query layer (coverage pins, catalogue); it stores nothing itself."""

FO_NAMESPACE = uuid.UUID("5d2b8f61-3c1e-4c55-9a4e-2f6e3f0b9d17")
"""Fixed so contract and index IDs are the same on every machine and in every process."""
IDENTITY_VERSION = "1"

INSTRUMENTS = {
    "FUTIDX": ("index", "future"),
    "FUTSTK": ("stock", "future"),
    "OPTIDX": ("index", "option"),
    "OPTSTK": ("stock", "option"),
}
PRODUCT_TYPES = {
    "FUTIDX": "index_future",
    "FUTSTK": "stock_future",
    "OPTIDX": "index_option",
    "OPTSTK": "stock_option",
}
OPTION_TYPES = ("CE", "PE", "CA", "PA")
"""As published: E = European, A = American (older legacy stock options). Part of the key."""
SYMBOL = re.compile(r"^[A-Z0-9][A-Z0-9&\-]*$")
FO_CONTRACT_ID = re.compile(r"^fo_[0-9a-f]{32}$")
FO_CONTRACT_KEY = re.compile(
    r"^NSE:FO:(IDX|STK):[A-Z0-9][A-Z0-9&\-]*:"
    r"(FUT:\d{4}-\d{2}-\d{2}|OPT:\d{4}-\d{2}-\d{2}:\d+\.\d{2}:(CE|PE|CA|PA))$"
)
HEX64 = r"[0-9a-f]{64}"


def clean_symbol(value: str) -> str:
    symbol = str(value).strip().upper()
    if not SYMBOL.fullmatch(symbol):
        raise ValueError(f"Invalid NSE F&O underlying symbol {value!r}")
    return symbol


def strike_paise(value) -> int:
    """An exact strike in paise from text, int or Decimal. Floats go through their shortest repr.

    Raises ValueError for non-finite, non-positive or sub-paise values, so 0.1 + 0.2 style binary
    noise can never become a different contract.
    """
    if isinstance(value, bool):
        raise ValueError("A strike can't be a boolean")
    text = repr(value) if isinstance(value, float) else str(value).strip()
    try:
        number = Decimal(text)
    except InvalidOperation:
        raise ValueError(f"Invalid strike {value!r}") from None
    if not number.is_finite() or number <= 0:
        raise ValueError(f"Strike must be a positive finite number, not {value!r}")
    paise = number * 100
    if paise != paise.to_integral_value():
        raise ValueError(f"Strike {value!r} is not a whole number of paise")
    return int(paise)


def strike_text(paise: int) -> str:
    return f"{paise // 100}.{paise % 100:02d}"


def strike_decimal(paise) -> Decimal | None:
    return None if paise is None or pd.isna(paise) else Decimal(strike_text(int(paise)))


def contract_key(
    instrument: str,
    underlying_symbol: str,
    expiry: date,
    strike: int | None = None,
    option_type: str | None = None,
) -> str:
    """The canonical, human-readable contract key; `strike` is in paise."""
    if instrument not in INSTRUMENTS:
        raise ValueError(f"Unknown NSE F&O instrument {instrument!r}")
    kind, product = INSTRUMENTS[instrument]
    symbol = clean_symbol(underlying_symbol)
    expiry = pd.Timestamp(expiry).date()
    key = f"NSE:FO:{'IDX' if kind == 'index' else 'STK'}:{symbol}:"
    if product == "future":
        if strike is not None or option_type is not None:
            raise ValueError("Futures have no strike or option side")
        return key + f"FUT:{expiry.isoformat()}"
    if option_type not in OPTION_TYPES:
        raise ValueError(f"Options need option_type {OPTION_TYPES}, not {option_type!r}")
    if strike is None or int(strike) != strike or strike <= 0:
        raise ValueError("Options need a positive strike in whole paise")
    return key + f"OPT:{expiry.isoformat()}:{strike_text(int(strike))}:{option_type}"


def contract_id(key: str) -> str:
    return "fo_" + uuid.uuid5(FO_NAMESPACE, f"contract:v{IDENTITY_VERSION}:{key}").hex


def index_underlying_id(symbol: str) -> str:
    """ID in the explicit NSE F&O index-symbol namespace; never an equity ISIN."""
    return "idx_" + uuid.uuid5(FO_NAMESPACE, "nse_fo_index_symbol:" + clean_symbol(symbol)).hex


def identity_columns(frame: pd.DataFrame) -> pd.DataFrame:
    """Add `contract_key` and `contract_id` from instrument, symbol, expiry, strike and side."""
    columns = ["instrument", "underlying_symbol", "expiry_date", "strike_paise", "option_type"]
    keys = [_key(*values) for values in frame[columns].itertuples(index=False)]
    frame = frame.copy()
    frame["contract_key"] = keys
    frame["contract_id"] = [contract_id(k) for k in keys]
    return frame


def _identity_problems(frame: pd.DataFrame) -> pd.Series:
    bad = ~frame["instrument"].isin(list(INSTRUMENTS))
    option = frame["instrument"].isin(["OPTIDX", "OPTSTK"])
    has_strike = frame["strike_paise"].notna()
    bad |= option & ~(has_strike & frame["option_type"].isin(OPTION_TYPES))
    bad |= ~option & (has_strike | frame["option_type"].notna())
    bad |= has_strike & ~(frame["strike_paise"].astype("Float64") > 0).fillna(False)
    bad |= frame["expiry_date"].isna()
    bad |= ~frame["underlying_symbol"].astype("string").str.fullmatch(SYMBOL.pattern).fillna(False)
    for column in ("evidence_url", "file_format"):
        if column in frame:
            bad |= frame[column].astype("string").str.strip().eq("").fillna(True)
    bad |= ~frame["evidence_sha256"].astype("string").str.fullmatch(HEX64).fillna(False)
    columns = ["instrument", "underlying_symbol", "expiry_date", "strike_paise", "option_type"]
    mismatched = []
    for values, stored in zip(
        frame[columns].itertuples(index=False), frame["contract_id"], strict=True
    ):
        try:
            mismatched.append(contract_id(_key(*values)) != stored)
        except (ValueError, TypeError):
            mismatched.append(True)
    return bad | pd.Series(mismatched, index=frame.index, dtype=bool)


def _key(instrument, symbol, expiry, strike, option_type) -> str:
    return contract_key(
        instrument,
        symbol,
        expiry,
        None if pd.isna(strike) else int(strike),
        None if pd.isna(option_type) else option_type,
    )


def check_contract_master(frame: pd.DataFrame) -> list[Problem]:
    """Reject impossible contract terms; warn about values that can be real but need a look.

    Errors: unknown instrument, missing/invalid identity or lineage, a contract ID that doesn't
    match its terms, two tokens for one contract, non-positive lot or tick. Warnings: MinLot
    differing from the market lot, an expiry on or before the file date (the file normally
    lists only contracts still trading next session) and unrecognised settlement codes.
    """
    if frame.empty:
        return []
    bad = _identity_problems(frame)
    for column in ("lot_size", "tick_paise", "token"):
        bad |= ~(frame[column].astype("Float64") > 0).fillna(False)
    bad |= frame.duplicated(["file_date", "contract_id"], keep=False)
    problems = (
        [Problem("invalid or conflicting contract-master rows", True, frame[bad])]
        if bad.any()
        else []
    )
    odd = frame["min_lot"].ne(frame["lot_size"]).fillna(True)
    if odd.any():
        problems.append(Problem("MinLot differs from the market lot", False, frame[odd]))
    file_day = pd.to_datetime(frame["file_date"])
    stale = pd.to_datetime(frame["expiry_date"]) <= file_day
    if stale.any():
        problems.append(Problem("expiry on or before the file date", False, frame[stale]))
    unknown = ~frame["settlement_method"].isin(["C", "P"])
    if unknown.any():
        problems.append(Problem("unrecognised settlement method code", False, frame[unknown]))
    return problems


def check_session_contracts(frame: pd.DataFrame) -> list[Problem]:
    """Reject invalid identity rows, a session other than the file's, and non-positive lots."""
    if frame.empty:
        return []
    bad = _identity_problems(frame)
    bad |= pd.to_datetime(frame["trade_date"]) != pd.to_datetime(frame["session"])
    lot = frame["lot_size"].astype("Float64")
    bad |= lot.notna() & ~(lot > 0).fillna(False)
    return [Problem("invalid F&O session contract rows", True, frame[bad])] if bad.any() else []


PRICES = ["open", "high", "low", "close", "last", "prev_close", "underlying_price"]
PRICES += ["settlement_price", "turnover"]
COUNTS = ["volume", "trades", "open_interest"]


def effective_expiry_dates(frame: pd.DataFrame) -> pd.Series:
    """The session file's actual expiry when published, otherwise its stated expiry."""
    return pd.to_datetime(frame["actual_expiry_date"]).fillna(pd.to_datetime(frame["expiry_date"]))


def expiry_session(frame: pd.DataFrame) -> pd.Series:
    """True for rows whose session is the contract's own expiry (actual expiry when given)."""
    return effective_expiry_dates(frame).eq(pd.to_datetime(frame["session"])).fillna(False)


def check_session_prices(frame: pd.DataFrame) -> list[Problem]:
    """Reject prices or counts that can't be real; warn about ones that can but need a look.

    Errors (the whole session is rejected): a negative or infinite price, turnover or count, or a
    positive high below the low. `change_in_oi` may be negative. Warnings: a non-positive close,
    an open or close outside the day's range on a fully priced row, and a zero futures
    settlement. These are NSE conventions, not problems: untraded rows (zero open, high and low
    with the previous close carried forward), a zero option settlement (deep out of the money)
    and expiring options whose settlement field is 0 or the underlying's price. Stored values
    are never rewritten.
    """
    if frame.empty:
        return []
    numbers = frame[PRICES + COUNTS].astype(float)
    impossible = (numbers < 0).any(axis=1) | np.isinf(numbers).any(axis=1)
    impossible |= np.isinf(frame["change_in_oi"].astype(float))
    impossible |= (frame["low"] > 0) & (frame["high"] < frame["low"])
    impossible = impossible.fillna(False).astype(bool)
    problems = []
    if impossible.any():
        problems.append(
            Problem(
                "negative or infinite F&O price or count, or high below low",
                True,
                frame[impossible],
            )
        )
    odd = ~(frame["close"] > 0)
    if odd.any():
        problems.append(Problem("non-positive close", False, frame[odd]))
    priced = (frame[["open", "high", "low", "close"]] > 0).all(axis=1)
    allowance = 1e-6 * frame["high"].abs()
    outside = priced & (
        (frame[["open", "close"]].max(axis=1) > frame["high"] + allowance)
        | (frame[["open", "close"]].min(axis=1) < frame["low"] - allowance)
    )
    if outside.any():
        problems.append(
            Problem("open or close outside the day's high-low range", False, frame[outside])
        )
    zero = frame["settlement_price"].eq(0).fillna(False)
    future = frame["instrument"].isin(["FUTIDX", "FUTSTK"])
    if (zero & future).any():
        problems.append(Problem("zero futures settlement", False, frame[zero & future]))
    return problems


def clean_file_date_key(key: dict[str, str]) -> dict[str, str]:
    return {"file_date": date.fromisoformat(key["file_date"].strip()[:10]).isoformat()}


def clean_session_key(key: dict[str, str]) -> dict[str, str]:
    return {"session": date.fromisoformat(key["session"].strip()[:10]).isoformat()}


_IDENTITY = [
    ("contract_id", pa.string()),
    ("contract_key", pa.string()),
    ("instrument", pa.string()),
    ("underlying_symbol", pa.string()),
    ("expiry_date", pa.date32()),
    ("strike_paise", pa.int64()),
    ("option_type", pa.string()),
]

nse_fo_contract_master = Dataset(
    name=NSE_FO_CONTRACT_MASTER,
    description=(
        "NSE F&O end-of-day contract master for one file date (applies to the next session): "
        "token, market lot, tick, settlement method, exercise style and start date per contract."
    ),
    columns=pa.schema(
        [
            ("file_date", pa.string()),
            *_IDENTITY,
            ("token", pa.int64()),
            ("underlying_token", pa.int64()),
            ("trading_symbol", pa.string()),
            ("expiry_seconds", pa.int64()),
            ("lot_size", pa.int64()),
            ("min_lot", pa.int64()),
            ("tick_paise", pa.int64()),
            ("settlement_method", pa.string()),
            ("exercise_style", pa.string()),
            ("start_date", pa.date32()),
            ("prtd_to_trad", pa.int64()),
            # Raw PrtdToTrad code, meaning unverified: in sampled files contracts that appeared
            # in the next session's bhavcopy had 0 and most master-only contracts had 1.
            ("original_expiry_seconds", pa.int64()),
            ("evidence_url", pa.string()),
            ("evidence_sha256", pa.string()),
        ]
    ),
    key_columns=["file_date"],
    unique_columns=["file_date", "token"],
    cache_mode=CacheMode.SNAPSHOT,
    clean_key=clean_file_date_key,
    checks=[check_contract_master],
)

nse_fo_session_contracts = Dataset(
    name=NSE_FO_SESSION_CONTRACTS,
    description=(
        "Contracts listed in one NSE F&O bhavcopy session (legacy or UDiFF) with NSE's raw "
        "daily prices, settlement price, volume, turnover and open interest; UDiFF adds token, "
        "trading symbol, actual expiry and that session's market lot."
    ),
    columns=pa.schema(
        [
            ("session", pa.string()),
            ("trade_date", pa.date32()),
            *_IDENTITY,
            ("actual_expiry_date", pa.date32()),
            ("token", pa.int64()),
            ("trading_symbol", pa.string()),
            ("lot_size", pa.int64()),
            # Prices and counts exactly as NSE wrote them (blank is null); units differ by
            # file_format and are normalised only when bars are built (nse_fo_prices.FO_UNITS).
            ("open", pa.float64()),
            ("high", pa.float64()),
            ("low", pa.float64()),
            ("close", pa.float64()),
            ("last", pa.float64()),
            ("prev_close", pa.float64()),
            ("underlying_price", pa.float64()),
            ("settlement_price", pa.float64()),
            ("turnover", pa.float64()),
            ("volume", pa.int64()),
            ("trades", pa.int64()),
            ("open_interest", pa.int64()),
            ("change_in_oi", pa.int64()),
            ("file_format", pa.string()),
            ("evidence_url", pa.string()),
            ("evidence_sha256", pa.string()),
        ]
    ),
    key_columns=["session"],
    unique_columns=["session", "contract_id"],
    cache_mode=CacheMode.SNAPSHOT,
    version=2,
    clean_key=clean_session_key,
    checks=[check_session_contracts, check_session_prices],
)
