"""Check saved crypto candle captures: range, bar size, gaps, duplicates, prices, time zone.

Read-only. Prints one JSON report; every figure in docs/evidence/crypto-qa-2026-12-16.md comes
from it. The captures are pilot stores outside the lake. With --lake, the lake's top-level
folders are also listed, to show whether any crypto dataset is stored there.

python scripts/qa_crypto_captures.py BINANCE_SPOT_DIR DERIBIT_ARCHIVE_DIR DERIBIT_LAKE_DIR \
    [--lake] > report.json
"""

import hashlib
import json
import pathlib
import sys

import pandas as pd
import pyarrow.parquet as pq

# A 15-minute bar whose range is wider than this share of its close is reported as a wide bar,
# whatever its close-to-close move: it catches a bad high or low print.
WIDE_BAR = 0.10
MOVE = 0.10


def files_fingerprint(paths):
    """sha256 of the sorted '<sha256>  ./<relative path>' lines, joined by newlines."""
    root, files = paths
    lines = sorted(
        f"{hashlib.sha256(f.read_bytes()).hexdigest()}  ./{f.relative_to(root)}" for f in files
    )
    return {"files": len(files), "sha256": hashlib.sha256("\n".join(lines).encode()).hexdigest()}


def price_checks(df, cols=("open", "high", "low", "close")):
    p = df[list(cols)].apply(pd.to_numeric, errors="coerce")
    o, h, lo, c = (p[k] for k in cols)
    width = (h - lo) / c
    return {
        "null_price": int(p.isna().any(axis=1).sum()),
        "nonpositive_price": int((p <= 0).any(axis=1).sum()),
        "high_below_open_or_close": int((h < pd.concat([o, c], axis=1).max(axis=1)).sum()),
        "low_above_open_or_close": int((lo > pd.concat([o, c], axis=1).min(axis=1)).sum()),
        "high_below_low": int((h < lo).sum()),
        "max_bar_range_over_close": round(float(width.max()), 4),
        f"bars_with_range_over_{int(WIDE_BAR * 100)}pct_of_close": int((width > WIDE_BAR).sum()),
    }


def ts_checks(t):
    """Report dtype and time zone; naive timestamps are flagged, not assumed to be UTC."""
    t = pd.Series(t)
    if not pd.api.types.is_datetime64_any_dtype(t):
        return {"dtype": str(t.dtype), "problem": "not a timestamp column"}, None
    out = {"dtype": str(t.dtype), "tz": str(t.dt.tz)}
    if t.dt.tz is None:
        out["problem"] = "naive timestamps: time zone not stated"
        return out, None
    tu = t.dt.tz_convert("UTC")
    out["not_on_15m_boundary"] = int(
        ((tu.dt.minute % 15 != 0) | (tu.dt.second != 0) | (tu.dt.microsecond != 0)).sum()
    )
    return out, tu


def binance_spot(root):
    files = sorted(root.rglob("*.parquet"))
    b = pd.concat([pq.read_table(f).to_pandas() for f in files], ignore_index=True)
    out = {"fingerprint": files_fingerprint((root, files)), "rows": len(b)}
    out["interval_values"] = sorted(map(str, b["interval"].unique()))
    out["bar_kind"] = sorted(map(str, b["bar_kind"].unique()))
    out["timestamps"], b["t"] = ts_checks(b["open_at"])
    if b["t"] is None or b["t"].isna().all():
        return out
    # One grid for every symbol: whole UTC days from the earliest to the latest bar of any.
    first, last = b["t"].min(), b["t"].max()
    grid = pd.date_range(
        first.normalize(),
        last.normalize() + pd.Timedelta(days=1) - pd.Timedelta(minutes=15),
        freq="15min",
    )
    out["grid"] = {"from": str(grid[0]), "to": str(grid[-1]), "bars_per_symbol": len(grid)}
    out["per_symbol"] = {}
    for sym, g in b.groupby("symbol"):
        g = g.sort_values("t")
        missing = grid.difference(pd.DatetimeIndex(g["t"]))
        r = pd.to_numeric(g["close"]).pct_change().abs()
        vol = pd.to_numeric(g["base_volume"])
        out["per_symbol"][sym] = {
            "first_open": str(g["t"].min()),
            "last_open": str(g["t"].max()),
            "rows": len(g),
            "missing": len(missing),
            "missing_sample": [str(x) for x in missing[:5]],
            "duplicate_opens": int(g["t"].duplicated().sum()),
            "max_abs_15m_close_move": round(float(r.max()), 4),
            f"close_moves_over_{int(MOVE * 100)}pct": int((r > MOVE).sum()),
            "negative_volume": int((vol < 0).sum()),
            "zero_volume_bars": int((vol == 0).sum()),
            **price_checks(g),
        }
    return out


def deribit_archive(root):
    files = sorted(root.rglob("candles.parquet"))
    folders = sorted(p for p in root.glob("day=*/currency=*") if p.is_dir())
    parts = []
    for f in files:
        d = pq.read_table(f).to_pandas()
        d["part_day"], d["part_cur"] = f.parts[-3][4:], f.parts[-2][9:]
        parts.append(d)
    db = pd.concat(parts, ignore_index=True)
    out = {"fingerprint": files_fingerprint((root, files)), "rows": len(db)}
    # Days are counted from the rows, not from folder names, so an empty day shows as missing.
    days = sorted(db["part_day"].unique())
    calendar = pd.date_range(days[0], days[-1]).strftime("%Y-%m-%d")
    out["first_day"], out["last_day"], out["days_with_rows"] = days[0], days[-1], len(days)
    out["days_without_rows"] = sorted(set(calendar) - set(days))
    out["day_currency_folders"] = len(folders)
    out["day_currency_folders_without_candles_file"] = sum(
        1 for p in folders if not (p / "candles.parquet").exists()
    )
    out["empty_candles_files"] = sum(len(p) == 0 for p in parts)
    out["currencies"] = sorted(db["part_cur"].unique())
    out["underlyings"] = sorted(map(str, db["underlying"].unique()))
    out["instruments"] = int(db["instrument"].nunique())
    out["price_units"] = sorted(map(str, db["price_unit"].unique()))
    out["timestamp_source"] = "timestamp_ms (epoch milliseconds, which are UTC by definition)"
    out["timestamps"], tu = ts_checks(pd.to_datetime(db["timestamp_ms"], unit="ms", utc=True))
    out["first_bar"], out["last_bar"] = str(tu.min()), str(tu.max())
    out["bar_not_in_its_day_folder"] = int((tu.dt.strftime("%Y-%m-%d") != db["part_day"]).sum())
    out["duplicate_bars"] = int(db.assign(t=tu).duplicated(["instrument", "t"]).sum())
    out["negative_volume"] = int((pd.to_numeric(db["volume"]) < 0).sum())
    out["rows_per_day_min_median_max"] = [
        int(x) for x in db.groupby("part_day").size().agg(["min", "median", "max"])
    ]
    out.update(price_checks(db))
    return out


def deribit_sample(root):
    files = sorted(root.rglob("*.parquet"))
    dc = pd.concat([pq.read_table(f).to_pandas() for f in files], ignore_index=True)
    out = {"fingerprint": files_fingerprint((root, files)), "rows": len(dc)}
    out["instruments"] = sorted(dc["instrument_id"].unique())
    out["timestamps"], tu = ts_checks(dc["effective_at"])
    if tu is not None:
        out["first"], out["last"] = str(tu.min()), str(tu.max())
        out["duplicate_bars"] = int(dc.assign(t=tu).duplicated(["instrument_id", "t"]).sum())
    out["negative_volume"] = int((pd.to_numeric(dc["volume"]) < 0).sum())
    out.update(price_checks(dc))
    return out


def lake_folders():
    from dsc_datalake import DataLake

    storage = DataLake().storage
    # DataLake() falls back to local storage when Azure isn't configured; that listing would
    # say nothing about the lake.
    if type(storage).__name__ != "AzureBlobStorage":
        raise SystemExit(f"--lake needs the Azure lake configured, not {type(storage).__name__}")
    top = storage.list_folders("")
    return {
        "storage": type(storage).__name__,
        "top_level_folders": top,
        "crypto_folders": [f for f in top if "crypto" in f.lower()],
    }


def main(argv):
    lake = "--lake" in argv
    spot, archive, sample = (pathlib.Path(p) for p in argv if p != "--lake")
    report = {
        "binance_spot_pilot": binance_spot(spot),
        "deribit_long_archive": deribit_archive(archive),
        "deribit_onboarding_sample": deribit_sample(sample),
    }
    if lake:
        report["lake"] = lake_folders()
    print(json.dumps(report, indent=1, default=str))


if __name__ == "__main__":
    main(sys.argv[1:])
