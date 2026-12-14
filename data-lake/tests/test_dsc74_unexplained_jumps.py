"""DSC-74: a price jump that NSE's action list doesn't explain goes unnoticed.

Every lake here has approved coverage, so today its rows come back `verified` however wrong
they are. The ticket doesn't say how a jump is reported, so any clear mark counts: an error, a
warning naming the stock, a `continuity_break` on the day, or earlier rows not `verified`.
"""

import json

import pandas as pd
import pytest
from corporate_action_fixtures import FakeHttp, record
from evidence_fixtures import evidence, fact
from nse_calendar_fixtures import master_json
from nse_equity_fixtures import BETA, CalendarFiles, bar, equity_lake, serve_session
from quant_readiness_fixtures import blocked_by, signals_of

from dsc_datalake.datasets.corporate_actions import CAPITAL_EVENTS, SHARE_EVENTS
from dsc_datalake.sources.nse_corporate_actions import ACTIONS_URL, ANNOUNCEMENTS_URL
from dsc_datalake.sources.nse_exchange_calendar import master_url

OLD, NEW = "INE483S01020", "INE483S01038"  # CCAVENUE's real ISINs
CCAVENUE_DAYS = ["2026-10-09", "2026-10-12", "2026-10-19", "2026-10-20"]
WEEK = ["2024-07-03", "2024-07-04", "2024-07-05", "2024-07-08", "2024-07-09"]

# name: [(day, close, NSE's published previous close, ISIN)], jump day
UNEXPLAINED = {
    # As published: NSE restated the previous close from 13.83 to 138.30.
    "ccavenue_consolidation": (
        [
            (CCAVENUE_DAYS[0], 13.90, 13.95, OLD),
            (CCAVENUE_DAYS[1], 13.83, 13.90, OLD),
            (CCAVENUE_DAYS[2], 130.05, 138.30, NEW),
            (CCAVENUE_DAYS[3], 131.00, 130.05, NEW),
        ],
        CCAVENUE_DAYS[2],
    ),
    # For ordinary splits NSE leaves the previous close alone, so only the ISIN gives it away.
    "isin_changed_previous_close_not_restated": (
        [
            (WEEK[0], 200.0, 200.0, OLD),
            (WEEK[1], 200.0, 200.0, OLD),
            (WEEK[2], 100.0, 200.0, NEW),
            (WEEK[3], 100.0, 100.0, NEW),
        ],
        WEEK[2],
    ),
    "previous_close_restated_same_isin": (
        [
            (WEEK[0], 200.0, 200.0, OLD),
            (WEEK[1], 200.0, 200.0, OLD),
            (WEEK[2], 100.0, 100.0, OLD),
            (WEEK[3], 100.0, 100.0, OLD),
        ],
        WEEK[2],
    ),
}
# Real falls, rounded: same ISIN, and NSE's previous close equals the last close.
GENUINE_FALLS = {"DHFL": (610.0, 351.0), "YESBANK": (36.8, 16.2), "ZEEL": (231.0, 156.0)}


def approved(year):
    """Link the two ISINs and approve complete share-event coverage for `year`."""
    families = sorted({*SHARE_EVENTS, *CAPITAL_EVENTS})
    link = {
        "pre_isin": OLD,
        "post_isin": NEW,
        "effective_at": f"{year}-01-01",
        "relationship": "isin_change",
    }
    census = {
        "isin": OLD,
        "sources_searched": ["issuer annual reports"],
        "years_from": year,
        "years_to": year,
        "families": families,
        "issuer_reconciliation": "share capital reconciled",
        "negative_evidence_method": "no other capital change in the annual report",
        "review_cutoff": "2026-12-01",
    }
    window = {
        "isin": OLD,
        "verified_from": f"{year}-01-01",
        "verified_through": f"{year}-12-31",
        "families": families,
        "census": "census",
    }
    return evidence(
        fact("link", "security_lineage", link),
        fact("census", "action_census", census),
        fact("cover", "action_coverage", window),
    )


@pytest.fixture
def lake_of(make_lake, clock):
    def build(rows, actions=()):
        clock.set_india_time(2026, 11, 28)
        http = FakeHttp()
        bars = {day: (close, prev, isin) for day, close, prev, isin in rows}
        # Other stocks trade on the days between, as when CCAVENUE was suspended.
        for moment in pd.bdate_range(rows[0][0], rows[-1][0]):
            day = str(moment.date())
            served = [bar("OTHER", 50.0, isin=BETA)]
            if day in bars:
                close, prev, isin = bars[day]
                served.append(bar("JUMPCO", close, prev=prev, isin=isin))
            serve_session(http, day, served)
        http.payloads[f"{ACTIONS_URL}?index=equities&symbol=JUMPCO&"] = json.dumps(
            list(actions)
        ).encode()
        http.payloads[f"{ANNOUNCEMENTS_URL}?index=equities&symbol=JUMPCO&"] = b"[]"
        files = CalendarFiles()
        for kind in ("trading", "clearing"):
            # Without a 2026 calendar its weekends would be unresolved, and nothing `verified`.
            files.payloads[master_url(kind, 2026)] = master_json([("26-Jan-2026", "Republic Day")])
        return equity_lake(
            make_lake,
            clock,
            http,
            files,
            listing={"JUMPCO": [{"series": "EQ", "isin": rows[-1][3]}]},
            equity_evidence=approved(int(rows[0][0][:4])),
        )

    return build


def adjusted(lake, rows, **options):
    return lake.get_equity_prices(
        "JUMPCO", rows[0][0], rows[-1][0], adjust="split_adjusted", **options
    )


def assert_trusted(frame):
    assert set(frame["action_coverage"]) == {"verified"}
    assert not frame["continuity_break"].any()


@blocked_by("DSC-74", "prices are never compared with the action list")
@pytest.mark.parametrize("options", [{}, {"on_unresolved": "flag"}], ids=["default", "flag"])
@pytest.mark.parametrize("case", UNEXPLAINED)
def test_an_unexplained_jump_is_never_returned_as_clean(lake_of, case, options):
    rows, jump = UNEXPLAINED[case]
    if options:
        options = options | {"on_unverified_coverage": "flag"}
    lake = lake_of(rows)
    found = signals_of(lambda: adjusted(lake, rows, **options))
    if found.error is not None or found.mentioning("JUMPCO"):
        return
    frame = found.result.set_index("date")
    before = frame[frame.index < jump]
    marked = (
        bool(frame.loc[jump, "continuity_break"]) or before["action_coverage"].ne("verified").any()
    )
    assert marked, (
        f"adj_close {frame['adj_close'].tolist()} came back verified and continuous across {jump}"
    )


# ----- These pass today and must keep passing -----


@pytest.mark.parametrize("name", GENUINE_FALLS)
def test_a_genuine_fall_does_not_block_the_series(lake_of, name):
    high, low = GENUINE_FALLS[name]
    rows = [(WEEK[0], high, high, OLD), (WEEK[1], low, high, OLD), (WEEK[2], low, low, OLD)]
    frame = adjusted(lake_of(rows), rows)  # reporting it is fine, refusing it is not
    assert_trusted(frame)
    assert frame["adj_close"].tolist() == [high, low, low]


def test_a_rounding_difference_in_the_previous_close_is_not_a_jump(lake_of):
    rows = [(WEEK[0], 100.0, 100.0, OLD), (WEEK[1], 101.0, 100.02, OLD)]
    assert_trusted(adjusted(lake_of(rows), rows))


def test_an_isin_change_without_a_price_move_is_not_a_jump(lake_of):
    rows = [(WEEK[0], 100.0, 100.0, OLD), (WEEK[1], 100.5, 100.0, NEW)]
    assert_trusted(adjusted(lake_of(rows), rows))


@pytest.mark.parametrize("isin_from", [WEEK[2], WEEK[3]], ids=["ex_date", "day_after"])
def test_a_jump_the_action_list_explains_is_not_flagged(lake_of, isin_from):
    """Like HDFCBANK in 2019, the new ISIN can appear a session after the ex-date."""
    rows = [
        (day, 200.0 if day < WEEK[2] else 100.0, 200.0 if day <= WEEK[2] else 100.0, isin)
        for day, isin in ((d, NEW if d >= isin_from else OLD) for d in WEEK)
    ]
    split = record("Bonus 1:1", "05-Jul-2024", symbol="JUMPCO", isin=OLD)
    frame = adjusted(lake_of(rows, [split]), rows)
    assert_trusted(frame)
    assert frame["adj_close"].tolist() == [100.0] * 5


@pytest.mark.parametrize("case", UNEXPLAINED)
def test_published_prices_are_never_corrected(lake_of, case):
    rows, _ = UNEXPLAINED[case]
    raw = lake_of(rows).get_equity_prices("JUMPCO", rows[0][0], rows[-1][0])
    assert raw["close"].tolist() == [close for _, close, _, _ in rows]
    assert raw["prev_close"].tolist() == [prev for _, _, prev, _ in rows]
