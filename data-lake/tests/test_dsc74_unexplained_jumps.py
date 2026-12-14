"""DSC-74: a price jump that NSE's action list doesn't explain goes unnoticed.

Every lake here has approved coverage, so only the jump itself can
keep its rows from being `verified`. The ticket doesn't say how a jump is reported, so any clear mark counts: an error, a
warning naming the stock, a `continuity_break` on the day, or earlier rows not `verified`.
"""

import json

import pandas as pd
import pytest
from corporate_action_fixtures import FakeHttp, record
from evidence_fixtures import evidence, fact
from nse_calendar_fixtures import master_json
from nse_equity_fixtures import BETA, CalendarFiles, bar, equity_lake, serve_session
from quant_readiness_fixtures import signals_of

from dsc_datalake import ActionCoverageWarning, UnresolvedAdjustmentError
from dsc_datalake.datasets.adjustment_factors import FACTOR_COLUMNS
from dsc_datalake.datasets.corporate_actions import CAPITAL_EVENTS, SHARE_EVENTS
from dsc_datalake.datasets.price_jumps import unexplained_jumps, unlisted_gaps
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
    def build(rows, actions=(), *, reviewed=True):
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
            equity_evidence=approved(int(rows[0][0][:4])) if reviewed else evidence(),
        )

    return build


def adjusted(lake, rows, **options):
    return lake.get_equity_prices(
        "JUMPCO", rows[0][0], rows[-1][0], adjust="split_adjusted", **options
    )


def assert_trusted(frame):
    assert set(frame["action_coverage"]) == {"verified"}
    assert not frame["continuity_break"].any()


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


# ----- No false alarms -----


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


# ----- Edges of the rule -----


def jump_days(lake, rows) -> list[str]:
    frame = adjusted(lake, rows, on_unresolved="flag", on_unverified_coverage="flag")
    return frame.loc[frame["continuity_break"], "date"].dt.strftime("%Y-%m-%d").tolist()


def test_a_jump_raises_and_is_named_by_default(lake_of):
    rows, jump = UNEXPLAINED["previous_close_restated_same_isin"]
    with pytest.raises(UnresolvedAdjustmentError, match=f"{jump} unexplained_price_jump"):
        adjusted(lake_of(rows), rows)


def test_only_rows_before_the_jump_lose_coverage(lake_of):
    rows, jump = UNEXPLAINED["ccavenue_consolidation"]
    frame = adjusted(lake_of(rows), rows, on_unresolved="flag", on_unverified_coverage="flag")
    assert frame["action_coverage"].tolist() == ["unverified"] * 2 + ["verified"] * 2
    assert frame["coverage_reason"].iloc[0] == f"unexplained_price_jump:{jump}"


def test_a_genuine_rise_across_an_isin_change_is_not_a_jump(lake_of):
    """YESBANK, 13 to 16-Mar-2020: a new ISIN and a real 45% rise after its rescue."""
    rows = [(WEEK[0], 25.55, 25.55, OLD), (WEEK[1], 37.1, 25.55, NEW)]
    assert_trusted(adjusted(lake_of(rows), rows))


def test_the_first_bar_is_not_compared(lake_of):
    rows = [(WEEK[0], 100.0, 1000.0, OLD), (WEEK[1], 101.0, 100.0, OLD)]
    assert jump_days(lake_of(rows), rows) == []


@pytest.mark.parametrize("published", [0, ""])
def test_a_missing_previous_close_is_not_a_jump(lake_of, published):
    rows = [(WEEK[0], 100.0, 100.0, OLD), (WEEK[1], 101.0, published, OLD)]
    assert jump_days(lake_of(rows), rows) == []


def test_a_moderate_difference_after_an_absence_is_not_a_jump(lake_of):
    """It may have traded in a series that wasn't asked for, so its last close isn't here."""
    rows = [(WEEK[0], 100.0, 100.0, OLD), (WEEK[3], 88.0, 88.0, OLD)]
    assert jump_days(lake_of(rows), rows) == []


def test_a_previous_close_restated_for_a_dividend_is_explained(lake_of):
    """Split-adjusted prices skip dividends, but the dividend still explains the restatement."""
    rows = [(WEEK[0], 100.0, 100.0, OLD), (WEEK[1], 80.0, 80.0, OLD)]
    special = record("Special Dividend - Rs 20 Per Share", "04-Jul-2024", symbol="JUMPCO", isin=OLD)
    assert jump_days(lake_of(rows, [special]), rows) == []


def test_a_listed_event_of_the_wrong_size_does_not_explain_a_jump(lake_of):
    rows = [(WEEK[0], 100.0, 100.0, OLD), (WEEK[1], 1000.0, 1000.0, NEW)]
    small = record("Dividend - Rs 2 Per Share", "04-Jul-2024", symbol="JUMPCO", isin=OLD)
    assert jump_days(lake_of(rows, [small]), rows) == [WEEK[1]]


def test_an_already_unresolved_event_is_reported_once(lake_of):
    rows, jump = UNEXPLAINED["previous_close_restated_same_isin"]
    demerger = record("Demerger", "05-Jul-2024", symbol="JUMPCO", isin=OLD)
    with pytest.raises(UnresolvedAdjustmentError) as refused:
        adjusted(lake_of(rows, [demerger]), rows)
    assert refused.value.events["entitlement_type"].tolist() == ["demerger"]


@pytest.mark.parametrize(("restated", "found"), [(94.0, True), (96.0, False)])
def test_the_restatement_limit_is_five_percent(lake_of, restated, found):
    rows = [(WEEK[0], 100.0, 100.0, OLD), (WEEK[1], restated, restated, OLD)]
    assert jump_days(lake_of(rows), rows) == ([WEEK[1]] if found else [])


@pytest.mark.parametrize(
    ("close", "found"), [(74.0, True), (76.0, False), (149.0, False), (151.0, True)]
)
def test_the_limits_of_a_move_across_an_isin_change(lake_of, close, found):
    rows = [(WEEK[0], 100.0, 100.0, OLD), (WEEK[1], close, 100.0, NEW)]
    assert jump_days(lake_of(rows), rows) == ([WEEK[1]] if found else [])


def test_a_large_restatement_after_an_absence_is_a_jump(lake_of):
    rows = [(WEEK[0], 100.0, 100.0, OLD), (WEEK[3], 1000.0, 1000.0, OLD)]
    assert jump_days(lake_of(rows), rows) == [WEEK[3]]


def test_a_restatement_after_an_unread_session_is_left_to_coverage():
    """The last trade may be in the unread file, so the difference proves nothing."""
    bars = pd.DataFrame(
        {
            "date": pd.to_datetime([WEEK[0], WEEK[2]]),
            "open": [100.0, 50.0],
            "close": [100.0, 50.0],
            "prev_close": [100.0, 50.0],
            "isin": [OLD, OLD],
            "quality_flags": ["", "after_unverified_session"],
        }
    )
    factors = pd.DataFrame(columns=FACTOR_COLUMNS)
    assert unexplained_jumps(bars, factors, symbol="X").empty
    bars["quality_flags"] = ""
    assert len(unexplained_jumps(bars, factors, symbol="X")) == 1


# ----- Events NSE left off its list that look like a real fall -----


BONUS_FALL = [
    (WEEK[0], 200.0, 200.0, OLD),
    (WEEK[1], 100.0, 200.0, OLD),
    (WEEK[2], 100.0, 100.0, OLD),
]


@pytest.fixture
def unreviewed(lake_of):
    """The same lake without approved coverage, as for every real stock today."""

    def build(rows, actions=()):
        return lake_of(rows, actions, reviewed=False)

    return build


def missed(frame) -> list[str]:
    marked = frame["quality_flags"].str.contains("possible_missed_action")
    return frame.loc[marked, "date"].dt.strftime("%Y-%m-%d").tolist()


def test_a_fall_that_may_be_an_unlisted_bonus_warns(unreviewed):
    """NSE doesn't restate the previous close for a bonus, so it can't be told from a crash."""
    lake = unreviewed(BONUS_FALL)
    with pytest.warns(ActionCoverageWarning, match=f"JUMPCO on {WEEK[1]}"):
        frame = adjusted(lake, BONUS_FALL)
    assert missed(frame) == [WEEK[1]] and not frame["continuity_break"].any()
    found = signals_of(lambda: adjusted(lake, BONUS_FALL, on_unverified_coverage="flag"))
    assert missed(found.result) == [WEEK[1]] and not found.mentioning("overnight")


def test_a_bonus_listed_on_the_right_day_does_not_warn(unreviewed):
    bonus = record("Bonus 1:1", "04-Jul-2024", symbol="JUMPCO", isin=OLD)
    found = signals_of(lambda: adjusted(unreviewed(BONUS_FALL, [bonus]), BONUS_FALL))
    assert missed(found.result) == [] and not found.mentioning("overnight")


def test_a_bonus_listed_on_the_wrong_day_warns_on_both(unreviewed):
    bonus = record("Bonus 1:1", "05-Jul-2024", symbol="JUMPCO", isin=OLD)
    found = signals_of(lambda: adjusted(unreviewed(BONUS_FALL, [bonus]), BONUS_FALL))
    assert missed(found.result) == [WEEK[1], WEEK[2]]


@pytest.mark.parametrize(("close", "warns"), [(76.0, False), (75.0, True), (124.0, False)])
def test_the_limit_for_an_unlisted_move(unreviewed, close, warns):
    rows = [(WEEK[0], 100.0, 100.0, OLD), (WEEK[1], close, 100.0, OLD)]
    assert bool(missed(adjusted(unreviewed(rows), rows))) is warns


def test_reviewed_stocks_are_not_warned_about_real_falls(lake_of):
    assert missed(adjusted(lake_of(BONUS_FALL), BONUS_FALL)) == []


def test_an_event_outside_the_convention_still_explains_a_gap():
    """Split-adjusted prices leave rights alone on purpose, so the fall isn't a surprise."""
    bars = pd.DataFrame(BONUS_FALL, columns=["date", "close", "prev_close", "isin"])
    bars = bars.assign(date=pd.to_datetime(bars["date"]), open=bars["close"], quality_flags="")
    rights = pd.DataFrame(
        [
            {
                "ex_date": pd.Timestamp(WEEK[1]),
                "entitlement_type": "rights",
                "status": "not_in_convention",
                "in_convention": False,
            }
        ]
    ).reindex(columns=FACTOR_COLUMNS)
    assert unlisted_gaps(bars, rights) == []
    assert unlisted_gaps(bars, rights.iloc[:0]) == [pd.Timestamp(WEEK[1])]
