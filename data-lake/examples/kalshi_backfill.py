"""Plan a bounded Kalshi archive capture, then run it only with explicit --execute."""

from __future__ import annotations

import argparse
import logging
import sys
from datetime import UTC, date, datetime, timedelta

from dsc_datalake import KalshiAzureApproval, Settings, kalshi_azure_lake, kalshi_id
from dsc_datalake.sources.kalshi import MAX_QUERY_DAYS, kalshi_window

MAX_MARKET_DAYS = 70
MAX_WINDOW_DAYS = 31


def _date(value: str) -> date:
    try:
        parsed = date.fromisoformat(value)
        if value != parsed.isoformat():
            raise ValueError
        return parsed
    except ValueError:
        raise argparse.ArgumentTypeError("Use YYYY-MM-DD") from None


def _plan(markets: list[str], start: date, end: date, now: datetime):
    market_ids = tuple(
        dict.fromkeys(
            kalshi_id("market", market.removeprefix("kalshi:market:")) for market in markets
        )
    )
    total_days = (end - start).days + 1
    if not 1 <= total_days <= MAX_WINDOW_DAYS or total_days * len(market_ids) > MAX_MARKET_DAYS:
        raise ValueError("Use an ordered range of at most 31 UTC days and 70 market-days")
    for first_day in range(0, total_days, MAX_QUERY_DAYS):
        first = start + timedelta(days=first_day)
        last = min(end, first + timedelta(days=MAX_QUERY_DAYS - 1))
        first, last = kalshi_window(first, last, now)
        for market_id in market_ids:
            yield market_id, first, last


def _open_lake(approval: KalshiAzureApproval):
    from dsc_datalake.storage.azure_blob_storage import AzureBlobStorage

    settings = Settings.from_environment()
    if settings.azure is None:
        raise ValueError("Azure settings are required")
    # First construct without a network probe; the Kalshi factory verifies the actual binding.
    storage = AzureBlobStorage.from_settings(
        settings.azure,
        lock_timeout_seconds=settings.lock_timeout_seconds,
        permit_redirects=False,
        check_connection=False,
    )
    lake = kalshi_azure_lake(storage, approval=approval)
    storage.check()
    return lake


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--market",
        action="append",
        required=True,
        help="native market ticker or kalshi:market:<ticker>; repeat to select more",
    )
    parser.add_argument("--start", type=_date, required=True, help="first UTC day (inclusive)")
    parser.add_argument("--end", type=_date, required=True, help="last UTC day (inclusive)")
    parser.add_argument("--approved-account")
    parser.add_argument("--approved-container")
    parser.add_argument("--approved-prefix")
    parser.add_argument("--approval-reference")
    parser.add_argument("--approved-by")
    parser.add_argument("--approved-on", type=_date)
    parser.add_argument(
        "--execute", action="store_true", help="perform reads/capture; default is plan only"
    )
    args = parser.parse_args(argv)
    try:
        now = datetime.now(UTC)
        windows = list(_plan(args.market, args.start, args.end, now))
    except ValueError as error:
        parser.error(str(error))

    if not args.execute:
        for market_id, first, last in windows:
            print(f"{market_id} {first}..{last}")
        print(f"Dry run only: {len(windows)} cache windows planned; no API or storage accessed")
        return 0

    approval_fields = {
        "account": args.approved_account,
        "container": args.approved_container,
        "prefix": args.approved_prefix,
        "approval_reference": args.approval_reference,
        "approved_by": args.approved_by,
        "approved_on": args.approved_on,
    }
    if not all(approval_fields.values()):
        parser.error("--execute requires every Azure selector and approval field")
    try:
        approval = KalshiAzureApproval(**approval_fields)
        lake = _open_lake(approval)
    except Exception as error:
        # SDK exceptions can include credential-bearing URLs. Never echo them from this command.
        print(
            f"Kalshi setup failed ({type(error).__name__}); no provider window was started",
            file=sys.stderr,
        )
        return 1

    for market_id, first, last in windows:
        try:
            rows = lake.get_kalshi_candles(market_id, first, last, cache="normal")
            observations = lake.get_kalshi_market_observations(
                market_id, first, last, cache="offline"
            )
        except Exception as error:
            # Stop on first failure; fully published earlier windows will be reused on repeat.
            print(
                f"Stopped at {market_id} {first}..{last} ({type(error).__name__}); rerun the same approved selection to resume",
                file=sys.stderr,
            )
            return 1
        print(
            f"{market_id} {first}..{last}: {len(observations)} observed days, {len(rows)} stored candle rows"
        )
    print(
        f"Finished {len(windows)} cache windows; this is not provider minute completeness or reconciliation"
    )
    return 0


if __name__ == "__main__":
    # Report bounded operation counts and exception classes, never SDK debug URLs or credentials.
    logging.disable(logging.CRITICAL)
    raise SystemExit(main())
