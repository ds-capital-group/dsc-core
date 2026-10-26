"""Quarantine of reviewed Yahoo price defects, applied when `stock_daily_prices` is read.

An approved `provider_defect` fact names a Yahoo row known to be wrong (e.g. a bonus applied
on the wrong day) by its symbol, date and a fingerprint of the bad values, with the hash of the
Yahoo payload and of the alternative evidence. A stored row is quarantined only while it still
matches the fingerprint: once Yahoo corrects it, the row is kept and the read logs
`defect_not_reproduced` so the fact is reviewed again. Quarantined rows are dropped by default;
`quarantine="keep"` keeps them with `provider_defect` naming the fact. Either way
`attrs["defects"]` lists every defect the read touched.
"""

from __future__ import annotations

import json
import logging
import math

import pandas as pd

logger = logging.getLogger("dsc_datalake")

QUARANTINE_CHOICES = ("drop", "keep")
PRICE_FINGERPRINT = ("open", "high", "low", "close", "volume")
DEFECT_COLUMNS = [
    "symbol",
    "date",
    "fact_id",
    "status",
    "resolution",
    "fingerprint",
    "payload_sha256",
    "alternative_evidence_sha256",
]
"""`status` is `dropped`, `kept` (marked) or `not_reproduced` (the row no longer matches)."""


def yahoo_defects(evidence) -> list:
    return [f for f in evidence.facts("provider_defect") if f.get("source") == "yahoo"]


def _matches(row, fingerprint: dict) -> bool:
    for column, expected in fingerprint.items():
        value = row[column]
        if pd.isna(value) or not math.isclose(float(value), float(expected), rel_tol=1e-7):
            return False
    return True


def quarantine(prices: pd.DataFrame, evidence, mode: str = "drop") -> pd.DataFrame:
    """Drop (or mark) rows that still match an approved Yahoo defect's fingerprint."""
    if mode not in QUARANTINE_CHOICES:
        raise ValueError(f"quarantine must be one of {QUARANTINE_CHOICES}, not {mode!r}")
    from dsc_datalake.datasets.indian_stocks import clean_symbol

    records, flagged = [], {}
    if not prices.empty:
        dates = pd.to_datetime(prices["date"])
        for fact in yahoo_defects(evidence):
            symbol = clean_symbol(fact.get("symbol"))
            day = pd.Timestamp(fact.get("date"))
            rows = prices.index[(prices["symbol"] == symbol) & (dates == day)]
            fingerprint = {
                k: v for k, v in fact.get("fingerprint").items() if k in PRICE_FINGERPRINT
            }
            if rows.empty or not fingerprint:
                continue
            index = rows[0]
            reproduced = _matches(prices.loc[index], fingerprint)
            if reproduced:
                flagged[index] = fact.fact_id
            else:
                logger.warning(
                    "defect_not_reproduced: %s %s no longer matches %s; kept, review the fact",
                    symbol,
                    day.date(),
                    fact.fact_id,
                    extra={"event": "defect_not_reproduced", "dataset": "stock_daily_prices"},
                )
            records.append(
                {
                    "symbol": symbol,
                    "date": day,
                    "fact_id": fact.fact_id,
                    "status": ("dropped" if mode == "drop" else "kept")
                    if reproduced
                    else "not_reproduced",
                    "resolution": fact.get("resolution"),
                    "fingerprint": json.dumps(fingerprint, sort_keys=True),
                    "payload_sha256": fact.get("payload_sha256"),
                    "alternative_evidence_sha256": fact.get("alternative_evidence_sha256"),
                }
            )
    attrs = dict(prices.attrs)
    if mode == "drop":
        result = prices.drop(index=list(flagged))
    else:
        result = prices.assign(provider_defect=pd.Series(flagged, dtype=object))
        result["provider_defect"] = result["provider_defect"].where(
            result["provider_defect"].notna(), None
        )
    result.attrs = attrs
    result.attrs["defects"] = pd.DataFrame(records, columns=DEFECT_COLUMNS)
    return result
