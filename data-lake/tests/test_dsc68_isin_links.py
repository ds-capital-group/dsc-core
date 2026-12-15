"""DSC-68: 49 stocks can't be queried by symbol across an ISIN change.

The library joins two ISINs only under an approved `security_lineage` record. 50 of the 51
changes now have one (`dsc-evidences`, reviewed 2026-12-15 against NSE's stored files). CCAVENUE's
10-for-1 consolidation is missing from NSE's action list, so it waits for the company's filing.
Session files here are synthetic, but ISINs, change dates and split ratios are the real ones.
"""

import json

import pandas as pd
import pytest
from corporate_action_fixtures import FakeHttp, record
from evidence_fixtures import evidence, fact
from nse_equity_fixtures import CalendarFiles, bar, equity_lake, serve_session
from quant_readiness_fixtures import blocked_by

from dsc_datalake import AmbiguousIdentityError, load_equity_evidence
from dsc_datalake.sources.nse_corporate_actions import ACTIONS_URL, ANNOUNCEMENTS_URL

# (symbol, old ISIN, new ISIN, last session under the old one, first session under the new one),
# read from the lake's session files, 1-Nov-2016 to 27-Nov-2026. VBL and YESBANK changed twice.
ISIN_CHANGES = [
    ("360ONE", "INE466L01020", "INE466L01038", "2023-03-01", "2023-03-02"),
    ("ADANIPOWER", "INE814H01011", "INE814H01029", "2025-09-19", "2025-09-22"),
    ("ANGELONE", "INE732I01013", "INE732I01021", "2026-02-25", "2026-02-26"),
    ("APLAPOLLO", "INE702C01019", "INE702C01027", "2020-12-15", "2020-12-16"),
    ("BAJAJFINSV", "INE918I01018", "INE918I01026", "2022-09-13", "2022-09-14"),
    ("BAJFINANCE", "INE296A01024", "INE296A01032", "2025-06-13", "2025-06-16"),
    ("BDL", "INE171Z01018", "INE171Z01026", "2024-05-24", "2024-05-27"),
    ("BEL", "INE263A01016", "INE263A01024", "2017-03-16", "2017-03-17"),
    ("BEML", "INE258A01016", "INE258A01024", "2025-10-31", "2025-11-03"),
    ("BRITANNIA", "INE216A01022", "INE216A01030", "2018-11-29", "2018-11-30"),
    ("CAMS", "INE596I01012", "INE596I01020", "2025-12-04", "2025-12-05"),
    ("CANBK", "INE476A01014", "INE476A01022", "2024-05-14", "2024-05-15"),
    ("CANFINHOME", "INE477A01012", "INE477A01020", "2017-10-12", "2017-10-13"),
    ("CCAVENUE", "INE483S01020", "INE483S01038", "2026-10-12", "2026-10-19"),
    ("CESC", "INE486A01013", "INE486A01021", "2021-09-17", "2021-09-20"),
    ("CHOLAFIN", "INE121A01016", "INE121A01024", "2019-06-14", "2019-06-17"),
    ("COCHINSHIP", "INE704P01017", "INE704P01025", "2024-01-09", "2024-01-10"),
    ("COFORGE", "INE591G01017", "INE591G01025", "2025-06-03", "2025-06-04"),
    ("CONCOR", "INE111A01017", "INE111A01025", "2018-06-26", "2018-06-27"),
    ("DIXON", "INE935N01012", "INE935N01020", "2021-03-18", "2021-03-19"),
    ("DRREDDY", "INE089A01023", "INE089A01031", "2024-10-25", "2024-10-28"),
    ("EICHERMOT", "INE066A01013", "INE066A01021", "2020-08-24", "2020-08-25"),
    ("HAL", "INE066F01012", "INE066F01020", "2023-09-27", "2023-09-28"),
    ("HDFCBANK", "INE040A01026", "INE040A01034", "2019-09-19", "2019-09-20"),
    ("ICIL", "INE483B01018", "INE483B01026", "2016-11-11", "2016-11-15"),
    ("IEX", "INE022Q01012", "INE022Q01020", "2018-10-19", "2018-10-22"),
    ("IGL", "INE203G01019", "INE203G01027", "2017-11-09", "2017-11-10"),
    ("IPCALAB", "INE571A01020", "INE571A01038", "2022-01-10", "2022-01-11"),
    ("IRB", "INE821I01014", "INE821I01022", "2023-02-21", "2023-02-22"),
    ("IRCTC", "INE335Y01012", "INE335Y01020", "2021-10-28", "2021-10-29"),
    ("JSWSTEEL", "INE019A01020", "INE019A01038", "2017-01-04", "2017-01-05"),
    ("JUBLFOOD", "INE797F01012", "INE797F01020", "2022-04-19", "2022-04-20"),
    ("KARURVYSYA", "INE036D01010", "INE036D01028", "2016-11-17", "2016-11-18"),
    ("KOTAKBANK", "INE237A01028", "INE237A01036", "2026-01-13", "2026-01-14"),
    ("LAURUSLABS", "INE947Q01010", "INE947Q01028", "2020-09-29", "2020-09-30"),
    ("MAZDOCK", "INE249Z01012", "INE249Z01020", "2024-12-26", "2024-12-27"),
    ("MCX", "INE745G01035", "INE745G01043", "2026-01-01", "2026-01-02"),
    ("NAUKRI", "INE663F01024", "INE663F01032", "2025-05-06", "2025-05-07"),
    ("NAVINFLUOR", "INE048G01018", "INE048G01026", "2017-07-19", "2017-07-20"),
    ("NBCC", "INE095N01023", "INE095N01031", "2018-04-25", "2018-04-26"),
    ("NESTLEIND", "INE239A01016", "INE239A01024", "2024-01-04", "2024-01-05"),
    ("NUVAMA", "INE531F01015", "INE531F01023", "2025-12-24", "2025-12-26"),
    ("PCJEWELLER", "INE785M01013", "INE785M01021", "2024-12-13", "2024-12-16"),
    ("PERSISTENT", "INE262H01013", "INE262H01021", "2024-03-27", "2024-03-28"),
    ("PGEL", "INE457L01011", "INE457L01029", "2024-07-09", "2024-07-10"),
    ("SHRIRAMFIN", "INE721A01013", "INE721A01047", "2025-01-09", "2025-01-10"),
    ("TATASTEEL", "INE081A01012", "INE081A01020", "2022-07-28", "2022-07-29"),
    ("VBL", "INE200M01013", "INE200M01021", "2023-06-14", "2023-06-15"),
    ("VBL", "INE200M01021", "INE200M01039", "2024-09-11", "2024-09-12"),
    ("YESBANK", "INE528G01019", "INE528G01027", "2017-09-21", "2017-09-22"),
    ("YESBANK", "INE528G01027", "INE528G01035", "2020-03-13", "2020-03-16"),
]

SPLIT = "Face Value Split (Sub-Division) - From Rs {}/- Per Share To Re 1/- Per Share"
# symbol: (ex-date, shares after for each share before, NSE's records). HDFCBANK's new ISIN
# appeared in the files one session after its ex-date.
CONTINUOUS = {
    "HDFCBANK": ("2019-09-19", 2, [SPLIT.format(2)]),
    "KOTAKBANK": ("2026-01-14", 5, [SPLIT.format(5)]),
    "BAJFINANCE": ("2025-06-16", 10, ["Bonus 4:1", SPLIT.format(2)]),
}


def change_of(symbol):
    return next(c for c in ISIN_CHANGES if c[0] == symbol)


def link(symbol, **extra):
    _, old, new, _, first_new = change_of(symbol)
    payload = {
        "pre_isin": old,
        "post_isin": new,
        "effective_at": first_new,
        "relationship": "face_value_split",
    }
    return fact(f"{symbol.lower()}_link", "security_lineage", payload, **extra)


@pytest.fixture
def lake_for(make_lake, clock):
    """A lake whose files show `symbol` splitting and changing ISIN on the real dates."""

    def build(symbol, found):
        clock.set_india_time(2026, 11, 28)
        http = FakeHttp()
        _, old, new, _, first_new = change_of(symbol)
        ex_date, ratio, subjects = CONTINUOUS[symbol]
        ex = pd.Timestamp(ex_date)
        days = [str(d.date()) for d in pd.bdate_range(ex - pd.Timedelta(days=7), periods=10)]
        for day in days:
            serve_session(
                http,
                day,
                [
                    bar(
                        symbol,
                        100.0 if day >= ex_date else 100.0 * ratio,
                        isin=new if day >= first_new else old,
                    )
                ],
            )
        http.payloads[f"{ACTIONS_URL}?index=equities&symbol={symbol}&"] = json.dumps(
            [record(s, ex.strftime("%d-%b-%Y"), symbol=symbol, isin=old) for s in subjects]
        ).encode()
        http.payloads[f"{ANNOUNCEMENTS_URL}?index=equities&symbol={symbol}&"] = b"[]"
        listing = {symbol: [{"series": "EQ", "isin": new}]}
        lake = equity_lake(
            make_lake, clock, http, CalendarFiles(), listing=listing, equity_evidence=found
        )
        return lake, days

    return build


def check_continuous(lake, days, symbol):
    _, old, new, _, _ = change_of(symbol)
    ex_date, ratio, _ = CONTINUOUS[symbol]
    raw = lake.get_equity_prices(symbol, days[0], days[-1])
    assert raw["date"].dt.strftime("%Y-%m-%d").tolist() == days
    assert set(raw["isin"]) == {old, new} and raw["lineage_id"].nunique() == 1
    assert raw["close"].tolist() == [100.0 if d >= ex_date else 100.0 * ratio for d in days]
    # Coverage approval is DSC-69; flagging keeps this test about identity only.
    adjusted = lake.get_equity_prices(
        symbol, days[0], days[-1], adjust="split_adjusted", on_unverified_coverage="flag"
    )
    assert adjusted["adj_close"].round(6).tolist() == [100.0] * len(days)
    assert not adjusted["continuity_break"].any()


def test_the_table_covers_the_49_stocks_of_the_ticket():
    assert len(ISIN_CHANGES) == 51 and len({c[0] for c in ISIN_CHANGES}) == 49


AWAITING_FILINGS = {"CCAVENUE"}


@pytest.mark.parametrize(
    "change",
    [
        pytest.param(
            c,
            marks=blocked_by("DSC-68", "the consolidation needs the company's filing")
            if c[0] in AWAITING_FILINGS
            else (),
        )
        for c in ISIN_CHANGES
    ],
    ids=lambda c: f"{c[0]}-{c[4]}",
)
def test_each_isin_change_has_a_reviewed_decision(change):
    """An approved link, or any approved record that names both ISINs and why they stay apart."""
    symbol, old, new, _, first_new = change
    decisions = [
        f
        for f in load_equity_evidence().all_facts.values()
        if (f.get("pre_isin"), f.get("post_isin")) == (old, new) and f.effect != "inert"
    ]
    assert decisions, f"{symbol}: no approved record links or separates {old} and {new}"
    for found in decisions:
        for person in (found.reviewed_by, found.approval.approved_by):
            assert "auto" not in person.lower(), f"{symbol}: approved automatically by {person}"
        if found.kind == "security_lineage":
            assert found.get("effective_at") <= first_new, f"{symbol}: link starts too late"


@pytest.mark.parametrize("symbol", CONTINUOUS)
def test_packaged_links_give_one_continuous_series(lake_for, symbol):
    lake, days = lake_for(symbol, load_equity_evidence())
    check_continuous(lake, days, symbol)


# ----- The mechanism, with records made up for the test -----


@pytest.mark.parametrize("symbol", CONTINUOUS)
def test_an_approved_link_is_all_that_is_needed(lake_for, symbol):
    lake, days = lake_for(symbol, evidence(link(symbol)))
    check_continuous(lake, days, symbol)


def test_a_link_nobody_approved_joins_nothing(lake_for):
    lake, days = lake_for("HDFCBANK", evidence(link("HDFCBANK"), approve=False))
    with pytest.raises(AmbiguousIdentityError, match="several ISINs"):
        lake.get_equity_prices("HDFCBANK", days[0], days[-1])


def test_a_link_for_one_stock_does_not_join_another(lake_for):
    lake, days = lake_for("HDFCBANK", evidence(link("KOTAKBANK")))
    with pytest.raises(AmbiguousIdentityError, match="several ISINs"):
        lake.get_equity_prices("HDFCBANK", days[0], days[-1])
