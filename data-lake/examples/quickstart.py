"""Quick start: fetch a few stocks from Yahoo twice and watch the cache at work.

Run it from the data-lake folder:

    uv run python examples/quickstart.py

The first call finds nothing stored, so it logs cache misses and fetches from Yahoo Finance.
The second call finds everything stored, so it logs cache hits and fetches nothing.
Data is stored under DSC_DATALAKE_ROOT (by default ~/lake-data).
"""

import logging
import sys
import time

import pandas as pd

from dsc_datalake import DataLake, to_wide

SYMBOLS = ["RELIANCE", "TCS", "INFY"]
START = "2024-01-01"
END = "2024-12-31"


def get_prices(lake: DataLake) -> tuple[pd.DataFrame, float]:
    """Get the prices and say how long it took."""
    started = time.perf_counter()
    prices = lake.get_yahoo_prices(SYMBOLS, start=START, end=END, adjust="total_return")
    return prices, time.perf_counter() - started


def main() -> None:
    # Log to stdout so the log lines and the printed lines appear in order.
    logging.basicConfig(
        stream=sys.stdout, level=logging.INFO, format="%(asctime)s %(levelname)-7s %(message)s"
    )
    logging.getLogger("dsc_datalake").setLevel(logging.DEBUG)  # show cache hits too

    lake = DataLake()
    print(f"Data is stored in {lake.settings.root}\n")

    print("First call. Nothing is stored yet, so expect cache_miss lines:")
    prices, seconds = get_prices(lake)
    print(f"-> {len(prices)} rows in {seconds:.2f}s\n")

    print("Second call. Everything is stored now, so expect only cache_hit lines:")
    prices, seconds = get_prices(lake)
    print(f"-> {len(prices)} rows in {seconds:.2f}s\n")

    print("Closing prices adjusted for dividends, one column per stock:")
    print(to_wide(prices, "close").tail(), "\n")

    print("What's stored:")
    print(lake.summary("stock_daily_prices").to_string(index=False))


if __name__ == "__main__":
    main()
