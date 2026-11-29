"""Isolated, bounded Binance Spot DSC storage pilot, not a production adapter."""

import argparse
import hashlib
import json
import time
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

import pyarrow as pa
import pyarrow.parquet as pq

from dsc_datalake.storage.local_storage import LocalStorage

UTC = UTC
START = datetime(2026, 10, 29, tzinfo=UTC)
END = datetime(2026, 11, 29, tzinfo=UTC)
BAR = 900_000
SYMBOLS = tuple(x + "USDT" for x in ("BTC", "ETH", "SOL", "BNB", "XRP"))
HOST = "https://data-api.binance.vision"
DEC = pa.decimal128(38, 16)
SCHEMA = pa.schema(
    [
        ("venue", pa.string()),
        ("product", pa.string()),
        ("symbol", pa.string()),
        ("bar_kind", pa.string()),
        ("interval", pa.string()),
        ("open_at", pa.timestamp("ms", tz="UTC")),
        *[(k, DEC) for k in ("open", "high", "low", "close", "base_volume", "quote_volume")],
        ("num_trades", pa.int64()),
    ]
)


class Stop(Exception):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


HTTP = build_opener(NoRedirect)


def ms(dt):
    return int(dt.timestamp() * 1000)


def utc(t):
    return datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=t)


def get(path, **params):
    if path != "/api/v3/klines":
        raise Stop("endpoint not allowlisted")
    url = f"{HOST}{path}?{urlencode(params)}" if params else f"{HOST}{path}"
    for attempt in range(3):
        time.sleep(0.3)
        try:
            with HTTP.open(
                Request(
                    url,
                    headers={
                        "Accept": "application/json",
                        "User-Agent": "DSC-approved-spot-sample/0.1",
                    },
                ),
                timeout=15,
            ) as r:
                raw = r.read(4_000_001)
                if len(raw) > 4_000_000:
                    raise Stop("oversized response")
            try:
                return json.loads(raw), hashlib.sha256(raw).hexdigest()
            except (UnicodeError, ValueError) as e:
                raise Stop("invalid JSON from Binance Spot") from e
        except HTTPError as e:
            if e.code == 429 or e.code in (401, 403, 418, 451) or 300 <= e.code < 400:
                raise Stop(f"HTTP {e.code}; stop and review access/rate limit") from e
            if e.code not in (500, 502, 503, 504) or attempt == 2:
                raise Stop(f"HTTP {e.code}") from e
        except (URLError, TimeoutError) as e:
            if attempt == 2:
                raise Stop(f"Transport failure: {type(e).__name__}") from e
        time.sleep(2**attempt)
    raise AssertionError("retry loop")


def parse(symbol, raw, lo, hi):
    if not isinstance(raw, list) or len(raw) > (hi - lo) // BAR:
        raise Stop("bad payload / too many bars")
    found = {}
    for a in raw:
        if (
            not isinstance(a, list)
            or len(a) != 12
            or type(a[0]) is not int
            or type(a[6]) is not int
        ):
            raise Stop("invalid candle shape or timestamp type")
        ts = a[0]
        if ts % BAR or not lo <= ts < hi or a[6] != ts + BAR - 1 or ts in found:
            raise Stop("duplicate, misaligned or out-of-window candle")
        values = (*a[1:6], a[7])
        if any(type(v) is not str or len(v) > 40 for v in values):
            raise Stop("decimal inputs must be bounded strings")
        try:
            open_price, high, low, close, volume, quote_volume = map(Decimal, values)
        except (InvalidOperation, TypeError) as e:
            raise Stop("invalid decimal") from e
        trades = a[8]
        if not all(
            x.is_finite() for x in (open_price, high, low, close, volume, quote_volume)
        ) or not (
            0 < low <= min(open_price, close) <= max(open_price, close) <= high
            and volume >= 0
            and quote_volume >= 0
            and type(trades) is int
            and trades >= 0
        ):
            raise Stop("invalid OHLCV or trade count")
        if any(
            x.as_tuple().exponent < -16 or x.adjusted() >= 22
            for x in (open_price, high, low, close, volume, quote_volume)
        ):
            raise Stop("decimal value outside storage precision")
        found[ts] = dict(
            zip(
                SCHEMA.names,
                (
                    "binance",
                    "spot",
                    symbol,
                    "trade",
                    "15m",
                    utc(ts),
                    open_price,
                    high,
                    low,
                    close,
                    volume,
                    quote_volume,
                    trades,
                ),
                strict=True,
            )
        )
    return found


def stage(storage, window, symbol, rows, receipts):
    groups = {}
    for row in rows:
        groups.setdefault(row["open_at"].strftime("%Y-%m"), []).append(row)
    files = []
    for month, group in sorted(groups.items()):
        table = pa.Table.from_pylist(group, schema=SCHEMA)
        sink = pa.BufferOutputStream()
        pq.write_table(table, sink, compression="zstd")
        binary = sink.getvalue().to_pybytes()
        sha = hashlib.sha256(binary).hexdigest()
        path = f"pilot/{window}/binance/spot/{symbol}/{month}/{sha}.parquet"
        try:
            old = storage.read_bytes(path)
        except FileNotFoundError:
            storage.write_bytes(path, binary)
        else:
            if old != binary:
                raise Stop("immutable object mismatch")
        if hashlib.sha256(storage.read_bytes(path)).hexdigest() != sha or not storage.read_table(
            path
        ).equals(table):
            raise Stop("Storage read-back mismatch")
        files.append({"path": path, "sha256": sha, "size_bytes": len(binary), "rows": len(group)})
    canonical = pa.Table.from_pylist(rows, schema=SCHEMA).to_pylist()
    logical = hashlib.sha256(
        json.dumps(canonical, default=str, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return {
        "status": "complete",
        "normalized_sha256": logical,
        "rows": len(rows),
        "files": files,
        "receipts": receipts,
        "first": rows[0]["open_at"].isoformat(),
        "last": rows[-1]["open_at"].isoformat(),
    }


def execute(storage):
    lo, hi = ms(START), ms(END)
    if END > datetime.now(UTC) - timedelta(minutes=1):
        raise Stop("pilot window must be fully in the past")
    window = f"{START.date()}_{END.date()}"
    key = f"pilot/{window}/manifest.json"
    with storage.lock("binance-spot-month-pilot"):
        manifest = {
            "schema_version": 1,
            "start_inclusive": START.isoformat(),
            "end_exclusive": END.isoformat(),
            "source": f"{HOST}/api/v3/klines",
            "expected_bars_per_series": (hi - lo) // BAR,
            "run_id": uuid.uuid4().hex,
            "started_at": datetime.now(UTC).isoformat(),
            "series": {},
        }
        receipt = f"pilot/{window}/runs/{manifest['run_id']}.json"
        old = storage.read_json(key)
        halt = False
        for symbol in SYMBOLS:
            if halt:
                manifest["series"][symbol] = {
                    "status": "skipped",
                    "reason": "previous provider stop",
                }
                continue
            rows = []
            receipts = []
            gaps = []
            try:
                for begin in range(lo, hi, 1000 * BAR):
                    end = min(hi, begin + 1000 * BAR)
                    raw, digest = get(
                        "/api/v3/klines",
                        symbol=symbol,
                        interval="15m",
                        timeZone="0",
                        startTime=begin,
                        endTime=end - 1,
                        limit=1000,
                    )
                    found = parse(symbol, raw, begin, end)
                    rows.extend(found[k] for k in sorted(found))
                    gaps.extend(
                        utc(t).isoformat() for t in range(begin, end, BAR) if t not in found
                    )
                    receipts.append(
                        {
                            "start_ms": begin,
                            "end_exclusive_ms": end,
                            "rows": len(found),
                            "payload_sha256": digest,
                        }
                    )
                if gaps:
                    manifest["series"][symbol] = {
                        "status": "incomplete",
                        "rows": len(rows),
                        "missing_count": len(gaps),
                        "missing_sample": gaps[:20],
                        "receipts": receipts,
                    }
                    continue
                staged = stage(storage, window, symbol, rows, receipts)
                prior = (old or {}).get("series", {}).get(symbol, {})
                if prior.get("status") == "complete":
                    if prior["normalized_sha256"] != staged["normalized_sha256"]:
                        raise Stop(
                            "normalized correction detected; prior manifest retained; new objects unreferenced"
                        )
                manifest["series"][symbol] = staged
            except (Stop, OSError, pa.ArrowException) as exc:
                manifest["series"][symbol] = {
                    "status": "failed",
                    "reason": str(exc) if isinstance(exc, Stop) else type(exc).__name__,
                    "receipts": receipts,
                }
                halt = True
        manifest["overall"] = (
            "partial"
            if any(x["status"] != "complete" for x in manifest["series"].values())
            else "complete"
        )
        manifest["finished_at"] = datetime.now(UTC).isoformat()
        storage.write_json(receipt, manifest)
        if storage.read_json(receipt) != manifest:
            raise Stop("run receipt read-back mismatch")
        if manifest["overall"] == "complete":
            storage.write_json(key, manifest)
            if storage.read_json(key) != manifest:
                raise Stop("manifest read-back mismatch")
        print(
            json.dumps(
                {
                    "key": key if manifest["overall"] == "complete" else None,
                    "run_receipt": receipt,
                    "overall": manifest["overall"],
                    "series": {
                        s: {
                            "status": v["status"],
                            "rows": v.get("rows"),
                            "bytes": sum(x["size_bytes"] for x in v.get("files", [])),
                            "reason": v.get("reason"),
                        }
                        for s, v in manifest["series"].items()
                    },
                    "normalized_idempotent": bool(old)
                    and all(
                        manifest["series"][s].get("normalized_sha256")
                        == old["series"].get(s, {}).get("normalized_sha256")
                        and manifest["series"][s]["status"] == "complete"
                        for s in SYMBOLS
                    ),
                },
                sort_keys=True,
            )
        )
        return 0 if manifest["overall"] == "complete" else 2


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--isolated-root", type=Path, required=True)
    cli.add_argument(
        "--allow-approved-sample-download",
        action="store_true",
        help="Confirm one-month market-data approval covers this test and its storage",
    )
    args = cli.parse_args()
    if not args.allow_approved_sample_download:
        cli.error("explicit permission flag is required; no request was made")
    if args.isolated_root.name != "isolated-crypto-lake":
        cli.error("isolated-root must end in isolated-crypto-lake")
    raise SystemExit(execute(LocalStorage(args.isolated_root)))
