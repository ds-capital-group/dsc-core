"""DSC-45 read-only audit of the backfill's retained F&O session inventory.

The inventory records observation of FUTSTK or OPTSTK under a raw symbol, not
dated stable security IDs or independently verified eligibility. Output to
stdout; this script never downloads, writes to the lake, or accepts a pilot.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter
from datetime import date
from pathlib import Path

START = "2016-10-26"
END = "2026-10-26"


def _date(value):
    try:
        if date.fromisoformat(value).isoformat() == value:
            return value
    except (TypeError, ValueError):
        pass
    raise ValueError(f"not an ISO session date (YYYY-MM-DD): {value!r}")


def _pairs(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError(f"duplicate JSON key {key!r}")
        result[key] = value
    return result


def _symbol(value):
    return (
        isinstance(value, str)
        and bool(value)
        and value == value.upper()
        and not any(c.isspace() or ord(c) < 32 for c in value)
    )


def read_json(path):
    raw = path.read_bytes()
    return json.loads(raw, object_pairs_hook=_pairs), hashlib.sha256(raw).hexdigest()


def validate_inventory(inventory):
    if not isinstance(inventory, dict) or not inventory:
        raise ValueError("inventory must be a nonempty object keyed by session date")
    for session, record in inventory.items():
        _date(session)
        if not isinstance(record, dict) or set(record) != {"indices", "stocks"}:
            raise ValueError(f"{session}: expected indices and stocks")
        indices, stocks = record["indices"], record["stocks"]
        if (
            not isinstance(indices, list)
            or not all(_symbol(s) for s in indices)
            or len(indices) != len(set(indices))
        ):
            raise ValueError(f"{session}: invalid or duplicate index symbols")
        if not isinstance(stocks, dict) or not all(
            _symbol(s) and type(v) is int and v >= 0 for s, v in stocks.items()
        ):
            raise ValueError(f"{session}: stocks must map symbols to integer INR turnover")
        if not stocks and not indices:
            raise ValueError(f"{session}: empty inventory row does not prove coverage")
    return inventory


def preflight(inventory, *, start=START, end=END, overlay=None, expected=None):
    _date(start)
    _date(end)
    if start > end:
        raise ValueError("start is later than end")
    combined = dict(validate_inventory(inventory))
    if overlay is not None:
        for session, row in validate_inventory(overlay).items():
            previous = combined.get(session)
            if previous is not None and (
                previous["stocks"] != row["stocks"]
                or set(previous["indices"]) != set(row["indices"])
            ):
                raise ValueError(f"{session}: overlay conflicts with retained inventory")
            combined[session] = row

    window = {d: combined[d] for d in sorted(combined) if start <= d <= end}
    stocks = Counter(symbol for v in window.values() for symbol in v["stocks"])
    indices = Counter(symbol for v in window.values() for symbol in v["indices"])
    overlap = sorted(stocks.keys() & indices.keys())
    if overlap:
        raise ValueError(f"stock/index classification conflicts: {overlap}")
    counts = {d: len(v["stocks"]) for d, v in window.items()}
    coverage = None
    if expected is not None:
        if not isinstance(expected, list) or not expected:
            raise ValueError("expected sessions must be a nonempty JSON date array")
        checked = [_date(d) for d in expected]
        if len(set(checked)) != len(checked) or any(not start <= d <= end for d in checked):
            raise ValueError("expected sessions must be unique and within the requested window")
        coverage = {
            "expected_count": len(checked),
            "missing": sorted(set(checked) - window.keys()),
            "unexpected_observed": sorted(window.keys() - set(checked)),
        }

    return {
        "schema_version": 1,
        "status": "preflight_only",
        "requested_window": {"start": start, "end": end},
        "source_inventory_sessions": len(inventory),
        "source_inventory_window": {"first": min(inventory), "last": max(inventory)},
        "observed_window": {"first": min(window, default=None), "last": max(window, default=None)},
        "observed_sessions": len(window),
        "explicit_expected_session_comparison": coverage,
        "observed_raw_stock_symbols": len(stocks),
        "observed_raw_stock_symbol_session_pairs": sum(stocks.values()),
        "observed_stock_symbols_per_session_min": min(counts.values(), default=None),
        "observed_stock_symbols_per_session_max": max(counts.values(), default=None),
        "stock_symbols_per_session": counts,
        "raw_stock_symbol_observation_counts": dict(sorted(stocks.items())),
        "index_symbols_excluded": dict(sorted(indices.items())),
        "target_distinct_eligible_stock_ids": 500,
        "verified_distinct_eligible_stock_ids": None,
        "verified_shortfall": None,
        "limitations": [
            "Stock symbols are observations of FUTSTK or OPTSTK, not dated stable identities.",
            "Renames and ticker reuse are not resolved. A missing session is not a holiday.",
            "Observed inventory bounds do not prove date coverage. Compare an independently "
            "reviewed expected-session list when available.",
            "The retained inventory may predate lake refills. Supply reviewed, independently "
            "generated session rows as an overlay; conflicting rows are rejected.",
            "No original-file, adjustment, snapshot replay, or pilot acceptance checks are run.",
        ],
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inventory", type=Path, help="retained fo_sessions_seen.json")
    parser.add_argument("--start", default=START)
    parser.add_argument("--end", default=END)
    parser.add_argument("--overlay", type=Path, help="optional additional sessions, same schema")
    parser.add_argument("--expected-sessions", type=Path, help="optional reviewed JSON date array")
    args = parser.parse_args(argv)
    try:
        inventory, inventory_hash = read_json(args.inventory)
        overlay, overlay_hash = read_json(args.overlay) if args.overlay else (None, None)
        expected, expected_hash = (
            read_json(args.expected_sessions) if args.expected_sessions else (None, None)
        )
        if args.overlay and overlay is None:
            raise ValueError("overlay cannot be null")
        if args.expected_sessions and expected is None:
            raise ValueError("expected sessions cannot be null")
        report = preflight(
            inventory, start=args.start, end=args.end, overlay=overlay, expected=expected
        )
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    report["input_sha256"] = {
        "inventory": inventory_hash,
        "overlay": overlay_hash,
        "expected_sessions": expected_hash,
    }
    print(json.dumps(report, indent=2, sort_keys=True, allow_nan=False))


if __name__ == "__main__":
    main()
