"""Plan a bounded Kalshi archive capture, then run it only with explicit --execute."""

from __future__ import annotations

import argparse
import logging
import sys
from datetime import UTC, date, datetime, timedelta

from dsc_datalake import kalshi_id, kalshi_lake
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
        last = first + timedelta(days=min((end - first).days, MAX_QUERY_DAYS - 1))
        first, last = kalshi_window(first, last, now)
        for market_id in market_ids:
            yield market_id, first, last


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
    parser.add_argument(
        "--execute",
        action="store_true",
        help="affirm provider and destination permission and perform capture (default: plan only)",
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

    try:
        lake = kalshi_lake()
    except Exception as error:
        # SDK exceptions can include credential-bearing URLs. Never echo them from this command.
        print(
            f"Kalshi setup failed ({type(error).__name__}); check the explicitly authorized DataLake storage configuration. No provider window was started",
            file=sys.stderr,
        )
        return 1

    for market_id, first, last in windows:
        try:
            rows, observations = lake.get_kalshi_window(market_id, first, last, cache="normal")
            expected = {first + timedelta(days=n) for n in range((last - first).days + 1)}
            observed_days = list(observations["date"].dt.date)
            if len(observed_days) != len(expected) or set(observed_days) != expected:
                raise ValueError("Kalshi reporting facts do not cover the requested dates")
            actual = rows["date"].dt.date.value_counts().to_dict()
            expected_counts = dict(
                zip(observed_days, observations["provider_bar_count"], strict=True)
            )
            actual_counts = {day: actual.get(day, 0) for day in expected}
            if set(actual) - expected or expected_counts != actual_counts:
                raise ValueError("Kalshi reporting facts do not match stored candle counts")
            statuses = observations["window_status"]
            if (
                not statuses.eq(
                    observations["provider_bar_count"].map(
                        lambda count: "provider_rows" if count else "provider_empty"
                    )
                )
                .fillna(False)
                .all()
            ):
                raise ValueError("Unrecognized or inconsistent provider window status")
            days_with_rows = int(statuses.eq("provider_rows").sum())
            provider_empty_days = int(statuses.eq("provider_empty").sum())
        except Exception as error:
            # Stop on first failure; fully published earlier windows will be reused on repeat.
            print(
                f"Stopped at {market_id} {first}..{last} ({type(error).__name__}); rerun the same approved selection to resume",
                file=sys.stderr,
            )
            return 1
        print(
            f"{market_id} {first}..{last}: days with candle rows: {days_with_rows}, "
            f"provider-empty days: {provider_empty_days}, stored candle rows: {len(rows)}"
        )
    print(
        f"Finished {len(windows)} cache windows; this is not provider minute completeness or reconciliation"
    )
    return 0


if __name__ == "__main__":
    # Report bounded operation counts and exception classes, never SDK debug URLs or credentials.
    logging.disable(logging.CRITICAL)
    raise SystemExit(main())
