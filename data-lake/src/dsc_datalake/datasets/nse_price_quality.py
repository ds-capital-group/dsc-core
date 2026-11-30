"""Read-time OHLC checks for the official NSE price queries."""

import numpy as np
import pandas as pd

from dsc_datalake.datasets.nse_fo_contracts import effective_expiry_dates

OHLC = ("open", "high", "low", "close")


class PriceQualityError(ValueError):
    """A strict NSE price read found unusable bars or unverified session files."""

    def __init__(self, rows: pd.DataFrame, session_gaps: dict[str, str]):
        self.rows = rows
        self.session_gaps = session_gaps
        details = []
        if not rows.empty:
            examples = ", ".join(
                f"{day.date()} {instrument} ({reasons})"
                for day, instrument, reasons in rows.head().itertuples(index=False)
            )
            details.append(f"{len(rows)} unusable bar(s): {examples}")
        if session_gaps:
            examples = ", ".join(
                f"{day} ({status})" for day, status in list(session_gaps.items())[:5]
            )
            details.append(f"{len(session_gaps)} unverified session file(s): {examples}")
        super().__init__("NSE price quality check failed. " + ". ".join(details))


def check_price_quality_mode(mode: str) -> None:
    if mode not in ("raw", "flag", "strict"):
        raise ValueError("price_quality must be 'raw', 'flag' or 'strict'")


def assess_price_quality(
    bars: pd.DataFrame, mode: str, session_gaps: dict[str, str], *, derivatives: bool
) -> pd.DataFrame:
    """Check published OHLC and volume without using last, settlement or OI as substitutes."""
    reasons: list[list[str]] = [[] for _ in range(len(bars))]

    def flag(mask: pd.Series, reason: str) -> None:
        for index in np.flatnonzero(mask.fillna(False).to_numpy(dtype=bool)):
            reasons[index].append(reason)

    volume = bars["volume_raw" if derivatives else "volume"]
    flag(volume.isna(), "volume_not_published")
    flag(volume.eq(0), "no_trades_reported")
    if derivatives:
        flag(bars["session_date"].gt(effective_expiry_dates(bars)), "after_expiry")
    published = bars[[f"published_{field}" for field in OHLC]]
    for field in OHLC:
        values = published[f"published_{field}"]
        flag(values.isna(), f"missing:{field}")
        flag(np.isinf(values), f"non_finite:{field}")
        flag(values.le(0) & np.isfinite(values), f"nonpositive:{field}")

    high, low = published["published_high"], published["published_low"]
    bounds = np.isfinite(high) & np.isfinite(low) & high.gt(0) & low.gt(0)
    flag(bounds & high.lt(low), "inverted_high_low")
    for field in ("open", "close"):
        values = published[f"published_{field}"]
        comparable = bounds & high.ge(low) & values.gt(0) & np.isfinite(values)
        flag(comparable & (values.lt(low) | values.gt(high)), f"outside_high_low:{field}")

    result = bars.assign(
        backtest_eligible=np.array([not row for row in reasons], dtype=bool),
        price_quality_reasons=pd.array([";".join(row) for row in reasons], dtype="str"),
    )
    result.attrs.update(price_quality=mode, session_gaps=session_gaps)
    if derivatives:
        result.attrs["settlement_executable"] = False
    if mode == "strict":
        identity = ["session_date", "contract_key"] if derivatives else ["date", "query"]
        unusable = result.loc[~result["backtest_eligible"], [*identity, "price_quality_reasons"]]
        if not unusable.empty or session_gaps:
            raise PriceQualityError(unusable, session_gaps)
    return result
