"""DSC-29: who was in an index on a given day, without today's members leaking into the past.

`dsc_datalake.datasets.index_membership` has `historical_universe`, the Dataset, and
`members(events, index_id, on, *, known_at=None)`, one row per member on `on`.

`events` has the ticket's columns: one row per membership interval `[effective_from,
effective_to)`, append-only. Ending a membership appends the same interval again with
`effective_to` set and its own `announced_at`/`available_at`, so the older row still says what
was known before. The first verified list of an index has `reason="baseline"`.
"""

import pandas as pd
import pytest
from quant_readiness_fixtures import blocked_by

from dsc_datalake import DataLake, load_registry
from dsc_datalake.datasets.index_membership import historical_universe, members

N50, NEXT50 = "NIFTY50", "NIFTYNEXT50"
BASELINE, REBALANCE, MERGER = "2024-01-01", "2024-03-28", "2024-07-11"


def event(instrument, start, end=None, *, public, index=N50, reason="scheduled_rebalance"):
    """`public` is the India date NSE announced it, at 18:00."""
    when = pd.Timestamp(f"{public} 18:00", tz="Asia/Kolkata").tz_convert("UTC")
    return {
        "index_id": index,
        "instrument_id": instrument,
        "effective_from": pd.Timestamp(start),
        "effective_to": pd.Timestamp(end) if end else pd.NaT,
        "announced_at": when,
        "available_at": when,
        "reason": reason,
    }


def events(*extra) -> pd.DataFrame:
    """A, B and C at the baseline. D replaces C at a rebalance announced a month earlier; E
    replaces B, which merges away, at a few days' notice."""
    rows = [
        event(name, BASELINE, public="2023-12-29", reason="baseline") for name in ("A", "B", "C")
    ]
    rows += [
        event("C", BASELINE, REBALANCE, public="2024-02-28"),
        event("D", REBALANCE, public="2024-02-28"),
        event("B", BASELINE, MERGER, public="2024-07-08", reason="merged_and_delisted"),
        event("E", MERGER, public="2024-07-08", reason="replacement"),
        event("X", BASELINE, public="2023-12-29", index=NEXT50, reason="baseline"),
    ]
    frame = pd.DataFrame([*rows, *extra])
    frame["effective_to"] = pd.to_datetime(frame["effective_to"])
    return frame


def names(on, *, index=N50, known_at=None, frame=None) -> list[str]:
    found = members(events() if frame is None else frame, index, on, known_at=known_at)
    assert found["instrument_id"].is_unique
    return sorted(found["instrument_id"])


@pytest.mark.parametrize(
    ("on", "expected"),
    [
        (BASELINE, ["A", "B", "C"]),
        ("2024-03-27", ["A", "B", "C"]),  # the last day before a scheduled rebalance
        (REBALANCE, ["A", "B", "D"]),  # effective_to is excluded, effective_from included
        ("2024-07-10", ["A", "B", "D"]),
        (MERGER, ["A", "D", "E"]),  # an unscheduled replacement
        ("2024-12-31", ["A", "D", "E"]),
    ],
)
def test_membership_changes_on_the_effective_date(on, expected):
    assert names(on) == expected


def test_a_delisted_member_stays_in_the_past():
    """The survivorship test: B no longer exists, and must still be in the 2024 universe."""
    assert "B" in names("2024-06-03") and "B" not in names("2024-08-01")


def test_the_answer_does_not_depend_on_row_order():
    assert names("2024-06-03", frame=events().iloc[::-1]) == ["A", "B", "D"]


def test_a_member_can_leave_and_come_back():
    back = event("C", "2024-09-30", public="2024-08-30")
    frame = events(back)
    assert "C" in names("2024-02-01", frame=frame)
    assert "C" not in names("2024-06-03", frame=frame)
    assert "C" in names("2024-09-30", frame=frame)


def test_a_later_notice_never_leaks_into_an_earlier_view():
    # On 5 July the merger wasn't public: that day's best view of 11 July still has B.
    assert names(MERGER, known_at="2024-07-05T12:00:00Z") == ["A", "B", "D"]
    assert names(MERGER, known_at="2024-07-09T00:00:00Z") == ["A", "D", "E"]


def test_an_announced_change_waits_for_its_effective_date():
    assert names("2024-03-01", known_at="2024-03-01T00:00:00Z") == ["A", "B", "C"]
    assert names(REBALANCE, known_at="2024-03-01T00:00:00Z") == ["A", "B", "D"]


def test_a_notice_counts_from_its_publication_time_not_its_date():
    before, after = "2024-07-08T17:59:00+05:30", "2024-07-08T18:00:00+05:30"
    assert "B" in names(MERGER, known_at=before)
    assert "B" not in names(MERGER, known_at=after)


@pytest.mark.parametrize(
    ("index", "on", "known_at"),
    [
        (N50, "2023-12-29", None),
        (N50, "2024-02-01", "2023-12-01T00:00:00Z"),
        ("NIFTY500", "2024-02-01", None),
    ],
    ids=["before_the_baseline", "baseline_not_public_yet", "unknown_index"],
)
def test_an_unverified_universe_raises_instead_of_using_current_members(index, on, known_at):
    frame = events()
    with pytest.raises(LookupError, match=index):
        members(frame, index, on, known_at=known_at)


def test_indices_never_mix():
    assert names("2024-06-03", index=NEXT50) == ["X"]
    # One stock may be in two indices at once.
    both = events(event("X", "2024-05-01", public="2024-04-01"))
    assert names("2024-06-03", frame=both) == ["A", "B", "D", "X"]
    assert names("2024-06-03", index=NEXT50, frame=both) == ["X"]


def _errors(frame) -> list[str]:
    checks = historical_universe.checks
    return [p.message for check in checks for p in check(frame) if p.is_error]


def test_valid_history_passes_the_datasets_checks():
    # Closing an interval, or leaving and coming back the same day, isn't an overlap.
    assert _errors(events()) == []
    assert _errors(events(event("C", REBALANCE, public="2024-03-20"))) == []


@pytest.mark.parametrize(
    "bad",
    [
        event("A", "2024-05-01", public="2024-04-01"),
        event("C", "2024-03-01", public="2024-02-20"),
        event("F", "2024-05-01", "2024-04-01", public="2024-03-01"),
    ],
    ids=["second_open_interval", "starts_before_the_first_ends", "ends_before_it_starts"],
)
def test_contradictory_memberships_are_refused(bad):
    assert _errors(events(bad))


def test_the_dataset_keeps_every_field_the_ticket_asks_for():
    assert set(events().columns) <= set(historical_universe.columns.names)


@blocked_by("DSC-29", "no verified source of historical members to build in")
def test_index_membership_is_a_built_in_dataset(tmp_path):
    ticket = {e.dataset_id for e in load_registry().values() if e.issue == "DSC-29"}
    assert ticket <= set(DataLake(root=tmp_path).list_datasets()["dataset"])


def test_a_corrected_start_date_replaces_the_wrong_one():
    wrong, right = "2024-09-10", "2024-09-03"
    fixed = events(
        event("F", wrong, public="2024-08-01"),
        event("F", wrong, wrong, public="2024-08-20", reason="corrected"),
        event("F", right, public="2024-08-20", reason="corrected"),
    )
    assert "F" in names("2024-09-05", frame=fixed)
    assert "F" not in names("2024-09-05", frame=fixed, known_at="2024-08-10T00:00Z")


def test_known_at_uses_publication_not_announcement():
    """A notice dated the 1st that reached the public on the 5th wasn't known on the 3rd."""
    late = event("F", "2024-08-02", public="2024-08-01")
    late["available_at"] = pd.Timestamp("2024-08-05 18:00", tz="Asia/Kolkata").tz_convert("UTC")
    frame = events(late)
    assert "F" not in names("2024-08-02", frame=frame, known_at="2024-08-03T00:00Z")
    assert "F" in names("2024-08-02", frame=frame, known_at="2024-08-06T00:00Z")


def test_a_withdrawn_baseline_verifies_nothing():
    early, right = "2024-01-01", "2024-06-03"
    frame = pd.DataFrame(
        [
            event("A", early, public="2023-12-29", reason="baseline"),
            event("A", early, early, public="2024-06-01", reason="corrected"),
            event("A", right, public="2024-06-01", reason="baseline"),
        ]
    )
    with pytest.raises(LookupError, match=right):
        names("2024-03-01", frame=frame)
    assert names(right, frame=frame) == ["A"]
    assert names("2024-03-01", frame=frame, known_at="2024-04-01T00:00Z") == ["A"]
