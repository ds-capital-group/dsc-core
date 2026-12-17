"""DSC-50: data_warning events counted by dataset, warning and day."""

import logging

import pandas as pd

from dsc_datalake import WarningSummary, collect_data_warnings
from dsc_datalake.cache import _rows_by_day
from dsc_datalake.checks import Problem


def record(dataset="nse_fo_session_contracts", warning="odd", key="2024-10-21", **extra):
    entry = logging.LogRecord("dsc_datalake", logging.WARNING, __file__, 1, "x", (), None)
    for name, value in {"event": "data_warning", "dataset": dataset, "key": key, **extra}.items():
        setattr(entry, name, value)
    entry.warning = warning
    return entry


def test_only_data_warnings_are_counted():
    summary = WarningSummary()
    other = record()
    other.event = "fetch_failed"
    assert not summary.add(other) and not summary
    assert summary.add(record(rows=2, rows_by_day={"2024-10-21": 2}))
    assert summary.summary()["rows"] == 2


def test_rows_count_on_each_day_they_fall_on():
    summary = WarningSummary()
    summary.add(record(key="NSE:TCS", rows=3, rows_by_day={"2024-01-02": 1, "2024-01-03": 2}))
    s = summary.summary()
    assert s["by_day"] == {"2024-01-02": 1, "2024-01-03": 2}
    assert s["worst_days"][0] == {"day": "2024-01-03", "rows": 2}


def test_a_record_without_days_counts_under_its_key_date_or_unknown():
    summary = WarningSummary()
    summary.add(record(key="2024-10-22", rows=4))
    summary.add(record(key="NSE:TCS"))  # no rows field at all: one row
    assert summary.summary()["by_day"] == {"2024-10-22": 4, "unknown": 1}


def test_a_day_far_above_the_warnings_usual_level_is_unusual():
    """How a changed file layout shows up before it causes a rejection."""
    summary = WarningSummary()
    for day, rows in [("2024-10-21", 3), ("2024-10-22", 2), ("2024-10-23", 4), ("2024-10-24", 90)]:
        summary.add(record(rows=rows, rows_by_day={day: rows}))
    summary.add(record(warning="rare", rows=50, rows_by_day={"2024-10-25": 50}))
    unusual = summary.summary()["unusual_days"]
    assert unusual == [
        {
            "dataset": "nse_fo_session_contracts",
            "warning": "odd",
            "day": "2024-10-24",
            "rows": 90,
            "usual_rows": 3.5,
        }
    ]  # "rare" fired on one day only, so it has no usual level
    assert any(line.startswith("  Unusual: 2024-10-24") for line in summary.lines())


def test_a_small_spike_is_not_unusual():
    summary = WarningSummary()
    for day, rows in [("2024-10-21", 1), ("2024-10-22", 1), ("2024-10-23", 1), ("2024-10-24", 6)]:
        summary.add(record(rows=rows, rows_by_day={day: rows}))
    assert summary.summary()["unusual_days"] == []  # below min_rows


def test_bad_rows_are_counted_by_their_date():
    dataset = type("D", (), {"date_column": "date"})()
    rows = pd.DataFrame({"date": pd.to_datetime(["2024-01-03", "2024-01-02", "2024-01-03"])})
    assert _rows_by_day(Problem("odd", False, rows), dataset) == {"2024-01-02": 1, "2024-01-03": 2}
    assert _rows_by_day(Problem("odd", False, rows.iloc[:0]), dataset) == {}
    undated = type("D", (), {"date_column": None})()
    assert _rows_by_day(Problem("odd", False, rows), undated) == {}


def test_collect_data_warnings_counts_what_the_library_logs_and_still_logs_it(caplog):
    library = logging.getLogger("dsc_datalake")
    with caplog.at_level(logging.WARNING, logger="dsc_datalake"):
        with collect_data_warnings() as summary:
            library.warning(
                "data_warning: x",
                extra={
                    "event": "data_warning",
                    "dataset": "d",
                    "key": "2024-10-21",
                    "warning": "odd",
                    "rows": 1,
                    "rows_by_day": {"2024-10-21": 1},
                },
            )
        library.warning("after", extra={"event": "data_warning", "dataset": "d", "warning": "odd"})
    assert summary.summary()["messages"] == 1  # only inside the block
    assert "data_warning: x" in caplog.text
