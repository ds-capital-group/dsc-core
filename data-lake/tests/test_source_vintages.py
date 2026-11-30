import unittest
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from dsc_datalake.macro_staging import read_policy, stage_policy
from dsc_datalake.source_vintages import Vintage, date_upper_bound, evidence_digest, select_vintages

DAY1 = datetime(2026, 9, 16, 18, tzinfo=UTC)
DAY10 = DAY1 + timedelta(days=9)
PIN = DAY10 + timedelta(days=15)
URL = "https://www.federalreserve.gov/fixture"
KEY = ("policy_target", "meeting")


def row(revision=1, value="3.75", *, basis="exact", observed=None, effective=None, withdrawn=False):
    publication = DAY1 if revision == 1 else DAY10
    if basis == "unknown":
        publication = None
    capture = observed or publication or DAY10
    return Vintage(
        *KEY,
        revision,
        value,
        evidence_digest((value or "withdrawn").encode()),
        publication,
        basis,
        capture,
        capture,
        capture,
        effective,
        None,
        withdrawn,
    )


def replay(rows, decision, *, pin=PIN, clock="public", effective=False):
    return select_vintages(
        rows, decision_at=decision, dataset_as_of=pin, clock=clock, require_effective=effective
    )


class VintageTests(unittest.TestCase):
    def test_day_seven_does_not_get_day_ten_revision(self):
        first, second = row(), row(2, "4.00")
        self.assertEqual(replay([second, first], DAY1 + timedelta(days=6))[KEY], first)
        self.assertEqual(replay([first, second], DAY10)[KEY], second)
        self.assertEqual(replay([first, second], DAY10, pin=DAY1)[KEY], first)
        self.assertEqual(replay([first, second], DAY1), replay([first], DAY1))

    def test_unknown_source_date_is_not_a_historical_vintage(self):
        unknown = row(basis="unknown")
        self.assertEqual(replay([unknown], DAY10), {})
        self.assertEqual(replay([unknown], DAY10, clock="observed")[KEY], unknown)

    def test_historical_public_does_not_claim_operational_availability(self):
        backfill = row(observed=DAY10)
        self.assertIn(KEY, replay([backfill], DAY1))
        self.assertNotIn(KEY, replay([backfill], DAY1, clock="observed"))

    def test_withdrawal_and_scheduled_state_do_not_fall_back(self):
        first = row(effective=DAY1)
        self.assertEqual(replay([first, row(2, None, withdrawn=True)], DAY10), {})
        scheduled = row(2, "4.00", effective=DAY10 + timedelta(days=1))
        self.assertEqual(replay([first, scheduled], DAY10, effective=True), {})
        self.assertIn(KEY, replay([first, scheduled], DAY10))

    def test_date_only_is_upper_bound_not_release_instant(self):
        for indian_day in [date(2022, 5, 4), date(2026, 11, 30)]:
            self.assertEqual(date_upper_bound(indian_day, "Asia/Kolkata").hour, 18)
            self.assertEqual(date_upper_bound(indian_day, "Asia/Kolkata").minute, 30)
        self.assertEqual(date_upper_bound(date(2026, 3, 7), "America/New_York").hour, 5)
        self.assertEqual(date_upper_bound(date(2026, 3, 8), "America/New_York").hour, 4)

    def test_stage_parquet_and_reject_conflicting_reedition(self):
        with TemporaryDirectory(dir=Path.cwd()) as directory:
            root = Path(directory)
            first, second = row(), row(2, "4.00")
            self.assertTrue(stage_policy(root, first, URL, b"3.75"))
            self.assertTrue(stage_policy(root, second, URL, b"4.00"))
            self.assertFalse(stage_policy(root, row(observed=DAY10), URL, b"3.75"))
            with self.assertRaisesRegex(ValueError, "conflicting immutable"):
                stage_policy(root, row(2, "5.00"), URL, b"5.00")
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                stage_policy(root, row(3, "4.25"), URL, b"bad")
            self.assertEqual(replay(read_policy(root), DAY1)[KEY], first)
            self.assertEqual(replay(read_policy(root), DAY10)[KEY], second)

    def test_inconsistent_or_naive_clock_rejected(self):
        with self.assertRaisesRegex(ValueError, "timezone"):
            replay([row()], datetime(2026, 1, 1))
        with self.assertRaisesRegex(ValueError, "publication cannot follow"):
            row(2, "4.00", observed=DAY1)
