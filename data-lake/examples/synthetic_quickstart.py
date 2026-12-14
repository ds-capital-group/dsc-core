"""Exercise the real DSC cache with invented data and temporary local storage."""

from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

import pandas as pd
import pyarrow as pa

from dsc_datalake import CacheMode, DataLake, Dataset, FetchRequest, FetchResult, Source
from dsc_datalake.settings import Settings

DAILY = Dataset(
    name="synthetic_daily",
    columns=pa.schema([("symbol", pa.string()), ("date", pa.date32()), ("close", pa.float64())]),
    key_columns=["symbol"],
    unique_columns=["symbol", "date"],
    cache_mode=CacheMode.DATE_RANGE,
    date_column="date",
)


class SyntheticSource(Source):
    name = "synthetic"

    def __init__(self) -> None:
        self.ranges: list[tuple[date, date]] = []

    def fetch(self, request: FetchRequest) -> FetchResult:
        if request.start is None or request.end is None:
            raise ValueError("The synthetic source only supports dated requests")
        self.ranges.append((request.start, request.end))
        dates = [
            request.start + timedelta(days=i) for i in range((request.end - request.start).days + 1)
        ]
        return FetchResult(
            {
                DAILY.name: pd.DataFrame(
                    {
                        "symbol": [request.key["symbol"]] * len(dates),
                        "date": dates,
                        "close": [100.0 + (d - date(2024, 1, 1)).days for d in dates],
                    }
                )
            }
        )


def main() -> None:
    source = SyntheticSource()
    with TemporaryDirectory(prefix="dsc-synthetic-") as tmp:
        lake = DataLake(
            # Explicit settings skip environment discovery, credentials and .env loading.
            settings=Settings(root=Path(tmp)),
            add_built_in_datasets=False,
            clock=lambda: datetime(2024, 2, 1, tzinfo=UTC),
        )
        lake.add_dataset(DAILY, source)
        first = lake.get(DAILY.name, keys="DEMO", start="2024-01-02", end="2024-01-03")
        wider = lake.get(DAILY.name, keys="DEMO", start="2024-01-02", end="2024-01-04")
        replay = lake.get(
            DAILY.name, keys="DEMO", start="2024-01-02", end="2024-01-04", cache="offline"
        )

        expected = [(date(2024, 1, 2), date(2024, 1, 3)), (date(2024, 1, 4), date(2024, 1, 4))]
        if source.ranges != expected or first["close"].tolist() != [101.0, 102.0]:
            raise RuntimeError("Expected the wider read to retrieve just the one missing session")
        if wider["close"].tolist() != [101.0, 102.0, 103.0] or not wider.equals(replay):
            raise RuntimeError("Offline replay did not return the same three cached rows")

        print("DSC Core | synthetic, local-only cache demo")
        print(f"First read:       {len(first)} rows; source fetch 2024-01-02 to 2024-01-03")
        print(f"Expanded read:    {len(wider)} rows; source fetch 2024-01-04 only")
        print(f"Offline replay:   {len(replay)} identical rows; no source fetch")
        print("Synthetic closes:", ", ".join(f"{x:.1f}" for x in replay["close"]))


if __name__ == "__main__":
    main()
