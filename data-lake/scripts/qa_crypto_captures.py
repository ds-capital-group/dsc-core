"""Check saved crypto candle captures: range, bar size, gaps, duplicates, prices, time zone.

Read-only. Prints one JSON report. The captures are pilot stores outside the lake; see
docs/evidence/crypto-qa-2026-12-16.md.

python scripts/qa_crypto_captures.py BINANCE_SPOT_DIR DERIBIT_ARCHIVE_DIR DERIBIT_LAKE_DIR > report.json
"""

import json
import pathlib
import sys

import pandas as pd
import pyarrow.parquet as pq

rep = {}


def price_checks(df, cols=("open", "high", "low", "close")):
    p = df[list(cols)].apply(pd.to_numeric, errors="coerce")
    o, h, lo, c = (p[k] for k in cols)
    return {
        "null_price": int(p.isna().any(axis=1).sum()),
        "nonpositive_price": int((p <= 0).any(axis=1).sum()),
        "high_below_open_or_close": int((h < pd.concat([o, c], axis=1).max(axis=1)).sum()),
        "low_above_open_or_close": int((lo > pd.concat([o, c], axis=1).min(axis=1)).sum()),
        "high_below_low": int((h < lo).sum()),
    }


def ts_checks(ts):
    t = pd.Series(ts)
    out = {"dtype": str(t.dtype), "tz": str(getattr(t.dt, "tz", None))}
    tu = t.dt.tz_convert("UTC") if t.dt.tz is not None else t
    out["not_on_15m_boundary"] = int(
        ((tu.dt.minute % 15 != 0) | (tu.dt.second != 0) | (tu.dt.microsecond != 0)).sum()
    )
    return out, tu


# A) Binance spot month pilot (dense grid)
root = pathlib.Path(sys.argv[1])
frames = [pq.read_table(f).to_pandas() for f in sorted(root.rglob("*.parquet"))]
b = pd.concat(frames, ignore_index=True)
A = {"rows": len(b), "columns": list(b.columns)}
A["interval_values"] = sorted(map(str, b["interval"].unique()))
A["bar_kind"] = sorted(map(str, b["bar_kind"].unique()))
tsinfo, b["t"] = ts_checks(b["open_at"])
A["timestamps"] = tsinfo
A["per_symbol"] = {}
for sym, g in b.groupby("symbol"):
    g = g.sort_values("t")
    first, last = g["t"].min(), g["t"].max()
    grid = pd.date_range(
        first.normalize(),
        last.normalize() + pd.Timedelta(days=1) - pd.Timedelta(minutes=15),
        freq="15min",
        tz=first.tz,
    )
    have = set(g["t"])
    missing = [x for x in grid if x not in have]
    r = pd.to_numeric(g["close"]).pct_change().abs()
    vol = pd.to_numeric(g["base_volume"])
    A["per_symbol"][sym] = {
        "first_open": str(first),
        "last_open": str(last),
        "rows": len(g),
        "expected": len(grid),
        "missing": len(missing),
        "missing_sample": [str(x) for x in missing[:5]],
        "duplicate_opens": int(g["t"].duplicated().sum()),
        "step_counts": {str(k): int(v) for k, v in g["t"].diff().value_counts().items()},
        "max_abs_15m_close_move": round(float(r.max()), 4),
        "moves_over_10pct": int((r > 0.10).sum()),
        "negative_volume": int((vol < 0).sum()),
        "zero_volume_bars": int((vol == 0).sum()),
        **price_checks(g),
    }
rep["binance_spot_pilot"] = A

# B) Deribit long archive (sparse options, by day/currency)
root = pathlib.Path(sys.argv[2])
parts, days = [], sorted(p.name[4:] for p in root.glob("day=*"))
for f in sorted(root.rglob("candles.parquet")):
    d = pq.read_table(f).to_pandas()
    d["part_day"] = f.parts[-3][4:]
    d["part_cur"] = f.parts[-2][9:]
    parts.append(d)
db = pd.concat(parts, ignore_index=True)
B = {"rows": len(db), "days": len(days), "first_day": days[0], "last_day": days[-1]}
expected = pd.date_range(days[0], days[-1]).strftime("%Y-%m-%d")
B["missing_days"] = sorted(set(expected) - set(days))
B["currencies"] = sorted(db["part_cur"].unique())
B["underlyings"] = sorted(map(str, db["underlying"].unique()))
B["instruments"] = int(db["instrument"].nunique())
B["price_units"] = sorted(map(str, db["price_unit"].unique()))
t = pd.to_datetime(db["timestamp_ms"], unit="ms", utc=True)
tsinfo, tu = ts_checks(t)
B["timestamps"] = tsinfo
B["first_bar"], B["last_bar"] = str(tu.min()), str(tu.max())
B["bar_not_in_its_day_partition"] = int((tu.dt.strftime("%Y-%m-%d") != db["part_day"]).sum())
B["duplicate_bars"] = int(db.assign(t=tu).duplicated(["instrument", "t"]).sum())
B["files_empty"] = int(sum(1 for p in parts if len(p) == 0))
B["negative_volume"] = int((pd.to_numeric(db["volume"]) < 0).sum())
B.update(price_checks(db))
B["empty_day_currency_partitions"] = int(sum(len(p) == 0 for p in parts))
B["rows_per_day_min_median_max"] = [
    int(x) for x in db.groupby("part_day").size().agg(["min", "median", "max"])
]
rep["deribit_long_archive"] = B

# C) Deribit onboarding sample (lake format)
root = pathlib.Path(sys.argv[3])
dc = pd.concat([pq.read_table(f).to_pandas() for f in root.rglob("*.parquet")], ignore_index=True)
tsinfo, tu = ts_checks(
    pd.to_datetime(dc["effective_at"], utc=True)
    if dc["effective_at"].dtype == object
    else dc["effective_at"]
)
rep["deribit_onboarding_sample"] = {
    "rows": len(dc),
    "instruments": sorted(dc["instrument_id"].unique()),
    "timestamps": tsinfo,
    "first": str(tu.min()),
    "last": str(tu.max()),
    "duplicate_bars": int(dc.assign(t=tu).duplicated(["instrument_id", "t"]).sum()),
    **price_checks(dc),
}
print(json.dumps(rep, indent=1, default=str))
