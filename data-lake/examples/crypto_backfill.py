"""Capture one bounded, provider-approved window in an explicit lake directory."""

import argparse
import json
from datetime import date
from pathlib import Path

from dsc_datalake.cache import CacheMissError, FetchFailedError
from dsc_datalake.datasets.crypto import CRYPTO_15M_CANDLES, CRYPTO_PERPETUAL_FUNDING, crypto_id
from dsc_datalake.sources.crypto import crypto_lake


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--start", type=date.fromisoformat, required=True)
    parser.add_argument("--end", type=date.fromisoformat, required=True, help="Inclusive UTC date")
    parser.add_argument(
        "--instrument",
        nargs=3,
        action="append",
        required=True,
        metavar=("EXCHANGE", "PRODUCT", "SYMBOL"),
    )
    parser.add_argument("--funding", action="store_true", help="Also capture perpetual funding")
    parser.add_argument("--offline", action="store_true", help="Read cached data only")
    parser.add_argument(
        "--approved-capture",
        action="store_true",
        help="Confirm permission for each source, market, region and destination",
    )
    args = parser.parse_args()
    if not args.offline and not args.approved_capture:
        parser.error("Online capture requires --approved-capture")
    try:
        keys = list(dict.fromkeys((crypto_id(*i), i[1]) for i in args.instrument))
        lake = crypto_lake(
            root=args.root, start=args.start, end=args.end, approved_capture=args.approved_capture
        )
    except ValueError as error:
        parser.error(str(error))
    failures = 0
    for key, product in keys:
        datasets = [CRYPTO_15M_CANDLES]
        if args.funding and product == "perpetual":
            datasets.append(CRYPTO_PERPETUAL_FUNDING)
        for dataset in datasets:
            record = {"dataset": dataset, "instrument_id": key}
            try:
                data = lake.get(
                    dataset,
                    [key],
                    args.start,
                    args.end,
                    cache="offline" if args.offline else "normal",
                )
            except (CacheMissError, FetchFailedError, ValueError) as error:
                record.update(status="failed", error=str(error))
                failures += 1
            else:
                if data.empty:
                    record.update(status="unverified_empty", rows=0)
                    failures += 1
                else:
                    record.update(
                        status="exact_grid"
                        if dataset == CRYPTO_15M_CANDLES and product != "option"
                        else "observed_only",
                        rows=len(data),
                        first=data["effective_at"].min().isoformat(),
                        last=data["effective_at"].max().isoformat(),
                    )
            print(json.dumps(record), flush=True)
    return 2 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
