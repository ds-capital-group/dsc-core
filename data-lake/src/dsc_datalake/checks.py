"""Data checks: catch bad data before it is stored.

Each check returns a list of `Problem`s. A problem is either an error, which means the fetched
data is rejected and nothing is stored, or a warning, which is logged while the data is kept.

`find_problems` runs the checks every dataset gets, plus the dataset's own `checks`.
The price checks at the bottom of this file work for any dataset with
symbol, date, open, high, low, close and volume columns.
"""

from __future__ import annotations

from dataclasses import dataclass

import pandas as pd
import pyarrow as pa

from dsc_datalake.dataset import Dataset


@dataclass
class Problem:
    """Something wrong with fetched data."""

    message: str
    is_error: bool
    """True: the data is rejected. False: it's a warning and the data is kept."""
    bad_rows: pd.DataFrame
    """The rows with the problem. Empty when the problem isn't about particular rows."""


class DataCheckError(Exception):
    """Fetched data failed a check, so it was not stored."""

    def __init__(self, dataset_name: str, problems: list[Problem]):
        self.dataset_name = dataset_name
        self.problems = problems
        details = "; ".join(
            f"{problem.message} ({len(problem.bad_rows)} rows)" for problem in problems
        )
        super().__init__(f"Bad data for {dataset_name}: {details}")


def fix_column_types(frame: pd.DataFrame, dataset: Dataset) -> pd.DataFrame:
    """Return a copy of `frame` with exactly the dataset's columns, converted to the dataset's types.

    Raises DataCheckError if a column is missing or unexpected, or if a value can't be converted
    safely. This keeps pandas' own type guessing from changing what gets stored.
    """
    expected = dataset.columns.names
    missing = [column for column in expected if column not in frame.columns]
    unexpected = [column for column in frame.columns if column not in expected]
    if missing or unexpected:
        raise _error(
            dataset, f"the columns don't match: missing {missing}, unexpected {unexpected}"
        )

    frame = frame.reset_index(drop=True)
    if dataset.date_column is not None:
        frame = frame.assign(
            **{dataset.date_column: _whole_days(frame[dataset.date_column], dataset)}
        )
    try:
        table = dataset.to_table(frame, include_fetched_at=False)
    except (pa.ArrowInvalid, pa.ArrowTypeError, pa.ArrowNotImplementedError, TypeError) as error:
        raise _error(dataset, f"some values don't fit the column types: {error}") from error
    return dataset.to_frame(table)


def _whole_days(values: pd.Series, dataset: Dataset) -> pd.Series:
    """Turn the date column into midnight timestamps. Times of day and time zones are refused."""
    column = dataset.date_column
    try:
        days = pd.to_datetime(values)
    except (ValueError, TypeError) as error:
        raise _error(dataset, f"the {column} column has values that aren't dates") from error
    if days.dt.tz is not None:
        raise _error(dataset, f"the {column} column must hold plain days, without a time zone")
    has_time_of_day = days.notna() & (days != days.dt.normalize())
    if has_time_of_day.any():
        raise _error(dataset, f"some {column} values have a time of day; expected whole days")
    return days


def _error(dataset: Dataset, message: str) -> DataCheckError:
    return DataCheckError(dataset.name, [Problem(message, True, pd.DataFrame())])


def find_problems(frame: pd.DataFrame, dataset: Dataset, key: dict[str, str]) -> list[Problem]:
    """Run every check for `dataset` on rows that were fetched for `key`."""
    problems = []

    missing = frame[dataset.unique_columns].isna().any(axis=1)
    problems += _problem_if(
        missing, frame, f"some rows have no value in {dataset.unique_columns}", is_error=True
    )

    repeated = frame.duplicated(subset=dataset.unique_columns, keep=False)
    problems += _problem_if(
        repeated,
        frame,
        f"some rows appear more than once (same {dataset.unique_columns})",
        is_error=True,
    )

    for column, value in key.items():
        wrong_key = frame[column] != value
        problems += _problem_if(
            wrong_key,
            frame,
            f"some rows are for a different {column} than {value!r}",
            is_error=True,
        )

    for check in dataset.checks:
        problems += check(frame)
    return problems


def _problem_if(
    bad: pd.Series, frame: pd.DataFrame, message: str, *, is_error: bool
) -> list[Problem]:
    """Return one Problem for the rows where `bad` is True, or nothing if there are none."""
    if not bad.any():
        return []
    return [Problem(message, is_error, frame[bad])]


# ----- Checks for price datasets -----

PRICE_COLUMNS = ["open", "high", "low", "close"]

BIG_JUMP = 0.4
"""A close that moves more than this (40%) from the day before gets a warning."""


def check_prices_are_positive(frame: pd.DataFrame) -> list[Problem]:
    """Error: every price must be above zero."""
    bad = ~(frame[PRICE_COLUMNS] > 0).all(axis=1)
    return _problem_if(
        bad, frame, "prices must be above zero (some are zero, negative or missing)", is_error=True
    )


def check_high_is_not_below_low(frame: pd.DataFrame) -> list[Problem]:
    """Error: a day's high can't be below its low."""
    bad = frame["high"] < frame["low"]
    return _problem_if(bad, frame, "the high is below the low", is_error=True)


def warn_about_zero_volume(frame: pd.DataFrame) -> list[Problem]:
    """Warning: a day with no shares traded is unusual (a suspension, or missing data)."""
    bad = frame["volume"] == 0
    return _problem_if(bad, frame, "some days have zero volume", is_error=False)


def warn_about_open_or_close_outside_high_low(frame: pd.DataFrame) -> list[Problem]:
    """Warning: the open and close should sit between the day's low and high."""
    # A tiny allowance stops rounding differences from causing warnings.
    allowance = 1e-6 * frame["high"].abs()
    open_and_close = frame[["open", "close"]]
    bad = (open_and_close.max(axis=1) > frame["high"] + allowance) | (
        open_and_close.min(axis=1) < frame["low"] - allowance
    )
    return _problem_if(
        bad, frame, "the open or close is outside the day's high-low range", is_error=False
    )


def warn_about_big_jumps(frame: pd.DataFrame) -> list[Problem]:
    """Warning: the close moved more than 40% from one trading day to the next.

    Yahoo's prices already include splits and bonus issues, so a jump this big is either real
    news or bad data, and is worth a look.
    """
    ordered = frame.sort_values(["symbol", "date"])
    change = ordered.groupby("symbol")["close"].pct_change().abs()
    return _problem_if(
        change > BIG_JUMP,
        ordered,
        f"the close moved more than {BIG_JUMP:.0%} in one day",
        is_error=False,
    )
