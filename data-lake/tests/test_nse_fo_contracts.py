"""NSE F&O contract identity, specifications, amendments and cache behaviour, offline.

Rows are synthetic (see nse_fo_fixtures); dates, tokens and circular effects mirror real NSE
events so the reviewed evidence is exercised as it is used on real files.
"""

import subprocess
import sys
import threading
from datetime import date
from decimal import Decimal

import pandas as pd
import pytest
from corporate_action_fixtures import FakeHttp
from nse_equity_fixtures import ACME, CalendarFiles, bar
from nse_fo_fixtures import (
    MASTER_COLUMNS,
    future,
    legacy_session_file,
    master_file,
    option,
    serve_cm,
    serve_day,
    serve_fo_session,
    serve_master,
    udiff_session_file,
)
from nse_fo_fixtures import fo_lake as build_fo_lake

from dsc_datalake import (
    AmbiguousIdentityError,
    CacheMissError,
    FetchFailedError,
    HistoryUnavailableError,
    SourceError,
    TemporarySourceError,
    UnknownIdentityError,
    UnresolvedContractTermsError,
    fo_notional,
    fo_premium_value,
    fo_tick_value,
    requires_delivery,
)
from dsc_datalake.datasets.fo_contract_specs import CONTRACT_COLUMNS, SPEC_COLUMNS
from dsc_datalake.datasets.nse_fo_contracts import (
    contract_id,
    contract_key,
    index_underlying_id,
    strike_paise,
)
from dsc_datalake.datasets.security_master import security_id
from dsc_datalake.sources.nse_bhavcopy import InvalidArchiveError
from dsc_datalake.sources.nse_fo_contracts import (
    master_url,
    parse_contract_master,
    parse_session_file,
    session_url,
)

MASTER = "https://nsearchives.nseindia.com/content/fo/NSE_FO_contract_"
UDIFF = "https://nsearchives.nseindia.com/content/fo/BhavCopy_NSE_FO_"
LEGACY = "https://nsearchives.nseindia.com/content/historical/DERIVATIVES/"


@pytest.fixture
def http():
    return FakeHttp()


@pytest.fixture
def fo_lake(make_lake, clock, http):
    return build_fo_lake(make_lake, clock, http)


NIFTY_OCT = future("NIFTY", "2024-10-31", token=35382, lot=25, start="2024-07-26")
NIFTY_NOV = future("NIFTY", "2024-11-28", token=35089, lot=25, start="2024-08-30")
NIFTY_DEC = future("NIFTY", "2024-12-26", token=35005, lot=25, start="2024-09-27")
BANK_OCT = future("BANKNIFTY", "2024-10-30", token=35006, lot=15, underlying_token=26009)
BANK_DEC = future("BANKNIFTY", "2024-12-24", token=35025, lot=15, underlying_token=26009)
REL_FUT = future("RELIANCE", "2024-10-31", token=40241, lot=250, settle="P", stock=True)
REL_CALL = option(
    "RELIANCE", "2024-10-31", "2960", "CE", token=42601, lot=250, settle="P", stock=True
)
REL_PUT = option(
    "RELIANCE", "2024-10-31", "2960", "PE", token=42602, lot=250, settle="P", stock=True
)
NIFTY_CALL = option("NIFTY", "2024-10-31", "24500", "CE", token=43001, lot=25)
NIFTY_PUT = option("NIFTY", "2024-10-31", "24500", "PE", token=43002, lot=25)
OCT_MARKET = [NIFTY_OCT, NIFTY_NOV, NIFTY_DEC, BANK_OCT, BANK_DEC, REL_FUT, REL_CALL, REL_PUT]
OCT_MARKET += [NIFTY_CALL, NIFTY_PUT]


def oct_25(http, contracts=OCT_MARKET):
    """Session 25-Oct-2024 (Friday) and the master generated at the end of 24-Oct."""
    serve_day(http, "2024-10-25", "2024-10-24", contracts)


# ----- Identity -----


def test_contract_id_is_the_same_in_another_process():
    key = contract_key("FUTIDX", "NIFTY", date(2024, 12, 26))
    assert key == "NSE:FO:IDX:NIFTY:FUT:2024-12-26"
    assert contract_id(key) == "fo_8d20634227385e2da36b109d2e62e0f1"
    code = (
        "from dsc_datalake.datasets.nse_fo_contracts import contract_id, contract_key;"
        "from datetime import date;"
        "print(contract_id(contract_key('OPTSTK','RELIANCE',date(2024,10,31),296000,'CE')))"
    )
    other = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    here = contract_id(contract_key("OPTSTK", "RELIANCE", date(2024, 10, 31), 296000, "CE"))
    assert other.stdout.strip() == here


@pytest.mark.parametrize(
    "value", ["44800", "44800.0", "44800.00", " 44800 ", Decimal("44800"), 44800, 44800.0, "4.48E4"]
)
def test_equivalent_strike_spellings_normalise_to_one_paise_value(value):
    assert strike_paise(value) == 4480000


@pytest.mark.parametrize(
    "value", ["0", "-5", "inf", "nan", "Infinity", "1.234", "", "abc", True, 0.1 + 0.2]
)
def test_invalid_or_sub_paise_strikes_are_refused(value):
    with pytest.raises(ValueError):
        strike_paise(value)


def test_strikes_like_167_5_compare_exactly():
    assert strike_paise("167.5") == strike_paise(167.5) == strike_paise("167.50") == 16750
    assert contract_key("OPTSTK", "TATASTEEL", date(2024, 10, 31), 16750, "CE").endswith(
        ":167.50:CE"
    )


def test_expiries_strikes_sides_and_styles_never_collide():
    expiry = date(2024, 10, 31)
    keys = {
        contract_key("FUTIDX", "NIFTY", expiry),
        contract_key("FUTIDX", "NIFTY", date(2024, 11, 28)),
        contract_key("FUTSTK", "NIFTY", expiry),
        contract_key("OPTIDX", "NIFTY", expiry, 2450000, "CE"),
        contract_key("OPTIDX", "NIFTY", expiry, 2450000, "PE"),
        contract_key("OPTIDX", "NIFTY", expiry, 2450005, "CE"),
        contract_key("OPTIDX", "NIFTY", expiry, 2450000, "CA"),
        contract_key("OPTIDX", "BANKNIFTY", expiry, 2450000, "CE"),
    }
    assert len({contract_id(k) for k in keys}) == len(keys) == 8


def test_invalid_terms_never_make_a_key():
    with pytest.raises(ValueError):
        contract_key("FUTIDX", "NIFTY", date(2024, 10, 31), 100, None)
    with pytest.raises(ValueError):
        contract_key("OPTIDX", "NIFTY", date(2024, 10, 31), None, "CE")
    with pytest.raises(ValueError):
        contract_key("OPTIDX", "NIFTY", date(2024, 10, 31), 100, "XX")
    with pytest.raises(ValueError):
        contract_key("FUTIVX", "INDIAVIX", date(2024, 10, 31))
    with pytest.raises(ValueError):
        contract_key("FUTIDX", "nifty 50", date(2024, 10, 31))


def test_index_underlyings_have_their_own_namespace():
    nifty = index_underlying_id("NIFTY")
    assert nifty.startswith("idx_") and nifty == index_underlying_id(" nifty ")
    assert nifty != index_underlying_id("BANKNIFTY")
    assert not nifty.startswith("sec_")


# ----- Parsers -----


def test_master_parser_reads_nse_layout_and_counts_what_it_leaves_out():
    day = date(2024, 10, 24)
    raw = master_file(
        [NIFTY_DEC, REL_CALL, option("RELIANCE", "2024-10-31", "167.5", "PE", token=7, stock=True)],
        deleted=2,
        raw_rows=[{"FinInstrmId": 5, "FinInstrmNm": "UNDCUR", "DelFlg": "N", "SttlmMtd": "C"}],
    )
    frame, stats = parse_contract_master(raw, day=day, url=master_url(day))
    assert stats == {"live_rows": 3, "deleted_rows": 2, "other_instruments": {"UNDCUR": 1}}
    assert len(MASTER_COLUMNS) == 150
    by_token = frame.set_index("token")
    assert by_token.loc[35005, "expiry_date"] == date(2024, 12, 26)  # 14:30 stamp, India date
    assert pd.isna(by_token.loc[35005, "strike_paise"]) and pd.isna(
        by_token.loc[35005, "option_type"]
    )
    assert by_token.loc[42601, "strike_paise"] == 296000
    assert by_token.loc[7, "contract_key"] == "NSE:FO:STK:RELIANCE:OPT:2024-10-31:167.50:PE"
    assert by_token.loc[35005, "start_date"] == date(2024, 9, 27)


@pytest.mark.parametrize(
    "mutation",
    [
        {"NewBrdLotQty": "inf"},
        {"NewBrdLotQty": "1.5"},
        {"BidIntrvl": "nan"},
        {"StrkPric": "-1"},  # an option without a strike
        {"OptnTp": "XX"},
        {"DelFlg": "Q"},
        {"XpryDt": "0"},
        {"TckrSymb": "NIFTY 50"},
    ],
)
def test_malformed_master_values_reject_the_whole_file(mutation):
    row = {
        "FinInstrmId": 1,
        "UndrlygFinInstrmId": 26000,
        "FinInstrmNm": "OPTIDX",
        "TckrSymb": "NIFTY",
        "XpryDt": 1414852200,
        "StrkPric": 2450000,
        "OptnTp": "CE",
        "PrtdToTrad": 1,
        "MinLot": 25,
        "NewBrdLotQty": 25,
        "BidIntrvl": 5,
        "StartDt": 1406419200,
        "StockNm": "NIFTY24OCT24500CE",
        "SttlmMtd": "C",
        "DelFlg": "N",
        "OptnExrcStyle": "E",
    }
    raw = master_file([], raw_rows=[dict(row, **mutation)])
    with pytest.raises(InvalidArchiveError):
        parse_contract_master(raw, day=date(2024, 10, 24), url="u")


def test_master_parser_rejects_bad_containers_and_headers():
    day = date(2024, 10, 24)
    for raw in [b"not gzip", master_file([])]:
        with pytest.raises(InvalidArchiveError):
            parse_contract_master(raw, day=day, url="u")
    import gzip

    duplicate = gzip.compress(b"FinInstrmId,FinInstrmId\n1,2\n")
    with pytest.raises(InvalidArchiveError):
        parse_contract_master(duplicate, day=day, url="u")


def test_session_parsers_read_legacy_and_udiff_identity_and_raw_prices():
    old = date(2015, 6, 25)
    raw = legacy_session_file(
        "2015-06-25",
        [NIFTY_OCT.but(expiry="2015-06-25"), REL_CALL.but(expiry="2015-06-25", side="CA")],
        extra_lines=["FUTIVX,INDIAVIX,25-Jun-2015,0,XX,10,11,9,10,10,5,1.5,100,0,25-JUN-2015,"],
    )
    frame, stats = parse_session_file(raw, day=old, file_format="legacy", url="u")
    assert stats["other_instruments"] == {"FUTIVX": 1}
    assert frame["lot_size"].isna().all() and frame["token"].isna().all()
    assert set(frame["option_type"].dropna()) == {"CA"}
    new = date(2024, 10, 25)
    frame, _ = parse_session_file(
        udiff_session_file("2024-10-25", [NIFTY_DEC, REL_CALL]),
        day=new,
        file_format="udiff",
        url="u",
    )
    assert list(frame.sort_values("token")["lot_size"]) == [25, 250]
    assert frame["actual_expiry_date"].notna().all()
    # Prices are stored raw next to identity (DSC-33); their tests are in test_nse_fo_prices.py.
    assert frame["close"].notna().all() and frame["open_interest"].notna().all()


@pytest.mark.parametrize(
    "maker",
    [
        lambda: legacy_session_file("2015-06-25", [NIFTY_OCT], trade_day="2015-06-24"),
        lambda: legacy_session_file("2015-06-25", [REL_CALL.but(strike="nan")]),
        lambda: legacy_session_file("2015-06-25", [REL_CALL.but(strike="12.345")]),
        lambda: b"not a zip",
    ],
)
def test_bad_session_files_are_rejected(maker):
    with pytest.raises(InvalidArchiveError):
        parse_session_file(maker(), day=date(2015, 6, 25), file_format="legacy", url="u")


def _seven_decimals(contract, **changes):
    """A contract as NSE wrote it on 28-Aug-2019: every number with seven decimals."""
    numbers = ("open", "high", "low", "close", "settle_price", "volume", "oi", "chg_oi")
    fields = {name: f"{float(getattr(contract, name)):.7f}" for name in numbers}
    fields["turnover"] = "1.5000000"
    return contract.but(**(fields | changes))


def test_seven_decimal_legacy_files_parse_futures_options_and_counts():
    day = date(2019, 8, 28)
    contracts = [
        _seven_decimals(
            future("BANKNIFTY", "2019-08-29"),
            strike="0.0000000",
            side="XX",
            volume="173399.0000000",
        ),
        _seven_decimals(
            future("CADILAHC", "2019-09-26", stock=True), strike="0.0000000", side="XX"
        ),
        _seven_decimals(option("IGL", "2019-08-29", "340.0000000", "CE", stock=True)),
    ]
    raw = legacy_session_file("2019-08-28", contracts)
    frame, stats = parse_session_file(raw, day=day, file_format="legacy", url="u")
    assert stats["rows"] == 3
    rows = frame.set_index("underlying_symbol")
    assert pd.isna(rows.loc["BANKNIFTY", "strike_paise"])
    assert pd.isna(rows.loc["CADILAHC", "option_type"])
    assert rows.loc["IGL", "strike_paise"] == 34000
    assert rows.loc["BANKNIFTY", "volume"] == 173399
    assert rows.loc["CADILAHC", "open_interest"] == 100


@pytest.mark.parametrize("strike", ["5.0000000", "-0", "0e0", "+0", ".0", "0.", "0.0000001"])
def test_a_future_with_a_non_zero_or_odd_strike_still_rejects(strike):
    contract = _seven_decimals(future("NIFTY", "2019-08-29"), strike=strike, side="XX")
    with pytest.raises(InvalidArchiveError):
        parse_session_file(
            legacy_session_file("2019-08-28", [contract]),
            day=date(2019, 8, 28),
            file_format="legacy",
            url="u",
        )


def test_udiff_futures_parse_as_before():
    day = date(2024, 10, 25)
    raw = udiff_session_file("2024-10-25", [NIFTY_DEC, REL_CALL])
    frame, _ = parse_session_file(raw, day=day, file_format="udiff", url="u")
    future_row = frame[frame["instrument"] == "FUTIDX"].iloc[0]
    assert pd.isna(future_row["strike_paise"]) and pd.isna(future_row["option_type"])
    assert frame[frame["instrument"] == "OPTSTK"]["strike_paise"].tolist() == [296000]


def test_url_formats_follow_nse_archives():
    assert master_url(date(2024, 2, 5)).endswith("NSE_FO_contract_05022024.csv.gz")
    assert session_url(date(2024, 1, 1)) == (
        UDIFF + "0_0_0_20240101_F_0000.csv.zip",
        "udiff",
    )
    assert session_url(date(2023, 12, 29))[0] == LEGACY + "2023/DEC/fo29DEC2023bhav.csv.zip"


# ----- Finding and resolving contracts -----


def test_finds_expired_index_futures_with_specs_from_both_files(fo_lake, http):
    oct_25(http)
    found = fo_lake.find_fo_contracts("NIFTY", "2024-10-25", instrument="FUTIDX")
    assert list(found["contract_key"]) == [
        "NSE:FO:IDX:NIFTY:FUT:2024-10-31",
        "NSE:FO:IDX:NIFTY:FUT:2024-11-28",
        "NSE:FO:IDX:NIFTY:FUT:2024-12-26",
    ]
    assert found["in_session_file"].all() and found["in_contract_master"].all()
    assert set(found["master_file_date"]) == {"2024-10-24"}
    specs = fo_lake.get_fo_contract_specs(found, "2024-10-25")
    row = specs.iloc[0]
    assert row.units_per_contract == 25 and row.lot_status == "verified_master_and_session"
    assert row.lot_evidence == "NSE/FAOP/61415"
    assert row.tick_size == Decimal("0.05") and row.settlement_method == "cash"
    assert row.value_per_price_unit == Decimal(1) and row.quote_unit == "INR per index point"
    assert row.underlying_id == index_underlying_id("NIFTY")
    assert row.underlying_status == "reviewed_index_symbol"
    assert row.expiry_calendar_status == "calendar_open_session"
    assert (
        row.expiry_rule_status == "matches_reviewed_rule" and "Thursday" in row.expiry_rule_evidence
    )
    assert row.last_trading_date == pd.Timestamp("2024-10-31")
    assert row.last_trading_time_local == pd.Timestamp("2024-10-31 15:30", tz="Asia/Kolkata")
    assert row.final_settlement_status == "not_ingested" and pd.isna(row.final_settlement_date)
    assert row.spec_status == "resolved"
    assert row.master_url == master_url(date(2024, 10, 24)) and len(row.master_sha256) == 64
    assert list(specs.columns) == SPEC_COLUMNS


def test_active_contracts_keep_source_published_future_terms(fo_lake, http, clock, monkeypatch):
    clock.set_india_time(2024, 10, 25, 23)
    long_dated = option("NIFTY", "2029-12-24", "25000", "CE", token=99, lot=25, start="2024-06-28")
    oct_25(http, OCT_MARKET + [long_dated])
    specs = fo_lake.get_fo_contract_specs(
        ["NSE:FO:IDX:NIFTY:FUT:2024-11-28", "NSE:FO:IDX:BANKNIFTY:FUT:2024-12-24", 99],
        "2024-10-25",
    ).set_index("contract_key")
    nov = specs.loc["NSE:FO:IDX:NIFTY:FUT:2024-11-28"]
    assert nov.expiry_calendar_status == "source_published_future"
    assert (
        pd.isna(nov.last_trading_date) and nov.last_trading_status == "future_session_unconfirmed"
    )
    assert nov.expiry_rule_status == "matches_reviewed_rule"
    bank = specs.loc["NSE:FO:IDX:BANKNIFTY:FUT:2024-12-24"]  # last Wednesday is Christmas
    assert bank.expiry_rule_status == "matches_reviewed_rule"
    assert "published_annual_holiday_list" in bank.expiry_rule_evidence
    far = specs.loc["NSE:FO:IDX:NIFTY:OPT:2029-12-24:25000.00:CE"]
    assert far.units_per_contract == 25 and far.spec_status == "resolved"
    assert far.expiry_calendar_status == "source_published_future"
    assert all("2029" not in url and "2025" not in url for url in fo_lake_calendar_calls(fo_lake))


def fo_lake_calendar_calls(lake):
    return lake._find("exchange_calendar")[1]._download.calls


def test_stock_futures_calls_and_puts_share_one_model(fo_lake, http):
    oct_25(http)
    serve_cm(http, "2024-10-25", [bar("RELIANCE", 2700.0, isin=ACME)])
    day = "2024-10-25"
    calls = fo_lake.find_fo_contracts("RELIANCE", day, option_type="call")
    puts = fo_lake.find_fo_contracts("RELIANCE", day, option_type="PE", strike=Decimal("2960"))
    assert list(calls["contract_key"]) == ["NSE:FO:STK:RELIANCE:OPT:2024-10-31:2960.00:CE"]
    assert list(puts["option_side"]) == ["put"] and puts["strike"].iloc[0] == Decimal("2960.00")
    assert fo_lake.find_fo_contracts("RELIANCE", day, strike="2960.05").empty
    assert list(fo_lake.find_fo_contracts("RELIANCE", day, instrument="FUTSTK")["token"]) == [40241]
    specs = fo_lake.get_fo_contract_specs(pd.concat([calls, puts]), day).set_index("option_side")
    assert specs.loc["call", "exercise_style"] == "european"
    assert specs.loc["call", "settlement_method"] == "physical"
    assert specs.loc["call", "delivery_status"] == "physical_delivery_schedule_not_ingested"
    assert specs.loc["put", "underlying_id"] == security_id(ACME)
    assert specs.loc["put", "underlying_status"] == "resolved"
    assert specs.loc["put", "underlying_basis"] == "nse_cm_bhavcopy_same_session"
    assert specs.loc["put", "quote_unit"] == "INR per share"


def test_whole_market_files_are_downloaded_once_for_every_underlying(fo_lake, http):
    oct_25(http)
    for name in ["NIFTY", "BANKNIFTY", "RELIANCE", None]:
        fo_lake.find_fo_contracts(name, "2024-10-25")
    fo_lake.get_fo_contract_specs("NSE:FO:IDX:NIFTY:FUT:2024-10-31", "2024-10-25")
    assert http.count(MASTER) == 1 and http.count(UDIFF) == 1


def test_tokens_are_dated_aliases_and_reuse_is_never_linked(fo_lake, http):
    serve_day(http, "2024-06-14", "2024-06-13", [future("BANKNIFTY", "2024-08-28", token=35089)])
    oct_25(http)
    june = fo_lake.resolve_fo_contract(35089, "2024-06-14")
    october = fo_lake.resolve_fo_contract("35089", "2024-10-25")
    assert june.contract_key == "NSE:FO:IDX:BANKNIFTY:FUT:2024-08-28"
    assert october.contract_key == "NSE:FO:IDX:NIFTY:FUT:2024-11-28"
    assert june.contract_id != october.contract_id
    assert fo_lake.resolve_fo_contract("nifty24novfut", "2024-10-25") == october
    assert fo_lake.resolve_fo_contract(october.contract_id, "2024-10-25") == october
    from dsc_datalake.datasets.fo_contract_specs import (
        alias_intervals,
        find_amendments,
        merge_observations,
    )

    frames = []
    for session, file_date in [("2024-06-14", "2024-06-13"), ("2024-10-25", "2024-10-24")]:
        master = fo_lake.get("nse_fo_contract_master", keys=file_date)
        rows = fo_lake.get("nse_fo_session_contracts", keys=session)
        frames.append(merge_observations(date.fromisoformat(session), rows, master))
    observations = pd.concat(frames, ignore_index=True)
    assert find_amendments(observations, lambda day: None).empty
    aliases = alias_intervals(observations)
    reused = aliases[(aliases["alias_type"] == "token") & (aliases["alias"] == "35089")]
    assert reused["contract_id"].nunique() == 2


def test_ambiguous_and_unknown_aliases_are_refused(fo_lake, http):
    oct_25(http, [NIFTY_OCT.but(trading_symbol="DUP"), NIFTY_NOV.but(trading_symbol="DUP")])
    with pytest.raises(AmbiguousIdentityError):
        fo_lake.resolve_fo_contract("DUP", "2024-10-25")
    with pytest.raises(UnknownIdentityError):
        fo_lake.resolve_fo_contract(12345, "2024-10-25")
    with pytest.raises(UnknownIdentityError):
        fo_lake.resolve_fo_contract("NSE:FO:IDX:NIFTY:FUT:2030-01-31", "2024-10-25")
    with pytest.raises(UnknownIdentityError):
        fo_lake.get_fo_contract_specs(["NSE:FO:IDX:NIFTY:FUT:2024-10-31", 999], "2024-10-25")


def test_stock_underlying_identity_needs_same_session_evidence(fo_lake, http):
    oct_25(http)
    key = "NSE:FO:STK:RELIANCE:FUT:2024-10-31"
    missing = fo_lake.get_fo_contract_specs(key, "2024-10-25").iloc[0]
    assert missing.underlying_id is None and missing.underlying_status == "cm_file_unavailable"
    assert "underlying_id:cm_file_unavailable" in missing.unresolved_fields
    skipped = fo_lake.get_fo_contract_specs(key, "2024-10-25", resolve_underlying=False).iloc[0]
    assert skipped.underlying_status == "not_requested"
    serve_cm(http, "2024-10-25", [bar("OTHER", 10.0, isin=ACME)])
    other = fo_lake.get_fo_contract_specs(key, "2024-10-25").iloc[0]
    assert other.underlying_status == "symbol_not_in_cm_file"
    assert "security_master" not in fo_lake.list_datasets()["dataset"].tolist()


# ----- Lot and tick rules -----


def april_2024(http, *, may_lot_on_26=25, session_lot_on_26=None):
    """NIFTY 50->25 from 26-Apr-2024 (NSE/FAOP/61415); FINNIFTY weeklies keep 40 until July."""
    may, june = (
        future("NIFTY", "2024-05-30", token=46930, lot=50, start="2024-02-01"),
        future("NIFTY", "2024-06-27", token=35004, lot=50, start="2024-03-01"),
    )
    apr = future("NIFTY", "2024-04-25", token=52222, lot=50, start="2024-01-26")
    fin = option("FINNIFTY", "2024-05-07", "22000", "CE", token=7001, lot=40, start="2024-04-26")
    fin_june = future("FINNIFTY", "2024-06-25", token=7002, lot=40, start="2024-03-27")
    serve_day(http, "2024-04-25", "2024-04-24", [apr, may, june, fin_june])
    after = [
        may.but(lot=may_lot_on_26),
        june.but(lot=25),
        future("NIFTY", "2024-07-25", token=35007, lot=25, start="2024-04-26"),
        fin,
        fin_june,
    ]
    serve_master(http, "2024-04-25", after)
    session = [
        c.but(lot=session_lot_on_26) if session_lot_on_26 and c.token == 46930 else c for c in after
    ]
    serve_fo_session(http, "2024-04-26", session)


def test_lot_revision_applies_from_its_effective_session_and_only_where_it_reaches(fo_lake, http):
    april_2024(http)
    may = "NSE:FO:IDX:NIFTY:FUT:2024-05-30"
    before = fo_lake.get_fo_contract_specs(may, "2024-04-25").iloc[0]
    after = fo_lake.get_fo_contract_specs(may, "2024-04-26").iloc[0]
    assert (before.units_per_contract, before.lot_evidence) == (50, None)
    assert (after.units_per_contract, after.lot_evidence) == (25, "NSE/FAOP/61415")
    weekly = fo_lake.get_fo_contract_specs(
        "NSE:FO:IDX:FINNIFTY:OPT:2024-05-07:22000.00:CE", "2024-04-26"
    )
    assert weekly.iloc[0].units_per_contract == 40  # new contract, but expiry before July 2024
    assert weekly.iloc[0].lot_status == "verified_master_and_session"
    changes = fo_lake.fo_contract_coverage("NIFTY", "2024-04-25", "2024-04-26").amendments
    lots = changes[changes["field"] == "units_per_contract"]
    assert sorted(lots["token"]) == [35004, 46930]
    assert set(lots["status"]) == {"reviewed"} and set(lots["boundary"]) == {"exact"}
    assert set(lots["effective_session"]) == {pd.Timestamp("2024-04-26")}
    assert set(zip(lots["before"], lots["after"], strict=True)) == {("50", "25")}


def test_a_lot_contradicting_a_reviewed_circular_is_unresolved(fo_lake, http):
    april_2024(http, may_lot_on_26=50)
    spec = fo_lake.get_fo_contract_specs("NSE:FO:IDX:NIFTY:FUT:2024-05-30", "2024-04-26")
    assert spec.iloc[0].lot_status == "conflict_with_reviewed_circular"
    assert pd.isna(spec.iloc[0].units_per_contract)
    with pytest.raises(UnresolvedContractTermsError):
        fo_notional(spec, 22000)


def test_master_and_session_lots_that_disagree_are_unresolved(fo_lake, http):
    april_2024(http, session_lot_on_26=75)
    spec = fo_lake.get_fo_contract_specs("NSE:FO:IDX:NIFTY:FUT:2024-05-30", "2024-04-26").iloc[0]
    assert spec.lot_status == "conflict_master_vs_session" and pd.isna(spec.units_per_contract)


def test_min_lot_differing_from_market_lot_warns_and_stays_unresolved(fo_lake, http, caplog):
    oct_25(http, [NIFTY_OCT.but(min_lot=50)])
    spec = fo_lake.get_fo_contract_specs("NSE:FO:IDX:NIFTY:FUT:2024-10-31", "2024-10-25").iloc[0]
    assert spec.lot_status == "conflict_min_lot_vs_market_lot"
    assert "MinLot differs" in caplog.text


def test_tick_comes_only_from_the_prior_master(fo_lake, http):
    oct_25(http, [NIFTY_OCT, REL_FUT.but(tick=1)])
    specs = fo_lake.get_fo_contract_specs([35382, 40241], "2024-10-25").set_index("token")
    assert specs.loc[40241, "tick_size"] == Decimal("0.01")
    assert specs.loc[35382, "tick_size"] == Decimal("0.05")


# ----- Expiry -----


def banknifty_march_2024(http, *, april_on_march_1="2024-04-24"):
    """NSE/FAOP/60011: BANKNIFTY re-dated to Wednesday at the end of 29-Feb-2024, same tokens."""
    bank = dict(underlying_token=26009, lot=15)
    feb = future("BANKNIFTY", "2024-02-29", token=71440, **bank)
    old = [
        feb,
        future("BANKNIFTY", "2024-03-28", token=36611, **bank),
        future("BANKNIFTY", "2024-04-25", token=52220, **bank),
    ]
    new = [
        future("BANKNIFTY", "2024-03-27", token=36611, **bank),
        future("BANKNIFTY", april_on_march_1, token=52220, **bank),
        future("BANKNIFTY", "2024-05-29", token=46923, start="2024-03-01", **bank),
    ]
    serve_day(http, "2024-02-29", "2024-02-28", old)
    serve_day(http, "2024-03-01", "2024-02-29", new)


def test_expiry_revision_is_a_new_identity_linked_by_reviewed_evidence(fo_lake, http):
    banknifty_march_2024(http)
    old = fo_lake.resolve_fo_contract(36611, "2024-02-29")
    new = fo_lake.resolve_fo_contract(36611, "2024-03-01")
    assert (old.expiry_date, new.expiry_date) == (date(2024, 3, 28), date(2024, 3, 27))
    assert old.contract_id != new.contract_id
    with pytest.raises(UnknownIdentityError):
        fo_lake.resolve_fo_contract(old.contract_key, "2024-03-01")
    changes = fo_lake.fo_contract_coverage("BANKNIFTY", "2024-02-29", "2024-03-01").amendments
    revised = changes[changes["relation"] == "expiry_revised"].set_index("token")
    assert sorted(revised.index) == [36611, 52220]
    assert revised.loc[36611, "from_contract_id"] == old.contract_id
    assert revised.loc[36611, "to_contract_id"] == new.contract_id
    assert revised.loc[36611, "evidence"] == "NSE/FAOP/60011"
    assert revised.loc[36611, "status"] == "reviewed" and revised.loc[36611, "boundary"] == "exact"


def test_expiry_rules_follow_the_rule_in_force_when_observed(fo_lake, http):
    banknifty_march_2024(http, april_on_march_1="2024-04-25")
    thursday = fo_lake.get_fo_contract_specs(36611, "2024-02-29").iloc[0]
    wednesday = fo_lake.get_fo_contract_specs(36611, "2024-03-01").iloc[0]
    assert thursday.expiry_rule_status == wednesday.expiry_rule_status == "matches_reviewed_rule"
    assert "Thursday" in thursday.expiry_rule_evidence
    assert "Wednesday" in wednesday.expiry_rule_evidence
    stale = fo_lake.get_fo_contract_specs(52220, "2024-03-01").iloc[0]
    assert stale.expiry_rule_status == "differs_from_reviewed_rule"
    assert stale.expiry_date == pd.Timestamp("2024-04-25")  # the published value is kept
    assert (
        pd.isna(stale.last_trading_date) and stale.last_trading_status == "expiry_evidence_conflict"
    )
    assert stale.expiry_conflict == "differs_from_reviewed_rule"


def test_holiday_moved_expiry_matches_the_rule_via_the_fo_calendar(fo_lake, http, clock):
    clock.set_india_time(2025, 1, 10, 20)
    serve_day(http, "2024-12-20", "2024-12-19", [BANK_DEC.but(start="2024-09-26")])
    spec = fo_lake.get_fo_contract_specs(35025, "2024-12-20").iloc[0]
    assert spec.expiry_rule_status == "matches_reviewed_rule"
    assert "fo_calendar" in spec.expiry_rule_evidence
    assert spec.last_trading_date == pd.Timestamp("2024-12-24")


def test_a_deferred_circular_never_explains_a_change(fo_lake, http, clock):
    clock.set_india_time(2025, 4, 10, 20)
    weekly = option("NIFTY", "2025-04-17", "23000", "CE", token=5, lot=75)
    serve_day(http, "2025-04-03", "2025-04-02", [weekly])
    serve_day(http, "2025-04-04", "2025-04-03", [weekly.but(expiry="2025-04-14")])
    changes = fo_lake.fo_contract_coverage("NIFTY", "2025-04-03", "2025-04-04").amendments
    row = changes[changes["field"] == "identity"].iloc[0]
    assert row.relation == "expiry_revised"
    assert row.status == "matches_deferred_circular_only" and pd.isna(row.evidence)


def test_unknown_calendar_leaves_dependent_terms_unresolved(make_lake, clock, http, caplog):
    from dsc_datalake.sources.nse_exchange_calendar import master_url as calendar_url

    files = CalendarFiles()
    files.payloads[calendar_url("trading", 2024)] = SourceError("NSE HTTP 503")
    lake = build_fo_lake(make_lake, clock, http, files)
    oct_25(http)
    spec = lake.get_fo_contract_specs("NSE:FO:IDX:NIFTY:FUT:2024-10-31", "2024-10-25").iloc[0]
    assert spec.lot_status == "session_file" and spec.units_per_contract == 25
    assert spec.tick_status == "only_in_contract_master" and pd.isna(spec.tick_size)
    assert spec.expiry_calendar_status == "calendar_unavailable"
    assert spec.expiry_rule_status == "rule_holiday_unknown"
    assert pd.isna(spec.last_trading_date) and spec.spec_status == "partially_resolved"
    assert http.count(MASTER) == 0
    assert "fo_coverage_unresolved" in caplog.text


# ----- Settlement and corporate actions -----


def test_cash_and_physical_settlement_and_unknown_delivery(fo_lake, http):
    oct_25(http)
    specs = fo_lake.get_fo_contract_specs([35382, 40241], "2024-10-25").set_index("token")
    assert requires_delivery(specs.loc[35382]) is False
    assert requires_delivery(specs.loc[40241]) is True
    serve_fo_session(http, "2023-06-01", [NIFTY_OCT.but(expiry="2023-06-29")])
    legacy = fo_lake.get_fo_contract_specs("NSE:FO:IDX:NIFTY:FUT:2023-06-29", "2023-06-01")
    row = legacy.iloc[0]
    assert row.lot_status == "not_published_in_legacy_session_file"
    assert (
        row.settlement_status == "only_in_contract_master" and row.delivery_status == "unresolved"
    )
    assert row.multiplier_status == "outside_reviewed_window"
    assert http.count(MASTER) == 1  # only 24-Oct-2024: nothing before the archive is requested
    with pytest.raises(UnresolvedContractTermsError):
        requires_delivery(legacy)
    with pytest.raises(UnresolvedContractTermsError):
        fo_notional(legacy, 18000)


def reliance_bonus(http):
    """Synthetic replica of NSE/FAOP/64728: 1:1 bonus, ex 28-Oct-2024, strikes halved, lot 500."""
    serve_day(http, "2024-10-25", "2024-10-24", [REL_FUT, REL_CALL])
    serve_day(
        http,
        "2024-10-28",
        "2024-10-25",
        [REL_FUT.but(lot=500), REL_CALL.but(strike="1480", lot=500)],
    )


def test_bonus_adjustment_keeps_before_and_after_terms(fo_lake, http):
    reliance_bonus(http)
    before = fo_lake.get_fo_contract_specs(42601, "2024-10-25").iloc[0]
    after = fo_lake.get_fo_contract_specs(42601, "2024-10-28").iloc[0]
    assert (before.strike, before.units_per_contract) == (Decimal("2960.00"), 250)
    assert (after.strike, after.units_per_contract) == (Decimal("1480.00"), 500)
    assert after.lot_evidence == "NSE/FAOP/64728" and before.contract_id != after.contract_id
    future_after = fo_lake.get_fo_contract_specs(40241, "2024-10-28").iloc[0]
    assert future_after.units_per_contract == 500
    coverage = fo_lake.fo_contract_coverage("RELIANCE", "2024-10-25", "2024-10-28")
    changes = coverage.amendments.set_index(["token", "field"])
    strike = changes.loc[(42601, "identity")]
    assert strike.relation == "strike_adjusted" and strike.status == "reviewed"
    assert strike.evidence == "NSE/FAOP/64728" and strike.effective_session == pd.Timestamp(
        "2024-10-28"
    )
    assert changes.loc[(42601, "units_per_contract"), "relation"] == "strike_adjusted"
    lot = changes.loc[(40241, "units_per_contract")]
    assert (lot.relation, lot.before, lot.after, lot.status) == (
        "same_contract",
        "250",
        "500",
        "reviewed",
    )


def test_equity_adjustment_factors_never_touch_contract_terms(fo_lake, http):
    from dsc_datalake import IncompatibleAdjustmentError, adjust_prices

    reliance_bonus(http)
    specs = fo_lake.get_fo_contract_specs(42601, "2024-10-25")
    frame = specs[["contract_key", "session_date", "expiry_date", "strike"]].rename(
        columns={"contract_key": "symbol", "session_date": "date"}
    )
    with pytest.raises(IncompatibleAdjustmentError):
        adjust_prices(frame, pd.DataFrame(), price_basis="raw", convention="split_adjusted")


# ----- Knowledge time -----


def test_known_at_hides_evidence_published_later(fo_lake, http):
    april_2024(http)
    may = "NSE:FO:IDX:NIFTY:FUT:2024-05-30"
    with pytest.raises(UnknownIdentityError, match="known at"):  # no file published yet
        fo_lake.get_fo_contract_specs(
            may, "2024-04-26", known_at="2024-04-26T09:00+05:30", replay="assume_original"
        )
    opened = fo_lake.get_fo_contract_specs(
        may, "2024-04-26", known_at="2024-04-26T09:20+05:30", replay="assume_original"
    )
    row = opened.iloc[0]
    assert (row.units_per_contract, row.lot_status) == (25, "contract_master")  # not the bhavcopy
    assert row.session_url is None and row.lot_evidence == "NSE/FAOP/61415"
    with pytest.raises(ValueError):
        fo_lake.get_fo_contract_specs(may, "2024-04-26", known_at="2024-04-26T09:20")


# ----- Failures never become coverage -----


def test_malformed_or_infinite_values_store_nothing_and_are_retried(fo_lake, http):
    serve_fo_session(http, "2024-10-25", [NIFTY_OCT])
    http.payloads[master_url(date(2024, 10, 24))] = master_file(
        [], raw_rows=[{"FinInstrmId": 1, "FinInstrmNm": "FUTIDX", "NewBrdLotQty": "inf"}]
    )
    for _ in range(2):
        with pytest.raises(FetchFailedError) as failure:
            fo_lake.find_fo_contracts("NIFTY", "2024-10-25")
        assert "2024-10-25 master" in failure.value.failures
    assert http.count(MASTER) == 2  # the failure was not cached
    assert fo_lake.summary("nse_fo_contract_master").empty
    with pytest.raises(CacheMissError):
        fo_lake.get("nse_fo_contract_master", keys="2024-10-24", cache="offline")


def test_conflicting_duplicate_contract_rows_reject_the_file(fo_lake, http):
    serve_fo_session(http, "2024-10-25", [NIFTY_OCT])
    serve_master(http, "2024-10-24", [NIFTY_OCT, NIFTY_OCT.but(token=777)])
    with pytest.raises(FetchFailedError):
        fo_lake.find_fo_contracts("NIFTY", "2024-10-25")
    assert fo_lake.summary("nse_fo_contract_master").empty


@pytest.mark.parametrize(
    "failure",
    [
        None,
        SourceError("NSE HTTP 403 for master; no coverage published"),
        TemporarySourceError("x"),
    ],
)
def test_missing_or_refused_files_on_open_days_fail(fo_lake, http, failure):
    serve_fo_session(http, "2024-10-25", [NIFTY_OCT])
    http.payloads[master_url(date(2024, 10, 24))] = failure  # None is a 404
    with pytest.raises(FetchFailedError):
        fo_lake.get_fo_contract_specs("NSE:FO:IDX:NIFTY:FUT:2024-10-31", "2024-10-25")
    assert fo_lake.summary("nse_fo_contract_master").empty


def test_a_404_is_no_contracts_only_on_a_closed_day(fo_lake, http):
    saturday = fo_lake.get("nse_fo_contract_master", keys="2024-10-26")
    assert saturday.empty and http.count(MASTER) == 1
    fo_lake.get("nse_fo_contract_master", keys="2024-10-26")
    assert http.count(MASTER) == 1
    with pytest.raises(FetchFailedError):
        fo_lake.get("nse_fo_contract_master", keys="2024-10-24")
    with pytest.raises(FetchFailedError):
        fo_lake.find_fo_contracts("NIFTY", "2023-06-01")  # legacy archive missing on a weekday


def test_history_never_falls_back_to_another_dates_file(fo_lake, http):
    serve_day(http, "2024-10-28", "2024-10-25", [NIFTY_OCT])
    with pytest.raises(FetchFailedError):
        fo_lake.find_fo_contracts("NIFTY", "2024-10-25")
    assert all("24102024" in u or "20241025" in u for u in http.calls if "/fo/" in u)


def test_dates_before_the_master_archive_are_never_requested(fo_lake, http):
    serve_fo_session(http, "2024-02-05", [NIFTY_OCT.but(expiry="2024-02-29")])
    spec = fo_lake.get_fo_contract_specs("NSE:FO:IDX:NIFTY:FUT:2024-02-29", "2024-02-05").iloc[0]
    assert spec.lot_status == "session_file" and spec.tick_status == "only_in_contract_master"
    assert http.count(MASTER) == 0
    with pytest.raises(FetchFailedError):
        fo_lake.get("nse_fo_contract_master", keys="2024-02-02")
    assert http.count(MASTER) == 0


def test_failed_refresh_keeps_the_accepted_files(fo_lake, http):
    oct_25(http)
    first = fo_lake.find_fo_contracts(None, "2024-10-25")
    http.payloads[master_url(date(2024, 10, 24))] = SourceError("NSE HTTP 500")
    with pytest.raises(FetchFailedError):
        fo_lake.find_fo_contracts(None, "2024-10-25", cache="refresh")
    again = fo_lake.find_fo_contracts(None, "2024-10-25", cache="offline")
    pd.testing.assert_frame_equal(first, again)


# ----- Cache reuse -----


def test_concurrent_callers_share_one_download(fo_lake, http):
    oct_25(http)
    errors = []

    def ask(name):
        try:
            fo_lake.find_fo_contracts(name, "2024-10-25")
        except Exception as error:  # pragma: no cover - reported below
            errors.append(error)

    threads = [threading.Thread(target=ask, args=(n,)) for n in ["NIFTY", "BANKNIFTY"] * 3]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert not errors
    assert http.count(MASTER) == 1 and http.count(UDIFF) == 1


def test_restart_reuses_coverage_offline(make_lake, clock, http):
    lake = build_fo_lake(make_lake, clock, http)
    oct_25(http)
    before = lake.get_fo_contract_specs(35382, "2024-10-25", resolve_underlying=False)
    silent = FakeHttp()
    restarted = build_fo_lake(make_lake, clock, silent)
    after = restarted.get_fo_contract_specs(
        35382, "2024-10-25", cache="offline", resolve_underlying=False
    )
    pd.testing.assert_frame_equal(before, after)
    assert silent.calls == []


def test_offline_misses_raise(fo_lake):
    with pytest.raises(CacheMissError):
        fo_lake.find_fo_contracts("NIFTY", "2024-10-25", cache="offline")


def test_today_uses_the_previous_master_before_its_own_file_is_final(fo_lake, http, clock):
    clock.set_india_time(2024, 10, 25, 12)
    oct_25(http)
    found = fo_lake.find_fo_contracts("NIFTY", "2024-10-25", instrument="FUTIDX")
    assert len(found) == 3 and not found["in_session_file"].any()
    assert http.count(UDIFF) == 0
    spec = fo_lake.get_fo_contract_specs(found, "2024-10-25").iloc[0]
    assert (
        spec.lot_status == "contract_master" and spec.terms_basis == "pre_session_contract_master"
    )
    assert fo_lake.find_fo_contracts("NIFTY", "2024-10-28").empty  # future: nothing is guessed


# ----- Pins, as_of and two-version retention -----


def test_pins_reproduce_specs_until_they_are_pruned(fo_lake, http, monkeypatch):
    oct_25(http)
    key = "NSE:FO:IDX:NIFTY:FUT:2024-10-31"
    original = fo_lake.get_fo_contract_specs(key, "2024-10-25")
    pin = fo_lake.snapshot_fo_contracts("2024-10-25", "2024-10-25")
    recorded = fo_lake.history("nse_fo_contract_master", keys="2024-10-24").iloc[0]["published_at"]
    info = fo_lake.snapshot_info(pin)
    assert info["master_files"] == ["2024-10-24"] and info["sessions"] == ["2024-10-25"]
    assert info["components"]["exchange_calendar"] is not None
    calls = len(http.calls)
    serve_master(http, "2024-10-24", [NIFTY_OCT.but(tick=10)])
    fo_lake.find_fo_contracts("NIFTY", "2024-10-25", cache="refresh")
    corrected = fo_lake.get_fo_contract_specs(key, "2024-10-25")
    assert corrected.iloc[0].tick_size == Decimal("0.10")
    pinned = fo_lake.get_fo_contract_specs(key, "2024-10-25", snapshot_id=pin)
    assert pinned.iloc[0].tick_size == Decimal("0.05")
    assert pinned.iloc[0].master_revision_id == original.iloc[0].master_revision_id
    as_of = fo_lake.get_fo_contract_specs(key, "2024-10-25", as_of=recorded)
    assert as_of.iloc[0].tick_size == Decimal("0.05")
    calls_after = len(http.calls)
    fo_lake.get_fo_contract_specs(key, "2024-10-25", snapshot_id=pin)
    assert len(http.calls) == calls_after > calls  # pinned reads never download
    with pytest.raises(ValueError):
        fo_lake.get_fo_contract_specs(key, "2024-10-28", snapshot_id=pin)
    serve_master(http, "2024-10-24", [NIFTY_OCT.but(tick=15)])
    fo_lake.find_fo_contracts("NIFTY", "2024-10-25", cache="refresh")
    fo_lake.prune("nse_fo_contract_master", "2024-10-24")
    with pytest.raises(HistoryUnavailableError):
        fo_lake.get_fo_contract_specs(key, "2024-10-25", snapshot_id=pin)
    with pytest.raises(HistoryUnavailableError):
        fo_lake.get_fo_contract_specs(key, "2024-10-25", as_of=recorded)
    import dsc_datalake.data_lake as module

    monkeypatch.setattr(module, "FO_EVIDENCE_VERSION", "another")
    with pytest.raises(ValueError, match="evidence version"):
        fo_lake.find_fo_contracts("NIFTY", "2024-10-25", snapshot_id=pin)


def test_pinning_needs_stored_files(fo_lake):
    with pytest.raises(CacheMissError):
        fo_lake.snapshot_fo_contracts("2024-10-25", "2024-10-25")


def test_as_of_before_ingestion_has_no_history(fo_lake, http):
    oct_25(http)
    fo_lake.find_fo_contracts("NIFTY", "2024-10-25")
    with pytest.raises(HistoryUnavailableError):
        fo_lake.find_fo_contracts("NIFTY", "2024-10-25", as_of="2024-10-26T00:00+05:30")


# ----- Coverage and empty results -----


def test_coverage_reports_files_contracts_aliases_and_unresolved_fields(fo_lake, http):
    serve_day(http, "2024-10-24", "2024-10-23", [NIFTY_OCT, NIFTY_NOV])
    oct_25(http, [NIFTY_OCT, NIFTY_NOV.but(trading_symbol="NIFTY24NOVFUT2")])
    coverage = fo_lake.fo_contract_coverage("NIFTY", "2024-10-24", "2024-10-27")
    sessions = coverage.sessions.set_index("date")
    assert sessions.loc["2024-10-26", "session_file_status"] == "closed"
    assert sessions.loc["2024-10-25", "master_file_date"] == "2024-10-24"
    contracts = coverage.contracts.set_index("contract_key")
    nov = contracts.loc["NSE:FO:IDX:NIFTY:FUT:2024-11-28"]
    assert nov.first_observed_session == pd.Timestamp("2024-10-24")
    assert nov.last_observed_session == pd.Timestamp("2024-10-25")
    assert nov.sessions_observed == 2 and nov.units_per_contract_seen == "25"
    assert nov.trading_symbols == "NIFTY24NOVFUT;NIFTY24NOVFUT2"
    aliases = coverage.aliases
    symbols = aliases[
        (aliases["alias_type"] == "trading_symbol") & aliases["alias"].str.startswith("NIFTY24NOV")
    ]
    assert list(symbols["first_observed_session"]) == [
        pd.Timestamp("2024-10-24"),
        pd.Timestamp("2024-10-25"),
    ]
    reasons = set(zip(coverage.unresolved["field"], coverage.unresolved["reason"], strict=True))
    assert ("final_settlement_date", "not_ingested") in reasons
    assert any("not listing" in note for note in coverage.limitations)


def test_empty_results_keep_their_columns_and_types(fo_lake, http):
    oct_25(http)
    empty = fo_lake.find_fo_contracts("ZZZZ", "2024-10-25")
    assert empty.empty and list(empty.columns) == CONTRACT_COLUMNS
    assert str(empty["strike_paise"].dtype) == "Int64"
    assert str(empty["expiry_date"].dtype).startswith("datetime64")
    coverage = fo_lake.fo_contract_coverage("ZZZZ", "2024-10-25", "2024-10-25")
    assert coverage.contracts.empty and coverage.amendments.empty and coverage.unresolved.empty
    with pytest.raises(ValueError):
        fo_lake.find_fo_contracts("NIFTY", "2024-10-25", instrument="FUTIVX")


# ----- Calculations -----

SYNTHETIC = {
    "contract_key": "synthetic future",
    "instrument": "FUTIDX",
    "units_per_contract": 50,
    "lot_status": "contract_master",
    "value_per_price_unit": Decimal(1),
    "multiplier_status": "reviewed_contract_value_rule",
    "tick_size": Decimal("0.05"),
    "tick_status": "contract_master",
    "settlement_method": "cash",
}


def test_notional_and_tick_value_arithmetic_is_exact():
    assert fo_notional(SYNTHETIC, 20000) == Decimal("1000000")
    assert fo_notional(SYNTHETIC, "20000.05", 3) == Decimal("3000007.50")
    assert fo_notional(SYNTHETIC, 20000, -2) == Decimal("-2000000")
    assert fo_tick_value(SYNTHETIC) == Decimal("2.50")
    assert fo_tick_value(SYNTHETIC, contracts=2, ticks=4) == Decimal("20.00")
    option_spec = dict(SYNTHETIC, instrument="OPTIDX")
    assert fo_premium_value(option_spec, 12.5) == Decimal("625.0")
    with pytest.raises(ValueError):
        fo_notional(option_spec, 100)  # premium x units is not underlying exposure
    with pytest.raises(ValueError):
        fo_premium_value(SYNTHETIC, 100)
    assert requires_delivery(SYNTHETIC) is False


@pytest.mark.parametrize(
    "changes",
    [
        {"lot_status": "not_published_in_legacy_session_file", "units_per_contract": None},
        {"lot_status": "conflict_with_reviewed_circular"},
        {"units_per_contract": None},
        {"multiplier_status": "outside_reviewed_window", "value_per_price_unit": None},
    ],
)
def test_calculations_refuse_unresolved_units(changes):
    spec = dict(SYNTHETIC, **changes)
    with pytest.raises(UnresolvedContractTermsError):
        fo_notional(spec, 20000)
    with pytest.raises(UnresolvedContractTermsError):
        fo_tick_value(spec)


def test_calculations_refuse_unresolved_ticks_and_bad_numbers():
    with pytest.raises(UnresolvedContractTermsError):
        fo_tick_value(dict(SYNTHETIC, tick_status="only_in_contract_master", tick_size=None))
    for price in [float("nan"), float("inf"), "inf", "abc", True]:
        with pytest.raises(ValueError):
            fo_notional(SYNTHETIC, price)
    for contracts in [1.5, True, "2"]:
        with pytest.raises(ValueError):
            fo_notional(SYNTHETIC, 100, contracts)
    with pytest.raises(UnresolvedContractTermsError):
        requires_delivery(dict(SYNTHETIC, settlement_method=None))


def test_calculations_on_lake_specs(fo_lake, http):
    oct_25(http)
    spec = fo_lake.get_fo_contract_specs(35382, "2024-10-25")
    assert fo_notional(spec, 24000, 2) == Decimal("1200000")  # 24,000 x 25 units x 2
    assert fo_tick_value(spec.iloc[0]) == Decimal("1.25")


# ----- Regressions from independent review -----


def test_expired_pinned_or_as_of_underlying_file_fails_instead_of_dropping_identity(
    fo_lake, http, clock
):
    oct_25(http)
    serve_cm(http, "2024-10-25", [bar("RELIANCE", 2700.0, isin=ACME)])
    key = "NSE:FO:STK:RELIANCE:FUT:2024-10-31"
    assert fo_lake.get_fo_contract_specs(key, "2024-10-25").iloc[0].underlying_status == "resolved"
    pin = fo_lake.snapshot_fo_contracts("2024-10-25", "2024-10-25")
    known = pd.Timestamp(clock()).isoformat()
    clock.advance(minutes=1)
    for _ in range(2):
        fo_lake.get_bhavcopy("2024-10-25", cache="refresh")
    fo_lake.prune("nse_cm_bhavcopy", "2024-10-25")
    with pytest.raises(HistoryUnavailableError):
        fo_lake.get_fo_contract_specs(key, "2024-10-25", snapshot_id=pin)
    with pytest.raises(HistoryUnavailableError):
        fo_lake.get_fo_contract_specs(key, "2024-10-25", as_of=known)
    live = fo_lake.get_fo_contract_specs(key, "2024-10-25").iloc[0]
    assert live.underlying_status == "resolved"  # the current revision is still fine


def test_expired_pinned_calendar_fails_instead_of_leaving_expiry_unverified(fo_lake, http, clock):
    oct_25(http)
    key = "NSE:FO:IDX:NIFTY:FUT:2024-10-31"
    fo_lake.get_fo_contract_specs(key, "2024-10-25")
    pin = fo_lake.snapshot_fo_contracts("2024-10-25", "2024-10-25")
    clock.advance(minutes=1)
    for _ in range(2):
        fo_lake.get_exchange_calendar("2024-01-01", "2024-12-31", cache="refresh")
    fo_lake.prune("exchange_calendar")
    with pytest.raises(HistoryUnavailableError):
        fo_lake.get_fo_contract_specs(key, "2024-10-25", snapshot_id=pin)


def test_known_at_never_uses_identity_from_that_days_later_files(fo_lake, http):
    session_only = future("NIFTY", "2025-01-30", token=36000, lot=25)
    serve_day(
        http, "2024-10-25", "2024-10-24", OCT_MARKET + [session_only], master_contracts=OCT_MARKET
    )
    serve_cm(http, "2024-10-25", [bar("RELIANCE", 2700.0, isin=ACME)])
    during = "2024-10-25T10:00+05:30"  # master loaded before the open; bhavcopies come later
    assert fo_lake.resolve_fo_contract(36000, "2024-10-25").expiry_date == date(2025, 1, 30)
    with pytest.raises(UnknownIdentityError, match="known at"):
        fo_lake.get_fo_contract_specs(
            36000, "2024-10-25", known_at=during, replay="assume_original"
        )
    spec = fo_lake.get_fo_contract_specs(
        40241, "2024-10-25", known_at=during, replay="assume_original"
    ).iloc[0]
    assert spec.underlying_status == "not_known_at" and spec.underlying_id is None
    assert spec.lot_status == "contract_master" and spec.session_url is None
    later = fo_lake.get_fo_contract_specs(40241, "2024-10-25").iloc[0]
    assert later.underlying_status == "resolved"


def test_contradictory_expiry_evidence_has_no_last_trading_date(fo_lake, http):
    oct_25(http, [NIFTY_OCT.but(actual_expiry="2024-10-30"), NIFTY_NOV])
    spec = fo_lake.get_fo_contract_specs(35382, "2024-10-25").iloc[0]
    assert spec.expiry_conflict == "actual_expiry_differs"
    assert (
        pd.isna(spec.last_trading_date) and spec.last_trading_status == "expiry_evidence_conflict"
    )
    assert spec.spec_status == "partially_resolved"
    assert "expiry_date:actual_expiry_differs" in spec.unresolved_fields
    # One token claimed by two contracts in a session (no master yet): neither is trusted.
    feb = future("NIFTY", "2024-02-29", token=55)
    serve_fo_session(http, "2024-02-02", [feb, feb.but(expiry="2024-03-28")])
    specs = fo_lake.get_fo_contract_specs(
        ["NSE:FO:IDX:NIFTY:FUT:2024-02-29", "NSE:FO:IDX:NIFTY:FUT:2024-03-28"], "2024-02-02"
    )
    assert specs["last_trading_date"].isna().all() and specs["token"].isna().all()
    assert set(specs["expiry_conflict"]) == {"token_claimed_by_another_contract"}
    with pytest.raises(AmbiguousIdentityError):
        fo_lake.resolve_fo_contract(55, "2024-02-02")


def test_an_expiry_change_the_specs_reject_is_never_reviewed(fo_lake, http):
    bank = dict(underlying_token=26009, lot=15)
    cases = {  # token: (Thursday expiry before 29-Feb-2024 EOD, re-dated expiry)
        36611: ("2024-03-28", "2024-03-26"),  # a Tuesday: not the circular's Wednesday
        36612: ("2024-05-30", "2024-06-05"),  # a Wednesday, but in June
        36613: ("2024-04-18", "2024-04-17"),  # a Wednesday, but the Ram Navami holiday
        36614: ("2024-12-26", "2024-12-24"),  # Wednesday 25-Dec is Christmas: moved back
        36615: ("2024-04-25", "2024-04-24"),  # the plain Wednesday rule
    }
    old = [future("BANKNIFTY", a, token=t, **bank) for t, (a, _) in cases.items()]
    new = [future("BANKNIFTY", b, token=t, **bank) for t, (_, b) in cases.items()]
    serve_day(http, "2024-02-29", "2024-02-28", old)
    serve_day(http, "2024-03-01", "2024-02-29", new)
    coverage = fo_lake.fo_contract_coverage("BANKNIFTY", "2024-02-29", "2024-03-01")
    rows = coverage.amendments[coverage.amendments["field"] == "identity"].set_index("token")
    assert rows.loc[36611, "detail"] == "new expiry is not the circular's weekday"
    assert rows.loc[36612, "detail"] == "moves a monthly future into another month"
    assert rows.loc[36613, "detail"] == "new expiry is a closed FO day"
    for token in (36611, 36612, 36613):
        assert rows.loc[token, "status"] == "contradicts_reviewed_circular"
        assert rows.loc[token, "evidence"] == "NSE/FAOP/60011"
    for token in (36614, 36615):
        assert rows.loc[token, "status"] == "reviewed" and pd.isna(rows.loc[token, "detail"])
    # The two outputs agree: reviewed exactly where the new contract's expiry has no conflict.
    specs = fo_lake.get_fo_contract_specs(list(cases), "2024-03-01").set_index("token")
    for token in cases:
        assert (rows.loc[token, "status"] == "reviewed") == pd.isna(
            specs.loc[token, "expiry_conflict"]
        ), token


def test_malformed_keys_naive_times_and_bad_filters_are_refused_clearly(fo_lake, http):
    oct_25(http)
    for key in [
        "NSE:FO:IDX",
        "NSE:FO:IDX:NIFTY:FUT:31-10-2024",
        "NSE:FO:STK:X:OPT:2024-10-31:5:CE",
    ]:
        with pytest.raises(ValueError, match="Malformed contract key"):
            fo_lake.resolve_fo_contract(key, "2024-10-25")
    with pytest.raises(ValueError, match="timezone-aware"):
        fo_lake.find_fo_contracts("NIFTY", "2024-10-25", as_of="2024-10-26 00:00")
    with pytest.raises(ValueError, match="option_type"):
        fo_lake.find_fo_contracts("NIFTY", "2024-10-25", option_type="XX")
    with pytest.raises(ValueError, match="Unknown instrument"):
        fo_lake.fo_contract_coverage("NIFTY", "2024-10-25", "2024-10-25", instrument="BAD")
    lower = fo_lake.find_fo_contracts("NIFTY", "2024-10-25", instrument="futidx")
    assert len(lower) == 3 and set(lower["instrument"]) == {"FUTIDX"}
    assert len(fo_lake.find_fo_contracts("NIFTY", "2024-10-25", option_type="ce")) == 1


def test_tokens_may_be_numpy_or_whole_floats(fo_lake, http):
    import numpy as np

    oct_25(http)
    expected = fo_lake.resolve_fo_contract(35382, "2024-10-25")
    assert fo_lake.resolve_fo_contract(np.int64(35382), "2024-10-25") == expected
    assert fo_lake.resolve_fo_contract(35382.0, "2024-10-25") == expected
    for bad in [35382.5, float("nan")]:
        with pytest.raises(ValueError, match="whole number"):
            fo_lake.resolve_fo_contract(bad, "2024-10-25")


def test_a_token_the_two_files_disagree_on_resolves_from_neither(fo_lake, http):
    serve_fo_session(http, "2024-10-25", [NIFTY_OCT.but(token=222)])
    serve_master(http, "2024-10-24", [NIFTY_OCT.but(token=111)])
    for token in (111, 222):
        with pytest.raises(AmbiguousIdentityError, match="disagree"):
            fo_lake.resolve_fo_contract(token, "2024-10-25")
    spec = fo_lake.get_fo_contract_specs("NSE:FO:IDX:NIFTY:FUT:2024-10-31", "2024-10-25").iloc[0]
    assert pd.isna(spec.token) and "token:conflicting_contracts_for_token" in spec.unresolved_fields


def test_calculation_inputs_numpy_signs_and_prices():
    import numpy as np

    assert fo_notional(SYNTHETIC, 100, np.int64(2)) == Decimal("10000")
    assert fo_tick_value(SYNTHETIC, contracts=np.int32(-2), ticks=np.int64(3)) == Decimal("-15.00")
    assert fo_notional(SYNTHETIC, 20000, -1) == Decimal("-1000000")  # short position
    assert fo_premium_value(dict(SYNTHETIC, instrument="OPTIDX"), 0) == Decimal("0")
    for bad in [np.float64(2.0), np.bool_(True), 2.5]:
        with pytest.raises(ValueError, match="whole number"):
            fo_notional(SYNTHETIC, 100, bad)
    for price in [0, -1]:
        with pytest.raises(ValueError, match="positive"):
            fo_notional(SYNTHETIC, price)
    with pytest.raises(ValueError, match="non-negative"):
        fo_premium_value(dict(SYNTHETIC, instrument="OPTIDX"), -0.05)


def test_value_per_point_stays_resolved_after_the_review_window(make_lake, clock, http, caplog):
    from nse_fo_fixtures import calendar_with

    files = calendar_with(2026)
    clock.set_india_time(2026, 10, 21, 23)
    lake = build_fo_lake(make_lake, clock, http, files)
    contract = future("NIFTY", "2026-10-27", token=48704, lot=65, start="2026-07-29", tick=10)
    serve_day(http, "2026-10-19", "2026-10-16", [contract])
    serve_day(http, "2026-10-21", "2026-10-19", [contract])  # 20-Oct is a holiday.
    inside = lake.get_fo_contract_specs(48704, "2026-10-19").iloc[0]
    after = lake.get_fo_contract_specs(48704, "2026-10-21").iloc[0]
    assert inside.multiplier_status == "reviewed_contract_value_rule"
    assert after.multiplier_status == "contract_value_rule_unreviewed_since_window"
    assert after.value_per_price_unit == Decimal(1) and after.spec_status == "resolved"
    assert fo_notional(after, 25000) == fo_notional(inside, 25000) == Decimal("1625000")
    assert fo_tick_value(after) == Decimal("6.50")
    assert caplog.text.count("fo_evidence_review_stale") == 1
    lake.get_fo_contract_specs(48704, "2026-10-21")
    assert caplog.text.count("fo_evidence_review_stale") == 1  # once per lake
