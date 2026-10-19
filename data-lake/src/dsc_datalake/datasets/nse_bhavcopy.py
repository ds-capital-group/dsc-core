"""NSE capital-market bhavcopy: the exchange's raw end-of-day prices for one session.

One item per session date, shared by every instrument. Prices are exactly as NSE published
them: never adjusted for later splits, bonuses or dividends. On an ex-date, `prev_close` is
the raw close of the security's previous session, which is the reference price a dividend
factor needs. `isin` is the ISIN NSE reported on that date (null in early legacy files).
"""

from __future__ import annotations

from datetime import date

import numpy as np
import pandas as pd
import pyarrow as pa

from dsc_datalake.checks import Problem
from dsc_datalake.dataset import CacheMode, Dataset

NSE_CM_BHAVCOPY = "nse_cm_bhavcopy"
HEX64 = r"[0-9a-f]{64}"


def clean_session_key(key: dict[str, str]) -> dict[str, str]:
    return {"session": date.fromisoformat(key["session"].strip()[:10]).isoformat()}


PRICES = ["open", "high", "low", "close", "last", "prev_close"]
COUNTS = ["volume", "turnover", "trades"]


def check_bhavcopy(frame: pd.DataFrame) -> list[Problem]:
    """Reject impossible rows; warn about zero, blank or out-of-range values that can be real.

    Errors (the whole session file is rejected): another date, missing lineage, negative or
    infinite prices or counts, or a positive high below the low. Warnings: a close or previous close
    that is zero or blank (NSE writes 0 as "no value" in some legacy fields), and an open or
    close outside the day's high-low range. Stored values are never rewritten.
    """
    if frame.empty:
        return []
    bad = pd.to_datetime(frame["trade_date"]) != pd.to_datetime(frame["session"])
    for column in ("symbol", "series", "file_format", "evidence_url"):
        bad |= frame[column].astype("string").str.strip().eq("").fillna(True)
    bad |= ~frame["evidence_sha256"].astype("string").str.fullmatch(HEX64).fillna(False)
    problems = [Problem("invalid bhavcopy rows", True, frame[bad])] if bad.any() else []
    numbers = frame[PRICES + COUNTS].astype(float)
    negative = (numbers < 0).any(axis=1)
    infinite = np.isinf(numbers).any(axis=1)
    inverted = (frame["low"] > 0) & (frame["high"] < frame["low"])
    impossible = (negative | infinite | inverted).fillna(False).astype(bool)
    if impossible.any():
        problems.append(
            Problem(
                "negative or infinite price or count, or high below low", True, frame[impossible]
            )
        )
    odd = ~(frame[["close", "prev_close"]] > 0).all(axis=1)
    if odd.any():
        problems.append(Problem("non-positive close or previous close", False, frame[odd]))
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
    return problems


nse_cm_bhavcopy = Dataset(
    name=NSE_CM_BHAVCOPY,
    description=(
        "NSE capital-market bhavcopy for one session: raw, unadjusted OHLC, previous close, "
        "volume and the ISIN NSE reported that day. Keyed by session date."
    ),
    columns=pa.schema(
        [
            ("session", pa.string()),
            ("trade_date", pa.date32()),
            ("symbol", pa.string()),
            ("series", pa.string()),
            ("isin", pa.string()),
            ("open", pa.float64()),
            ("high", pa.float64()),
            ("low", pa.float64()),
            ("close", pa.float64()),
            ("last", pa.float64()),
            ("prev_close", pa.float64()),
            ("volume", pa.int64()),
            ("turnover", pa.float64()),
            ("trades", pa.int64()),
            ("file_format", pa.string()),
            ("evidence_url", pa.string()),
            ("evidence_sha256", pa.string()),
        ]
    ),
    key_columns=["session"],
    unique_columns=["session", "symbol", "series"],
    cache_mode=CacheMode.SNAPSHOT,
    clean_key=clean_session_key,
    checks=[check_bhavcopy],
)
