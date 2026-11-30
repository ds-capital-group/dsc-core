import hashlib
import unittest
from datetime import date, datetime

from dsc_datalake.sources.monetary_policy import (
    Evidence,
    fed_calendar_links,
    fed_implementation,
    fed_statement,
    rbi_resolution,
)

FED = "https://www.federalreserve.gov/newsevents/pressreleases/monetary"
RBI = "https://www.rbi.org.in/Scripts/BS_PressReleaseDisplay.aspx?prid=60176"


class PolicySourceTests(unittest.TestCase):
    def test_unproven_archive_has_no_publication_clock(self):
        source = Evidence(
            FED + "20260916a.htm",
            b"<p>September 16, 2026</p>"
            b"<p>For release at 2:00 p.m. EDT</p>"
            b"<p>Set the target range to 3-3/4 to 4 percent.</p>",
        )
        row = fed_statement(source)
        self.assertIsNone(row["published_at"])
        self.assertEqual(row["timestamp_basis"], "unknown")
        self.assertEqual(row["stated_release_bound"], "2026-09-16T18:00:00+00:00")
        self.assertEqual(row["sha256"], hashlib.sha256(source.raw).hexdigest())

    def test_fed_implementation_does_not_inherit_statement_clock(self):
        source = Evidence(
            FED + "20260916a1.htm",
            b"<p>September 16, 2026</p>"
            b"<p>Effective September 17, 2026, the Federal Open Market Committee directs the Desk:"
            b" Maintain a target range of 3-3/4 to 4 percent.</p>",
        )
        row = fed_implementation(source, proven=True)
        self.assertIsNone(row["effective_at"])
        self.assertEqual(row["effective_date"], "2026-09-17")
        self.assertEqual(row["published_at"], "2026-09-17T04:00:00+00:00")
        self.assertEqual(row["value"], {"low_pct": 3.75, "high_pct": 4.0})

    def test_fed_emergency_and_mixed_fraction(self):
        source = Evidence(
            FED + "20200315a.htm",
            b"<p>March 15, 2020</p>"
            b"<p>For release at 5:00 p.m. EDT</p>"
            b"<p>Set the target range to 0 to 1/4 percent.</p>",
        )
        row = fed_statement(source, proven=True)
        self.assertEqual(row["published_at"], "2020-03-15T21:00:00+00:00")
        self.assertEqual(row["value"], {"low_pct": 0, "high_pct": 0.25})

    def test_fed_winter_dst_and_ambiguous_summary(self):
        source = Evidence(
            FED + "20250129a.htm",
            b"<p>January 29, 2025</p>"
            b"<p>For release at 2:00 p.m. EST</p><p>Set the target range to 4-1/4 to 4-1/2 percent.</p>",
        )
        self.assertEqual(
            fed_statement(source, proven=True)["published_at"], "2025-01-29T19:00:00+00:00"
        )
        self.assertRaises(
            ValueError,
            fed_statement,
            Evidence(source.url, source.raw + b" target range to 4 to 5 percent."),
        )

    def test_rbi_no_intraday_inference(self):
        source = Evidence(
            RBI,
            b"<p>Apr 09, 2025</p><h1>Resolution of the Monetary Policy Committee</h1>"
            b"<p>reduce the policy repo rate by 25 basis points to 6.00 per cent with immediate effect;"
            b" the standing deposit rate is 5.75 per cent.</p>"
            b"<p>MPC decided to change the stance from neutral to accommodative.</p>",
        )
        row = rbi_resolution(source, day=date(2025, 4, 9), proven=True)
        self.assertEqual(row["value"], 6)
        self.assertEqual(row["stance_state"], "accommodative")
        self.assertEqual(row["effective_date"], "2025-04-09")
        self.assertEqual(row["published_at"], "2025-04-09T18:30:00+00:00")

    def test_fed_rate_change_wording_and_nonbreaking_hyphen(self):
        source = Evidence(
            FED + "20260916a.htm",
            (
                b"<p>September 16, 2026</p><p>For release at 2:00 p.m. EDT</p>"
                b"<p>raise the target range for the federal funds rate by 1/4 percentage point "
                b"to 3&#8209;3/4 to 4 percent</p>"
            ),
        )
        self.assertEqual(fed_statement(source)["value"], {"low_pct": 3.75, "high_pct": 4})

    def test_fed_dissent_is_not_policy(self):
        source = Evidence(
            FED + "20241218a.htm",
            b"<p>December 18, 2024</p><p>For release at 2:00 p.m. EST</p>"
            b"<p>lower the target range for the federal funds rate by 1/4 percentage point "
            b"to 4-1/4 to 4-1/2 percent.</p><p>Voting against the action was a member "
            b"who preferred the target range for the federal funds rate at 4-1/2 to 4-3/4 percent.",
        )
        self.assertEqual(fed_statement(source)["value"], {"low_pct": 4.25, "high_pct": 4.5})

    def test_fed_in_place_correction_cannot_inherit_old_clock(self):
        source = Evidence(
            FED + "20260916a.htm",
            b"<p>September 16, 2026</p>"
            b"<p>For release at 2:00 p.m. EDT</p>"
            b"<p>Set the target range to 3-3/4 to 4 percent.</p>",
        )
        self.assertRaises(ValueError, fed_statement, source, proven=True, revision=2)
        correction = fed_statement(
            source,
            proven=True,
            revision=2,
            correction_published_at=datetime.fromisoformat("2026-09-17T10:15:00-04:00"),
            correction_evidence_url=source.url,
        )
        self.assertEqual(correction["published_at"], "2026-09-17T14:15:00+00:00")
        self.assertEqual(correction["key"], "2026-09-16")

    def test_fed_calendar_discovery_filters_and_dedupes(self):
        raw = (
            b'<a href="/newsevents/pressreleases/monetary20260916a.htm">Statement</a>'
            b'<a href="/newsevents/pressreleases/monetary20260916a.htm#html">Statement again</a>'
            b'<a href="/newsevents/pressreleases/monetary20260916a1.htm">Note</a>'
            b'<a href="/monetarypolicy/fomcminutes20260916.htm">Minutes</a>'
            b'<a href="https://example.com/newsevents/pressreleases/monetary20261028a.htm">Bad host</a>'
        )
        rows = fed_calendar_links(raw, start=date(2021, 11, 30), end=date(2026, 11, 30))
        self.assertEqual([r["kind"] for r in rows], ["fed-statement", "fed-implementation"])

    def test_fed_rejects_wrong_url_and_unusual_effective_field(self):
        source = Evidence(
            FED + "20260916a.htm",
            b"<p>September 16, 2026</p><p>Set the target range to 3-3/4 to 4 percent.</p>",
        )
        self.assertRaises(ValueError, fed_implementation, source)


if __name__ == "__main__":
    unittest.main()
