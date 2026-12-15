"""NSE F&O daily prices: session-file parsing and checks, bars, queries, coverage and pins, offline.

Rows are synthetic (see nse_fo_fixtures). Values that matter mirror what the DSC-33 probe found in
real files: untraded rows with zero OHLC and a carried-forward close, open interest in underlying
units, legacy turnover in lakhs, and expiring options whose settlement field holds the
underlying's settlement price (2024) or 0 (2015).
"""

import hashlib
import json
from dataclasses import replace
from datetime import date
from decimal import Decimal

import numpy as np
import pandas as pd
import pytest
from corporate_action_fixtures import FakeHttp
from evidence_fixtures import evidence, fact
from nse_equity_fixtures import ACME, bar
from nse_fo_fixtures import (
    calendar_with,
    calendar_with_2023,
    future,
    legacy_session_file,
    option,
    serve_cm,
    serve_day,
    serve_fo_session,
    serve_master,
    udiff_session_file,
)
from nse_fo_fixtures import fo_lake as build_fo_lake

from dsc_datalake import (
    CacheMissError,
    FetchFailedError,
    HistoryUnavailableError,
    PriceQualityError,
    UnknownIdentityError,
    fo_contract_id,
    fo_notional,
)
from dsc_datalake.datasets.fo_contract_specs import CONTRACT_COLUMNS, SPEC_COLUMNS
from dsc_datalake.datasets.nse_equity_prices import SESSION_COLUMNS
from dsc_datalake.datasets.nse_fo_contracts import (
    IDENTITY_VERSION,
    check_session_prices,
    nse_fo_session_contracts,
)
from dsc_datalake.datasets.nse_fo_prices import (
    FO_BAR_COLUMNS,
    FO_BAR_SCHEMA,
    FO_UNITS,
    SPEC_JOIN_COLUMNS,
    build_fo_bars,
)
from dsc_datalake.evidence.manifest import EvidenceError
from dsc_datalake.sources.nse_bhavcopy import InvalidArchiveError
from dsc_datalake.sources.nse_fo_contracts import parse_session_file

SESSION = "nse_fo_session_contracts"
BHAVCOPY = "BhavCopy_NSE_FO_"


def session_calls(http) -> list[str]:
    return [url for url in http.calls if BHAVCOPY in url or "/DERIVATIVES/" in url]


@pytest.fixture
def http():
    return FakeHttp()


@pytest.fixture
def fo_lake(make_lake, clock, http):
    return build_fo_lake(make_lake, clock, http)


NIFTY_OCT = future("NIFTY", "2024-10-31", token=35382, lot=25, start="2024-07-26")
NIFTY_CALL = option("NIFTY", "2024-10-31", "24500", "CE", token=43001, lot=25)
NIFTY_PUT = option("NIFTY", "2024-10-31", "24500", "PE", token=43002, lot=25)
REL_FUT = future("RELIANCE", "2024-10-31", token=40241, lot=250, settle="P", stock=True)
NIFTY_OCT_KEY = "NSE:FO:IDX:NIFTY:FUT:2024-10-31"
REL_FUT_KEY = "NSE:FO:STK:RELIANCE:FUT:2024-10-31"


def udiff(contracts, day="2024-10-25"):
    raw = udiff_session_file(day, contracts)
    return parse_session_file(raw, day=date.fromisoformat(day), file_format="udiff", url="u")[0]


def legacy(contracts, day="2015-06-25"):
    raw = legacy_session_file(day, contracts)
    return parse_session_file(raw, day=date.fromisoformat(day), file_format="legacy", url="u")[0]


# ----- Parsing the session file -----


def test_udiff_parser_keeps_raw_prices_settlement_oi_and_counts():
    traded = NIFTY_OCT.but(
        open="24000.50", high="24100.00", low="23950.05", close="24050.25", last="24051.00",
        prev="23990.00", underlying_price="24010.40", settle_price="24049.80", oi="1250",
        chg_oi="-75", volume="321", turnover="192600000.50", trades="290",
    )  # fmt: skip
    row = udiff([traded]).iloc[0]
    assert (row.open, row.high, row.low, row.close) == (24000.5, 24100.0, 23950.05, 24050.25)
    assert (row["last"], row.prev_close) == (24051.0, 23990.0)
    assert (row.settlement_price, row.underlying_price) == (24049.8, 24010.4)
    assert (row.volume, row.trades, row.open_interest, row.change_in_oi) == (321, 290, 1250, -75)
    assert row.turnover == 192600000.5


def test_legacy_parser_keeps_settle_pr_and_leaves_udiff_only_fields_null():
    row = legacy([NIFTY_OCT.but(expiry="2015-06-25", settle_price="8370.5", turnover="12.34")])
    row = row.iloc[0]
    assert (row.open, row.high, row.low, row.close) == (10.0, 11.0, 9.0, 10.0)
    assert row.settlement_price == 8370.5 and row.turnover == 12.34
    assert (row.volume, row.open_interest, row.change_in_oi) == (5, 100, 0)
    for column in ("last", "prev_close", "underlying_price", "trades"):
        assert pd.isna(row[column]), column


def test_blank_fields_stay_null_and_zero_stays_zero_in_storage():
    blank = NIFTY_OCT.but(open="", settle_price="", oi="", volume="")
    zero = NIFTY_CALL.but(open="0.00", high="0.00", low="0.00", settle_price="0.00", volume="0")
    frame = udiff([blank, zero]).set_index("instrument")
    assert pd.isna(frame.loc["FUTIDX", "open"]) and pd.isna(frame.loc["FUTIDX", "settlement_price"])
    assert pd.isna(frame.loc["FUTIDX", "open_interest"]) and pd.isna(frame.loc["FUTIDX", "volume"])
    assert frame.loc["OPTIDX", "open"] == 0.0 and frame.loc["OPTIDX", "settlement_price"] == 0.0
    assert frame.loc["OPTIDX", "volume"] == 0


def test_negative_change_in_oi_parses():
    assert legacy([NIFTY_OCT.but(expiry="2015-06-25", chg_oi="-443820")]).change_in_oi[0] == -443820


def test_price_exponent_is_accepted():
    assert udiff([NIFTY_OCT.but(close="2.405e4")]).close[0] == 24050.0


WHOLE_COUNTS = [
    ("volume", "0.0", "volume", 0),  # 2005 files write untraded rows' counts like this
    ("oi", "100.00", "open_interest", 100),
    ("chg_oi", "-75.0", "change_in_oi", -75),
    ("trades", "3.0", "trades", 3),
]


@pytest.mark.parametrize(("field", "text", "column", "value"), WHOLE_COUNTS)
def test_whole_counts_written_as_decimals_parse_as_integers(field, text, column, value):
    assert udiff([NIFTY_OCT.but(**{field: text})])[column][0] == value
    if field != "trades":  # legacy files don't carry trades
        parsed = legacy([NIFTY_OCT.but(expiry="2015-06-25", **{field: text})])
        assert parsed[column][0] == value and str(parsed[column].dtype) == "Int64"


def test_identity_fields_stay_strict_about_decimals():
    with pytest.raises(InvalidArchiveError):
        udiff([NIFTY_OCT.but(lot="25.0")])  # a lot is a term, not a count


def parse_legacy(day, contracts, **options):
    raw = legacy_session_file(day, contracts, **options)
    return parse_session_file(raw, day=date.fromisoformat(day), file_format="legacy", url="u")[0]


def test_2005_header_spelling_optiontype_is_an_exact_alias():
    call = option("NIFTY", "2005-06-30", "2100", "CE")
    frame = parse_legacy(
        "2005-06-01", [future("NIFTY", "2005-06-30"), call], option_header="OPTIONTYPE"
    )
    assert frame["option_type"].tolist()[1] == "CE" and pd.isna(frame["option_type"].iloc[0])


def test_both_option_header_spellings_in_one_file_reject_it():
    import io
    import zipfile

    text = legacy_session_file("2005-06-01", [future("NIFTY", "2005-06-30")])
    with zipfile.ZipFile(io.BytesIO(text)) as archive:
        name = archive.namelist()[0]
        body = archive.read(name).decode()
    lines = body.splitlines()
    lines[0] = lines[0].replace("OPTION_TYP,", "OPTION_TYP,OPTIONTYPE,")
    lines[1:] = [line.replace(",XX,", ",XX,XX,") for line in lines[1:]]
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(name, "\n".join(lines) + "\n")
    with pytest.raises(InvalidArchiveError):
        parse_session_file(buffer.getvalue(), day=date(2005, 6, 1), file_format="legacy", url="u")


def test_2005_futures_side_code_ff_is_accepted_only_on_futures_with_no_strike():
    frame = parse_legacy("2005-07-20", [future("ACC", "2005-07-28", stock=True)], future_side="FF")
    assert frame["instrument"].tolist() == ["FUTSTK"] and pd.isna(frame["option_type"].iloc[0])
    assert pd.isna(frame["strike_paise"].iloc[0])
    with pytest.raises(InvalidArchiveError):  # an option can't be "FF"
        parse_legacy("2005-07-20", [option("ACC", "2005-07-28", "300", "FF", stock=True)])
    with pytest.raises(InvalidArchiveError):  # nor a future with a strike
        parse_legacy(
            "2005-07-20", [future("ACC", "2005-07-28", stock=True, strike="300", side="FF")]
        )
    with pytest.raises(InvalidArchiveError):  # UDiFF files never used it
        udiff([NIFTY_OCT.but(side="FF")])


BAD_PRICES = [("open", "inf"), ("settle_price", "nan"), ("turnover", "Infinity"), ("close", "-inf")]
NON_NUMERIC = [("close", "abc"), ("high", "1.2.3"), ("underlying_price", "n/a")]
BAD_COUNTS = [
    ("volume", "5.5"),
    ("volume", "100.5"),
    ("oi", "1e3"),
    ("chg_oi", "-1.5"),
    ("volume", "+5"),
    ("oi", "1."),
    ("oi", ".0"),
    ("volume", "inf"),
    ("chg_oi", "nan"),
]


@pytest.mark.parametrize(("field", "text"), BAD_PRICES + NON_NUMERIC + BAD_COUNTS)
def test_parser_rejects_non_finite_non_numeric_or_fractional_values(field, text):
    with pytest.raises(InvalidArchiveError):
        udiff([NIFTY_OCT.but(**{field: text})])
    if field not in ("trades", "underlying_price"):  # legacy files don't carry these
        with pytest.raises(InvalidArchiveError):
            legacy([NIFTY_OCT.but(expiry="2015-06-25", **{field: text})])


def test_a_rejected_file_stores_nothing_but_keeps_its_bytes_and_reason(fo_lake, http, lake_folder):
    url = serve_fo_session(http, "2024-10-25", [NIFTY_OCT.but(close="inf")])
    with pytest.raises(FetchFailedError, match="Invalid NSE F&O bhavcopy.*non-finite") as raised:
        fo_lake.get(SESSION, keys="2024-10-25")
    assert fo_lake.summary(SESSION).empty
    assert not list((lake_folder / "_rejected").rglob("*.parquet"))
    (saved,) = (lake_folder / "_rejected").rglob("*.bin")
    assert saved.read_bytes() == http.payloads[url]
    assert saved.stem == hashlib.sha256(http.payloads[url]).hexdigest()
    note = json.loads(saved.with_suffix(".json").read_text())
    assert note["reason"] == "non-finite number" and note["source_uri"] == url
    error = next(iter(raised.value.failures.values()))
    assert error.payload is None  # dropped once saved, so failed keys don't hold whole files


def test_the_same_rejected_file_is_saved_once(fo_lake, http, lake_folder):
    serve_fo_session(http, "2024-10-25", [NIFTY_OCT.but(close="inf")])
    for _ in range(2):
        with pytest.raises(FetchFailedError):
            fo_lake.get(SESSION, keys="2024-10-25")
    assert len(list((lake_folder / "_rejected").rglob("*.bin"))) == 1


def test_a_failure_to_save_rejected_bytes_keeps_the_original_error(
    fo_lake, http, lake_folder, monkeypatch, caplog
):
    serve_fo_session(http, "2024-10-25", [NIFTY_OCT.but(close="inf")])

    def broken(path, data):
        raise OSError("disk full")

    monkeypatch.setattr(fo_lake.storage, "write_bytes", broken)
    with pytest.raises(FetchFailedError, match="Invalid NSE F&O bhavcopy"):
        fo_lake.get(SESSION, keys="2024-10-25")
    assert "rejected_save_failed" in caplog.text and "disk full" in caplog.text


def test_a_day_rejected_for_a_fractional_count_is_read_again_once_fixed(fo_lake, http):
    serve_fo_session(http, "2024-10-25", [NIFTY_OCT.but(volume="5.5")])
    with pytest.raises(FetchFailedError, match="Invalid NSE F&O bhavcopy"):
        fo_lake.get_fo_prices("NIFTY", "2024-10-25", "2024-10-25")
    serve_fo_session(http, "2024-10-25", [NIFTY_OCT.but(volume="5.0")])
    bars = fo_lake.get_fo_prices("NIFTY", "2024-10-25", "2024-10-25")
    assert bars["contracts_traded"].tolist() == [5]


def test_a_2005_file_with_decimal_zero_counts_keeps_every_contract(fo_lake, http):
    # Real 2005 files write every untraded row's counts as 0.0, e.g. BANKNIFTY futures from
    # 10-Jun-2005; one such row used to reject the whole day.
    untraded = future("BANKNIFTY", "2005-06-30", open="0", high="0", low="0", close="4100.5")
    untraded = untraded.but(settle_price="4100.5", volume="0.0", oi="0.0", chg_oi="0.0")
    traded = future("NIFTY", "2005-06-30", token=2, settle_price="2100.25", volume="4210")
    serve_fo_session(http, "2005-06-10", [untraded, traded], option_header="OPTIONTYPE")
    bars = fo_lake.get_fo_prices(None, "2005-06-10", "2005-06-10").set_index("underlying_symbol")
    assert set(bars.index) == {"BANKNIFTY", "NIFTY"}
    bank = bars.loc["BANKNIFTY"]
    assert (bank.contracts_traded, bank.open_interest_raw, bank.change_in_oi_raw) == (0, 0, 0)
    assert bank.bar_status == "no_trades_reported" and bank.settlement_price == 4100.5
    assert str(bars["contracts_traded"].dtype) == "Int64"
    assert bars.loc["NIFTY", "contracts_traded"] == 4210
    assert len(fo_lake.find_fo_contracts(None, "2005-06-10")) == 2


# ----- Checks on stored session files -----


def rejected(lake_folder) -> int:
    return len(list((lake_folder / "_rejected").rglob("*.parquet")))


@pytest.mark.parametrize(
    "change",
    [
        {"close": "-10.00"},
        {"settle_price": "-1.00"},
        {"underlying_price": "-5.00"},
        {"volume": "-5"},
        {"turnover": "-500.00"},
        {"trades": "-3"},
        {"oi": "-100"},
        {"high": "8.00", "low": "9.00"},
    ],
)
def test_finite_but_impossible_values_reject_the_session(fo_lake, http, lake_folder, change):
    serve_fo_session(http, "2024-10-25", [NIFTY_OCT, NIFTY_CALL.but(**change)])
    with pytest.raises(FetchFailedError):
        fo_lake.get(SESSION, keys="2024-10-25")
    assert fo_lake.summary(SESSION).empty
    assert rejected(lake_folder) == 1


def test_negative_change_in_oi_is_stored(fo_lake, http, lake_folder):
    serve_fo_session(http, "2024-10-25", [NIFTY_OCT.but(chg_oi="-75")])
    assert fo_lake.get(SESSION, keys="2024-10-25")["change_in_oi"].tolist() == [-75]
    assert rejected(lake_folder) == 0


@pytest.mark.parametrize(
    ("contract", "message"),
    [
        (NIFTY_OCT.but(close="0.00"), "non-positive close"),
        (NIFTY_OCT.but(open="12.00"), "open or close outside"),
        (NIFTY_OCT.but(settle_price="0.00"), "zero futures settlement"),
    ],
)
def test_possible_values_warn_and_store_the_file(fo_lake, http, caplog, contract, message):
    serve_fo_session(http, "2024-10-25", [contract])
    assert len(fo_lake.get(SESSION, keys="2024-10-25")) == 1
    assert message in caplog.text


def test_untraded_rows_and_expiry_settlement_conventions_do_not_warn(fo_lake, http, caplog):
    untraded = NIFTY_CALL.but(open="0.00", high="0.00", low="0.00", last="0.00", volume="0")
    deep_out = NIFTY_PUT.but(close="0.05", low="0.05", open="0.05", settle_price="0.00")
    expiring = [
        future("NIFTY", "2024-10-25", token=1, settle_price="24180.80"),
        option("NIFTY", "2024-10-25", "24000", "CE", token=2, settle_price="24180.80"),
        option("NIFTY", "2024-10-25", "25000", "PE", token=3, settle_price="0.00"),  # 2015 style
    ]
    serve_fo_session(http, "2024-10-25", [untraded, deep_out, *expiring])
    assert len(fo_lake.get(SESSION, keys="2024-10-25")) == 5
    assert "data_warning" not in caplog.text


# ----- Compatibility with DSC-32 -----


def test_contract_ids_unchanged_by_price_columns():
    december = future("NIFTY", "2024-12-26", token=35005, lot=25)
    row = udiff([december]).iloc[0]
    assert IDENTITY_VERSION == "1"
    assert row.contract_id == "fo_8d20634227385e2da36b109d2e62e0f1"  # as pinned by DSC-32


def test_items_stored_under_version_1_are_fetched_again_once(make_lake, clock, http):
    serve_fo_session(http, "2024-10-25", [NIFTY_OCT])
    old = build_fo_lake(make_lake, clock, http)
    old._datasets[SESSION] = (replace(nse_fo_session_contracts, version=1), old._find(SESSION)[1])
    old.get(SESSION, keys="2024-10-25")
    assert len(session_calls(http)) == 1
    lake = build_fo_lake(make_lake, clock, http)
    assert lake.get(SESSION, keys="2024-10-25")["close"].tolist() == [10.0]
    assert len(session_calls(http)) == 2
    lake.get(SESSION, keys="2024-10-25")
    assert len(session_calls(http)) == 2


def test_specs_and_find_fo_contracts_ignore_price_columns(fo_lake, http):
    serve_day(http, "2024-10-25", "2024-10-24", [NIFTY_OCT, NIFTY_CALL])
    contracts = fo_lake.find_fo_contracts("NIFTY", "2024-10-25")
    specs = fo_lake.get_fo_contract_specs(contracts, "2024-10-25")
    assert list(contracts.columns) == CONTRACT_COLUMNS
    assert list(specs.columns) == SPEC_COLUMNS
    assert specs["units_per_contract"].tolist() == [25, 25]


def test_check_rejects_non_finite_values_defensively():
    frame = udiff([NIFTY_OCT, NIFTY_CALL])
    frame.loc[1, "high"] = float("inf")
    problems = check_session_prices(frame)
    assert [p.is_error for p in problems] == [True] and len(problems[0].bad_rows) == 1


# ----- Building bars (pure) -----

FETCHED = pd.Timestamp("2024-10-25 15:00", tz="UTC")
COMMITTED = pd.Timestamp("2024-10-25 15:00:01", tz="UTC")


def sessions_for(*days, file_format="udiff"):
    return pd.DataFrame(
        {
            "date": [pd.Timestamp(d) for d in days],
            "calendar_status": "open",
            "session_type": "regular",
            "session_open_utc": [pd.Timestamp(f"{d} 03:45", tz="UTC") for d in days],
            "session_close_utc": [pd.Timestamp(f"{d} 10:00", tz="UTC") for d in days],
            "file_status": "valid",
            "file_format": file_format,
            "revision_id": "rev1",
            "available_at": COMMITTED,
        }
    )


def bars_of(contracts, day="2024-10-25", file_format="udiff"):
    rows = (udiff if file_format == "udiff" else legacy)(contracts, day).assign(fetched_at=FETCHED)
    return build_fo_bars(rows, sessions_for(day, file_format=file_format))


def flags(row) -> set[str]:
    return set(filter(None, row.quality_flags.split(";")))


def test_bar_frame_has_exact_schema_types_and_attrs():
    bars = bars_of([NIFTY_OCT, NIFTY_CALL])
    assert list(bars.columns) == FO_BAR_COLUMNS == FO_BAR_SCHEMA.names
    for column in ("session_date", "expiry_date", "actual_expiry_date"):
        assert bars[column].dtype == "datetime64[ns]", column
    for column in ("strike_paise", "token", "session_lot", "contracts_traded", "trades"):
        assert bars[column].dtype == "Int64", column
    for column in ("open_interest_contracts", "change_in_oi_raw", "volume_raw"):
        assert bars[column].dtype == "Int64", column
    for column in ("open", "settlement_price", "underlying_settlement_price", "turnover_inr"):
        assert bars[column].dtype == "float64", column
    assert bars["expiry_session"].dtype == bool
    assert bars["available_at"].dt.tz is not None
    assert bars.loc[1, "strike"] == Decimal("24500.00") and pd.isna(bars.loc[0, "strike"])
    assert bars.attrs["dsc_frame"] == "nse_fo_prices" and bars.attrs["price_basis"] == "raw"
    assert "evidence_version" not in bars.attrs
    assert not bars.duplicated(["contract_id", "session_date"]).any()
    empty = build_fo_bars(udiff([NIFTY_OCT]).iloc[0:0], sessions_for("2024-10-25"))
    assert list(empty.columns) == FO_BAR_COLUMNS and empty.empty


def test_traded_bar_carries_identity_prices_counts_and_lineage():
    traded = NIFTY_CALL.but(
        open="120.00", high="131.50", low="110.05", close="125.00", last="125.50", prev="118.00",
        underlying_price="24180.80", settle_price="124.95", oi="1250", chg_oi="-75",
        volume="321", turnover="1957000000.00", trades="290",
    )  # fmt: skip
    row = bars_of([traded]).iloc[0]
    assert (row.exchange, row.segment, row.instrument, row.product_type) == (
        "NSE",
        "FO",
        "OPTIDX",
        "index_option",
    )
    assert (row.underlying_kind, row.underlying_symbol, row.option_side) == (
        "index",
        "NIFTY",
        "call",
    )
    assert (row.token, row.session_lot, row.trading_symbol) == (43001, 25, traded.name)
    assert (row.open, row.high, row.low, row.close, row["last"]) == (120, 131.5, 110.05, 125, 125.5)
    assert (row.prev_close, row.underlying_price, row.settlement_price) == (118, 24180.8, 124.95)
    assert (row.contracts_traded, row.trades, row.turnover_inr) == (321, 290, 1957000000.0)
    assert (row.open_interest_contracts, row.change_in_oi_contracts) == (50, -3)
    assert (row.open_interest_raw, row.oi_raw_unit) == (1250, "underlying_units")
    assert (row.bar_status, row.quality_flags, row.expiry_session) == ("traded", "", False)
    assert (row.price_unit, row.currency, row.granularity, row.price_basis) == (
        "index_points",
        "INR",
        "1d",
        "raw",
    )
    assert (row.revision_id, row.available_at, row.availability_basis) == (
        "rev1",
        COMMITTED,
        "lake_commit",
    )
    assert row.fetched_at == FETCHED and row.session_close_utc.hour == 10


def test_zero_volume_is_no_trades_reported_and_settlement_rule_applies():
    untraded = NIFTY_CALL.but(
        open="0.00", high="0.00", low="0.00", close="131.20", last="129.00", prev="131.20",
        settle_price="85.50", volume="0", turnover="0.00", trades="0",
    )  # fmt: skip
    row = bars_of([untraded]).iloc[0]
    assert row.bar_status == "no_trades_reported"
    for column in ("open", "high", "low", "close", "last"):
        assert pd.isna(row[column]), column
    assert row.prev_close == 131.2 and row.settlement_price == 85.5
    assert {"stale_price_dropped:close", "stale_price_dropped:last"} <= flags(row)
    assert row.contracts_traded == 0 and row.turnover_inr == 0.0


def test_zero_sentinel_applies_to_traded_prices_and_underlying_price():
    row = bars_of([NIFTY_OCT.but(low="0.00", underlying_price="0.00", trades="0")]).iloc[0]
    assert pd.isna(row.low) and pd.isna(row.underlying_price)
    assert {"zero_sentinel:low", "zero_sentinel:underlying_price"} <= flags(row)
    assert row.bar_status == "prices_missing" and row.trades == 0  # a zero count is a count
    blank = bars_of([NIFTY_OCT.but(close="", volume="")]).iloc[0]
    assert pd.isna(blank.close) and blank.bar_status == "volume_not_published"
    assert {"not_published:close", "not_published:volume"} <= flags(blank)


def test_expiring_option_settlement_field_is_the_underlying_price_not_a_premium():
    expiring = [
        future("NIFTY", "2024-10-25", token=1, settle_price="24180.80"),
        option("NIFTY", "2024-10-25", "24000", "CE", token=2, settle_price="24180.80"),
    ]
    bars = bars_of(expiring).set_index("instrument")
    assert bars["expiry_session"].all()
    assert bars.loc["FUTIDX", "settlement_price"] == 24180.8  # the future's final settlement
    assert pd.isna(bars.loc["FUTIDX", "underlying_settlement_price"])
    call = bars.loc["OPTIDX"]
    assert pd.isna(call.settlement_price) and call.underlying_settlement_price == 24180.8
    assert "settlement_is_underlying_price" in flags(call)
    old = option("NIFTY", "2015-06-25", "8000", "CE", settle_price="0")  # 2015 files write 0
    row = bars_of([old], day="2015-06-25", file_format="legacy").iloc[0]
    assert pd.isna(row.settlement_price) and pd.isna(row.underlying_settlement_price)
    assert "zero_sentinel:settlement_price" in flags(row)


def test_zero_settlement_is_a_sentinel_for_futures_but_a_value_for_options_before_expiry():
    # Live files carry 0 for deep out-of-the-money options that traded at 0.05-2.00 (e.g. NTPC
    # 450 CE on 11-Jun-2026): NSE's theoretical settlement rounds to zero. A future can't.
    bars = bars_of([NIFTY_OCT.but(settle_price="0.00"), NIFTY_PUT.but(settle_price="0.00")])
    bars = bars.set_index("instrument")
    assert pd.isna(bars.loc["FUTIDX", "settlement_price"])
    assert "zero_sentinel:settlement_price" in flags(bars.loc["FUTIDX"])
    assert bars.loc["OPTIDX", "settlement_price"] == 0.0
    assert "zero_settlement" in flags(bars.loc["OPTIDX"])
    assert "zero_sentinel:settlement_price" not in flags(bars.loc["OPTIDX"])
    blank = bars_of([NIFTY_OCT.but(settle_price="")]).iloc[0]
    assert "not_published:settlement_price" in flags(blank)


def test_raw_and_contract_counts_never_mix_units():
    row = bars_of([NIFTY_OCT.but(oi="1250", chg_oi="50", volume="321")]).iloc[0]
    assert (row.volume_raw, row.volume_raw_unit, row.contracts_traded) == (321, "contracts", 321)
    assert (row.open_interest_raw, row.change_in_oi_raw, row.oi_raw_unit) == (
        1250,
        50,
        "underlying_units",
    )
    assert (row.open_interest_contracts, row.change_in_oi_contracts) == (50, 2)
    assert FO_UNITS["legacy"]["open_interest"] == FO_UNITS["udiff"]["open_interest"]


def test_contract_columns_null_when_lot_cannot_convert_exactly():
    # Real case: NIFTY long-dated options kept open interest in the old lot of 25 after the lot
    # became 50, so 675 units is not a whole number of current lots.
    old_lot = option("NIFTY", "2025-06-26", "14000", "PE", lot=50, oi="675", chg_oi="0")
    row = bars_of([old_lot]).iloc[0]
    assert row.open_interest_raw == 675 and pd.isna(row.open_interest_contracts)
    assert "unit_unresolved:open_interest_contracts" in flags(row)
    assert row.change_in_oi_contracts == 0
    legacy_row = bars_of(
        [NIFTY_OCT.but(expiry="2015-07-30", turnover="12.34")], "2015-06-25", "legacy"
    ).iloc[0]
    assert pd.isna(legacy_row.session_lot) and pd.isna(legacy_row.open_interest_contracts)
    # Legacy files publish no lot at all: a format limit, not a row problem, so no flag.
    assert not any(f.startswith("unit_unresolved:") for f in flags(legacy_row))
    assert legacy_row.contracts_traded == 5 and legacy_row.turnover_inr == 1234000.0
    assert pd.isna(legacy_row.trades) and pd.isna(legacy_row["last"])
    assert "not_published:last" not in flags(legacy_row)  # legacy files have no such field


# ----- Price-only runs and the sessions table -----


def master_calls(http) -> list[str]:
    return [url for url in http.calls if "NSE_FO_contract_" in url]


def price_run(lake, first, last=None, **options):
    last = last or first
    options = {"cache": "normal", "snapshot_id": None, "as_of": None, **options}
    return lake._fo_run(None, date.fromisoformat(first), date.fromisoformat(last), **options)


def test_price_only_run_requests_no_masters(fo_lake, http):
    serve_day(http, "2024-10-25", "2024-10-24", [NIFTY_OCT])
    run = price_run(fo_lake, "2024-10-25", masters=False)
    assert master_calls(http) == []
    assert run["sessions"]["master_file_status"].tolist() == ["not_requested"]
    assert run["sessions"]["session_file_status"].tolist() == ["valid"]


def test_price_only_run_does_not_report_masters_unresolved_or_not_stored(fo_lake, http, caplog):
    serve_fo_session(http, "2024-01-02", [NIFTY_OCT.but(expiry="2024-01-25")])  # no master yet
    serve_fo_session(http, "2024-10-25", [NIFTY_OCT])  # master never served
    for day in ("2024-01-02", "2024-10-25"):
        price_run(fo_lake, day, masters=False)
        run = price_run(fo_lake, day, masters=False, cache="offline")
        fo_lake._raise_fo_failures(run)  # an unstored master is not a failure here
    assert "fo_coverage_unresolved" not in caplog.text
    price_run(fo_lake, "2024-01-02")  # the DSC-32 default still reports the missing master
    assert "fo_coverage_unresolved" in caplog.text


def test_price_only_parts_keep_the_four_item_shape(fo_lake, http):
    serve_day(http, "2024-10-25", "2024-10-24", [NIFTY_OCT])
    parts = price_run(fo_lake, "2024-10-25", masters=False)["parts"][date(2024, 10, 25)]
    assert len(parts) == 4 and parts[2] is None and parts[3] is None
    assert parts[0]["close"].tolist() == [10.0] and parts[1]["revision_id"]


def test_price_sessions_projection_renames_columns_and_adds_calendar_hours(fo_lake, http):
    serve_fo_session(http, "2024-10-25", [NIFTY_OCT])
    run = price_run(fo_lake, "2024-10-25", "2024-10-27", masters=False)
    sessions = fo_lake._fo_price_sessions(run)
    assert list(sessions.columns) == SESSION_COLUMNS
    friday = sessions.iloc[0]
    assert (friday.file_status, friday.file_format, friday.rows_in_file) == ("valid", "udiff", 1)
    assert BHAVCOPY in friday.evidence_url and len(friday.evidence_sha256) == 64
    assert friday.revision_id and friday.available_at is not None
    assert friday.session_open_utc == pd.Timestamp("2024-10-25 03:45", tz="UTC")
    assert friday.session_close_utc == pd.Timestamp("2024-10-25 10:00", tz="UTC")
    assert sessions["file_status"].tolist() == ["valid", "closed", "closed"]
    assert sessions.iloc[1:]["session_open_utc"].isna().all()


# ----- get_fo_prices -----

OCT_WEEK = ["2024-10-25", "2024-10-28", "2024-10-29", "2024-10-30", "2024-10-31"]
MARKET = [NIFTY_OCT, NIFTY_CALL, NIFTY_PUT, REL_FUT]


def serve_sessions(http, days=OCT_WEEK, contracts=MARKET):
    for day in days:
        serve_fo_session(http, day, contracts)


def test_one_download_per_session_shared_with_specs_across_restarts(
    make_lake, clock, http, fo_lake
):
    serve_day(http, "2024-10-25", "2024-10-24", MARKET)
    fo_lake.get_fo_contract_specs(NIFTY_OCT_KEY, "2024-10-25", resolve_underlying=False)
    assert len(session_calls(http)) == 1
    bars = fo_lake.get_fo_prices("NIFTY", "2024-10-25", "2024-10-25")
    assert len(session_calls(http)) == 1 and len(bars) == 3
    silent = FakeHttp()
    restarted = build_fo_lake(make_lake, clock, silent)
    again = restarted.get_fo_prices("NIFTY", "2024-10-25", "2024-10-25", cache="offline")
    pd.testing.assert_frame_equal(bars, again)
    assert silent.calls == []


def test_expired_contracts_come_from_historical_files(fo_lake, http):
    serve_sessions(http)
    bars = fo_lake.get_fo_prices("NIFTY", OCT_WEEK[0], OCT_WEEK[-1], contracts=[NIFTY_OCT_KEY])
    assert bars["session_date"].dt.strftime("%Y-%m-%d").tolist() == OCT_WEEK
    assert set(bars["contract_key"]) == {NIFTY_OCT_KEY}
    assert bars["expiry_session"].tolist() == [False, False, False, False, True]
    assert master_calls(http) == []


def test_contract_selection_accepts_ids_keys_objects_and_frames(fo_lake, http):
    serve_day(http, "2024-10-25", "2024-10-24", MARKET)
    call = fo_lake.resolve_fo_contract(43001, "2024-10-25")
    for selection in (
        [call.contract_id],
        [call.contract_key],
        [call],
        pd.DataFrame({"contract_id": [call.contract_id]}),
    ):
        bars = fo_lake.get_fo_prices(None, "2024-10-25", "2024-10-25", contracts=selection)
        assert bars["contract_id"].tolist() == [call.contract_id]
    every = fo_lake.get_fo_prices(None, "2024-10-25", "2024-10-25")
    assert len(every) == 4
    puts = fo_lake.get_fo_prices("NIFTY", "2024-10-25", "2024-10-25", option_type="put")
    assert puts["option_type"].tolist() == ["PE"]
    futures = fo_lake.get_fo_prices(None, "2024-10-25", "2024-10-25", instrument="FUTSTK")
    assert futures["underlying_symbol"].tolist() == ["RELIANCE"]
    assert len(fo_lake.get_fo_prices(None, "2024-10-25", "2024-10-25", strike=24500)) == 2
    assert fo_lake.get_fo_prices(None, "2024-10-25", "2024-10-25", expiry="2024-11-28").empty


@pytest.mark.parametrize("alias", [35382, "35382", "NIFTY24OCTFUT"])
def test_tokens_and_trading_symbols_are_refused_over_a_range(fo_lake, alias):
    with pytest.raises(ValueError, match="resolve_fo_contract"):
        fo_lake.get_fo_prices(None, "2024-10-25", "2024-10-31", contracts=[alias])


def test_underlying_and_contracts_intersect_and_contradictions_raise(fo_lake, http):
    serve_sessions(http, OCT_WEEK[:1])
    both = fo_lake.get_fo_prices(
        ["NIFTY", "RELIANCE"], "2024-10-25", "2024-10-25", contracts=[NIFTY_OCT_KEY]
    )
    assert both["contract_key"].tolist() == [NIFTY_OCT_KEY]
    with pytest.raises(ValueError, match="RELIANCE"):
        fo_lake.get_fo_prices("NIFTY", "2024-10-25", "2024-10-25", contracts=[REL_FUT_KEY])
    rel_id = fo_contract_id(REL_FUT_KEY)  # an opaque ID is checked against the stored files
    with pytest.raises(ValueError, match="is on RELIANCE"):
        fo_lake.get_fo_prices("NIFTY", "2024-10-25", "2024-10-25", contracts=[rel_id])


def test_contract_on_another_underlying_raises_a_clear_error(fo_lake, http):
    serve_sessions(http, OCT_WEEK[:1])
    nifty_id = fo_contract_id(NIFTY_OCT_KEY)
    for call in (fo_lake.get_fo_prices, fo_lake.fo_price_coverage):
        with pytest.raises(ValueError, match="is on NIFTY, which is not among underlying"):
            call("BANKNIFTY", "2024-10-25", "2024-10-25", contracts=[nifty_id])
    calls = len(http.calls)
    frame = pd.DataFrame({"contract_id": [nifty_id], "underlying_symbol": ["NIFTY"]})
    with pytest.raises(ValueError, match="is on NIFTY"):  # known symbol: refused before reading
        fo_lake.get_fo_prices("BANKNIFTY", "2024-10-25", "2024-10-25", contracts=frame)
    assert len(http.calls) == calls


def test_find_fo_contracts_output_feeds_get_fo_prices(fo_lake, http):
    # Listed in the 24-Oct master but not in the 25-Oct bhavcopy; it first appears on 28-Oct.
    later = future("NIFTY", "2025-01-30", token=99, lot=25)
    serve_day(http, "2024-10-25", "2024-10-24", MARKET, master_contracts=[*MARKET, later])
    serve_fo_session(http, "2024-10-28", [*MARKET, later])
    found = fo_lake.find_fo_contracts("NIFTY", "2024-10-25")
    assert found["in_session_file"].tolist().count(False) == 1
    day = fo_lake.get_fo_prices("NIFTY", "2024-10-25", "2024-10-25", contracts=found)
    assert len(day) == 3  # master-only rows are optional, not unknown
    week = fo_lake.get_fo_prices("NIFTY", "2024-10-25", "2024-10-28", contracts=found)
    later_key = "NSE:FO:IDX:NIFTY:FUT:2025-01-30"
    assert week.loc[week["contract_key"] == later_key, "session_date"].tolist() == [
        pd.Timestamp("2024-10-28")
    ]  # not hidden on a later session that lists it
    coverage = fo_lake.fo_price_coverage("NIFTY", "2024-10-25", "2024-10-25", contracts=found)
    status = coverage.contracts.set_index("contract_key")["contract_status"]
    assert status[later_key] == "not_observed"


def test_unknown_contract_error_names_a_few_and_counts_the_rest(fo_lake, http):
    serve_sessions(http, OCT_WEEK[:1])
    typos = [f"NSE:FO:IDX:NIFTY:OPT:2024-10-31:{n}.00:CE" for n in range(30000, 30050)]
    with pytest.raises(UnknownIdentityError) as raised:
        fo_lake.get_fo_prices("NIFTY", "2024-10-25", "2024-10-25", contracts=typos)
    message = str(raised.value)
    assert "and 45 more" in message and len(message) < 600


def test_unknown_contract_raises_only_after_a_valid_session_file(fo_lake, http):
    serve_sessions(http, OCT_WEEK[:1])
    typo = "NSE:FO:IDX:NIFTY:FUT:2024-10-30"
    with pytest.raises(UnknownIdentityError, match="2024-10-30"):
        fo_lake.get_fo_prices("NIFTY", "2024-10-25", "2024-10-27", contracts=[typo])


def test_closed_or_unresolved_only_range_returns_empty_instead_of_unknown(fo_lake, http, caplog):
    typo = "NSE:FO:IDX:NIFTY:FUT:2024-10-30"
    closed = fo_lake.get_fo_prices("NIFTY", "2024-10-26", "2024-10-27", contracts=[typo])
    assert closed.empty and list(closed.columns) == FO_BAR_COLUMNS
    unknown = fo_lake.get_fo_prices("NIFTY", "2018-03-03", "2018-03-04", contracts=[typo])
    assert unknown.empty and "fo_coverage_unresolved" in caplog.text
    verified = fo_lake.get_fo_prices("NIFTY", "2024-10-26", "2024-10-27", price_quality="strict")
    assert verified.empty and verified.attrs["session_gaps"] == {}
    assert verified["published_settlement_price"].dtype == "float64"
    with pytest.raises(PriceQualityError, match="calendar_unknown_not_probed"):
        fo_lake.get_fo_prices("NIFTY", "2018-03-03", "2018-03-04", price_quality="strict")
    assert session_calls(http) == []


def test_fo_price_quality_distinguishes_trade_prices_from_settlement_and_carry(fo_lake, http):
    day = "2024-10-25"
    no_trade = NIFTY_CALL.but(
        open="0", high="0", low="0", close="1.05", last="1.10", settle_price="0", volume="0"
    )
    sparse = NIFTY_PUT.but(close="", last="10.05", settle_price="", volume="2")
    unknown_volume = NIFTY_CALL.but(strike="24600", token=44001, volume="")
    traded = NIFTY_OCT.but(open="9", close="10", last="10.05", settle_price="12")
    outside = NIFTY_OCT.but(expiry="2024-11-28", token=44002, close="12", settle_price="12")
    serve_day(http, day, "2024-10-24", [traded, no_trade, sparse, outside, unknown_volume])
    frame = fo_lake.get_fo_prices("NIFTY", day, day, price_quality="flag", with_specs=True)
    assert frame.attrs["settlement_executable"] is False
    assert "settlement_method" in frame
    by_token = frame.set_index("token")
    carried = by_token.loc[no_trade.token]
    assert carried["price_quality_reasons"] == (
        "no_trades_reported;nonpositive:open;nonpositive:high;nonpositive:low"
    )
    assert pd.isna(carried["close"]) and pd.isna(carried["last"])
    assert list(carried[["published_open", "published_close", "published_last"]]) == [0, 1.05, 1.10]
    assert carried["published_settlement_price"] == carried["settlement_price"] == 0
    blank = by_token.loc[sparse.token]
    assert blank["price_quality_reasons"] == "missing:close"
    assert pd.isna(blank["close"]) and pd.isna(blank["published_close"])
    assert pd.isna(blank["published_settlement_price"]) and blank["last"] == 10.05
    assert by_token.loc[unknown_volume.token, "price_quality_reasons"] == "volume_not_published"
    assert by_token.loc[outside.token, "price_quality_reasons"] == "outside_high_low:close"
    assert by_token.loc[outside.token, "published_close"] == 12
    assert by_token["backtest_eligible"].sum() == 1
    with pytest.raises(PriceQualityError, match="missing:close"):
        fo_lake.get_fo_prices("NIFTY", day, day, price_quality="strict")
    bars = fo_lake.get_fo_prices("NIFTY", day, day, contracts=NIFTY_OCT_KEY, price_quality="strict")
    assert bars["backtest_eligible"].item()
    assert bars[["close", "last", "settlement_price"]].iloc[0].tolist() == [10, 10.05, 12]


def test_fo_price_quality_preserves_expiring_option_underlying_settlement(fo_lake, http):
    day = "2024-10-31"
    expiring = NIFTY_CALL.but(settle_price="24100", close="", last="", volume="0")
    serve_fo_session(http, day, [expiring])
    bars = fo_lake.get_fo_prices("NIFTY", day, day, price_quality="flag")
    assert pd.isna(bars["settlement_price"].item())
    assert bars["underlying_settlement_price"].item() == 24100
    assert bars["published_settlement_price"].item() == 24100
    assert not bars["backtest_eligible"].item()
    assert "missing:close" in bars["price_quality_reasons"].item()


@pytest.mark.parametrize("contract", [NIFTY_OCT, NIFTY_CALL], ids=["future", "option"])
@pytest.mark.parametrize(
    ("day", "expiry", "actual", "eligible"),
    [
        ("2024-10-25", "2024-10-31", "2024-10-24", False),
        ("2024-10-25", "2024-10-24", "2024-10-25", True),
        ("2021-03-31", "2021-03-25", None, False),
        ("2021-03-31", "2021-03-31", None, True),
    ],
)
def test_backtest_eligibility_checks_effective_expiry(
    make_lake, clock, http, contract, day, expiry, actual, eligible
):
    lake = build_fo_lake(make_lake, clock, http, calendar_with(2021))
    serve_fo_session(http, day, [contract.but(expiry=expiry, actual_expiry=actual)])
    args = ("NIFTY", day, day)
    diagnostic = lake.get_fo_prices(*args, price_quality="flag")
    assert diagnostic["published_close"].item() == 10
    assert diagnostic["backtest_eligible"].item() == eligible
    if eligible:
        assert lake.get_fo_prices(*args, price_quality="strict")["expiry_session"].item()
    else:
        assert diagnostic["price_quality_reasons"].item() == "after_expiry"
        with pytest.raises(PriceQualityError, match="after_expiry"):
            lake.get_fo_prices(*args, price_quality="strict")


def test_master_only_contract_is_not_a_known_price_contract(fo_lake, http):
    listed_only = future("NIFTY", "2025-01-30", token=99, lot=25)
    serve_day(http, "2024-10-25", "2024-10-24", MARKET, master_contracts=[*MARKET, listed_only])
    key = "NSE:FO:IDX:NIFTY:FUT:2025-01-30"
    assert fo_lake.get_fo_contract_specs(key, "2024-10-25", resolve_underlying=False).shape[0] == 1
    for with_specs in (False, True):
        with pytest.raises(UnknownIdentityError, match="session file"):
            fo_lake.get_fo_prices(
                "NIFTY", "2024-10-25", "2024-10-25", contracts=[key], with_specs=with_specs
            )


def test_closed_days_skipped_open_day_404_raises_unknown_weekend_unresolved(fo_lake, http, caplog):
    serve_sessions(http, ["2024-10-25"])
    with pytest.raises(FetchFailedError, match="2024-10-28"):
        fo_lake.get_fo_prices("NIFTY", "2024-10-25", "2024-10-28")
    assert not any("26OCT2024" in u or "20241026" in u for u in http.calls)  # closed: not asked
    serve_sessions(http, ["2018-03-02", "2018-03-05"], [NIFTY_OCT.but(expiry="2018-03-29")])
    bars = fo_lake.get_fo_prices("NIFTY", "2018-03-02", "2018-03-05")
    assert bars["session_date"].dt.day.tolist() == [2, 5]
    assert "fo_coverage_unresolved" in caplog.text
    assert not any("03MAR2018" in u or "04MAR2018" in u for u in http.calls)


def test_available_at_is_lake_commit_time(fo_lake, http, clock):
    serve_sessions(http, OCT_WEEK[:1])
    row = fo_lake.get_fo_prices("NIFTY", "2024-10-25", "2024-10-25").iloc[0]
    assert row.availability_basis == "lake_commit" and row.revision_id
    assert row.available_at >= row.fetched_at
    assert row.available_at == pd.Timestamp(clock()).tz_convert("UTC")


def test_legacy_to_udiff_transition(make_lake, clock, http):
    lake = build_fo_lake(make_lake, clock, http, calendar_with_2023())
    january = NIFTY_OCT.but(expiry="2024-01-25")
    serve_fo_session(http, "2023-12-29", [january])
    serve_fo_session(http, "2024-01-01", [january])
    bars = lake.get_fo_prices("NIFTY", "2023-12-29", "2024-01-01")
    assert bars["file_format"].tolist() == ["legacy", "udiff"]
    assert bars["calendar_status"].tolist() == ["open", "open"]
    assert bars["contract_id"].nunique() == 1
    assert any("/DERIVATIVES/2023/DEC/fo29DEC2023bhav.csv.zip" in u for u in session_calls(http))


def test_missing_legacy_file_on_29_dec_2023_is_an_open_day_failure(make_lake, clock, http):
    lake = build_fo_lake(make_lake, clock, http, calendar_with_2023())
    serve_fo_session(http, "2024-01-01", [NIFTY_OCT.but(expiry="2024-01-25")])
    with pytest.raises(FetchFailedError, match="2023-12-29"):
        lake.get_fo_prices("NIFTY", "2023-12-29", "2024-01-01")


# ----- with_specs: each session's terms -----

MAY = future("NIFTY", "2024-05-30", token=46930, lot=50, start="2024-02-01")
MAY_KEY = "NSE:FO:IDX:NIFTY:FUT:2024-05-30"


def cm_calls(http) -> list[str]:
    return [url for url in http.calls if "_CM_" in url or "/EQUITIES/" in url]


def test_with_specs_uses_each_sessions_prior_master(fo_lake, http):
    # NIFTY 50 -> 25 from 26-Apr-2024 (NSE/FAOP/61415): the 25-Apr master carries the new lot.
    serve_day(http, "2024-04-25", "2024-04-24", [MAY])
    serve_day(http, "2024-04-26", "2024-04-25", [MAY.but(lot=25)])
    bars = fo_lake.get_fo_prices(
        "NIFTY", "2024-04-25", "2024-04-26", contracts=[MAY_KEY], with_specs=True
    )
    assert bars["units_per_contract"].tolist() == [50, 25]
    assert bars["lot_evidence"].tolist() == [None, "NSE/FAOP/61415"]
    assert bars["master_file_date"].tolist() == ["2024-04-24", "2024-04-25"]
    assert bars["session_lot"].tolist() == [50, 25]
    assert bars.attrs["evidence_version"] and bars.attrs["dsc_frame"] == "nse_fo_prices"
    assert list(bars.columns) == FO_BAR_COLUMNS + SPEC_JOIN_COLUMNS


def test_with_specs_on_a_weekend_only_range_is_empty_not_an_error(fo_lake, http):
    for options in ({}, {"contracts": [NIFTY_OCT_KEY]}, {"resolve_underlying": False}):
        bars = fo_lake.get_fo_prices(
            "NIFTY", "2024-10-26", "2024-10-27", with_specs=True, **options
        )
        assert bars.empty and list(bars.columns) == FO_BAR_COLUMNS + SPEC_JOIN_COLUMNS
        assert bars.attrs["units"] and bars.attrs["evidence_version"]
    assert session_calls(http) == [] and master_calls(http) == []


def test_with_specs_keeps_the_bar_metadata(fo_lake, http):
    serve_day(http, "2024-10-25", "2024-10-24", MARKET)
    plain = fo_lake.get_fo_prices("NIFTY", "2024-10-25", "2024-10-25")
    joined = fo_lake.get_fo_prices("NIFTY", "2024-10-25", "2024-10-25", with_specs=True)
    assert joined.attrs == {**plain.attrs, "evidence_version": joined.attrs["evidence_version"]}
    assert joined.attrs["units"] == plain.attrs["units"] and joined.attrs["currency"] == "INR"
    pd.testing.assert_frame_equal(joined.loc[:, FO_BAR_COLUMNS], plain, check_like=False)


def test_with_specs_reads_one_run_and_each_cm_file_once(fo_lake, http):
    serve_day(http, "2024-10-24", "2024-10-23", MARKET)
    serve_day(http, "2024-10-25", "2024-10-24", MARKET)
    for day in ("2024-10-24", "2024-10-25"):
        serve_cm(http, day, [bar("RELIANCE", 2700.0)])
    bars = fo_lake.get_fo_prices(None, "2024-10-24", "2024-10-25", with_specs=True)
    assert len(bars) == 8
    assert len(session_calls(http)) == 2 and len(master_calls(http)) == 2
    assert len(cm_calls(http)) == 2  # one CM file per session with a stock underlying
    stock = bars[bars["underlying_symbol"] == "RELIANCE"]
    assert stock["underlying_id"].notna().all() and set(stock["underlying_isin"]) == {ACME}
    index = bars[bars["underlying_symbol"] == "NIFTY"]
    assert index["underlying_id"].str.startswith("idx_").all()


def test_with_specs_resolve_underlying_false_makes_no_cm_requests(fo_lake, http):
    serve_day(http, "2024-10-25", "2024-10-24", MARKET)
    bars = fo_lake.get_fo_prices(
        "RELIANCE", "2024-10-25", "2024-10-25", with_specs=True, resolve_underlying=False
    )
    assert bars["underlying_status"].tolist() == ["not_requested"]
    assert cm_calls(http) == []


def test_bar_prices_feed_the_contract_calculations(fo_lake, http):
    serve_day(http, "2024-04-26", "2024-04-25", [MAY.but(lot=25, close="22556.00")])
    bar = fo_lake.get_fo_prices(
        "NIFTY", "2024-04-26", "2024-04-26", contracts=[MAY_KEY], with_specs=True
    ).iloc[0]
    assert isinstance(bar.close, np.floating)  # a numpy float straight from the frame
    assert fo_notional(bar, bar.close) == Decimal("563900")  # 22,556 x 25 units


@pytest.mark.parametrize("value", [True, False])
def test_resolve_underlying_without_with_specs_raises(fo_lake, value):
    with pytest.raises(ValueError, match="with_specs"):
        fo_lake.get_fo_prices(None, "2024-10-25", "2024-10-25", resolve_underlying=value)


def test_with_specs_keeps_bhavcopy_settlement_price_separate_from_settlement_method(
    make_lake, clock, http
):
    lake = build_fo_lake(make_lake, clock, http, calendar_with_2023())
    serve_day(http, "2024-10-25", "2024-10-24", [REL_FUT.but(settle_price="2701.15")])
    row = lake.get_fo_prices(
        "RELIANCE", "2024-10-25", "2024-10-25", with_specs=True, resolve_underlying=False
    ).iloc[0]
    assert row.settlement_price == 2701.15  # the bhavcopy's daily settlement price
    assert (row.settlement_method, row.settlement_status) == ("physical", "contract_master")
    serve_fo_session(http, "2023-12-29", [NIFTY_OCT.but(expiry="2024-01-25", settle_price="21800")])
    old = lake.get_fo_prices("NIFTY", "2023-12-29", "2023-12-29", with_specs=True).iloc[0]
    assert old.settlement_price == 21800.0 and old.file_format == "legacy"
    assert old.settlement_method is None
    assert "settlement_method:" in old.unresolved_fields


# ----- fo_price_coverage -----


def test_coverage_never_raises_for_failed_or_expired_files(fo_lake, http):
    serve_sessions(http, ["2024-10-25"])
    coverage = fo_lake.fo_price_coverage("NIFTY", "2024-10-25", "2024-10-28")
    status = coverage.sessions.set_index("date")["file_status"]
    assert status["2024-10-28"] == "archive_missing_open"
    assert (coverage.summary["failed_days"], coverage.summary["market_files_complete"]) == (
        1,
        False,
    )
    before = fo_lake.fo_price_coverage(
        "NIFTY", "2024-10-25", "2024-10-25", as_of="2024-01-01T00:00+05:30"
    )
    # The lake holds a later revision, so the earlier moment is unavailable history, reported.
    assert before.sessions["file_status"].tolist() == ["history_unavailable"]
    assert not before.summary["market_files_complete"]


def _gap(day="2024-10-28", **changes):
    """An NSE F&O bhavcopy gap like 30-Mar-2021: the session was open, NSE has no file."""
    payload = {
        "provider": "nse",
        "dataset": SESSION,
        "key": day,
        "segment": "FO",
        "probed": [{"url": "https://nsearchives.nseindia.com/content/fo/x.zip", "status": 404}],
    }
    return fact(f"fo_gap_{day}", "source_file_gap", payload | changes, state="known_gap")


def _status(coverage, day="2024-10-28"):
    return coverage.sessions.set_index("date")["file_status"][day]


def test_a_reviewed_gap_relabels_a_missing_file_on_every_read_path(make_lake, clock, http):
    serve_sessions(http, ["2024-10-25"])
    lake = build_fo_lake(make_lake, clock, http)
    lake._equity_evidence = evidence(_gap())
    live = lake.fo_price_coverage("NIFTY", "2024-10-25", "2024-10-28")
    assert _status(live) == "provider_gap_reviewed"
    assert "fo_gap_2024-10-28" in live.sessions.set_index("date")["detail"]["2024-10-28"]
    summary = live.summary
    assert (summary["failed_days"], summary["reviewed_gap_days"]) == (0, 1)
    assert not summary["market_files_complete"]  # still strict: a file is missing
    assert summary["market_files_complete_except_reviewed_gaps"]
    lake.get_fo_prices("NIFTY", "2024-10-25", "2024-10-28")  # no longer raises for the day
    flagged = lake.get_fo_prices("NIFTY", "2024-10-25", "2024-10-28", price_quality="flag")
    assert flagged.attrs["session_gaps"] == {"2024-10-28": "provider_gap_reviewed"}
    with pytest.raises(PriceQualityError, match="2024-10-28.*provider_gap_reviewed") as error:
        lake.get_fo_prices("NIFTY", "2024-10-25", "2024-10-28", price_quality="strict")
    assert error.value.session_gaps == flagged.attrs["session_gaps"]

    offline = build_fo_lake(make_lake, clock, http)
    offline._equity_evidence = evidence(_gap())
    coverage = offline.fo_price_coverage("NIFTY", "2024-10-25", "2024-10-28", cache="offline")
    assert _status(coverage) == "provider_gap_reviewed"

    pin = lake.snapshot_fo_contracts("2024-10-25", "2024-10-28")
    later = build_fo_lake(make_lake, clock, http)
    later._equity_evidence = evidence()  # the evidence changes; the pin keeps its gap
    pinned = later.fo_price_coverage("NIFTY", "2024-10-25", "2024-10-28", snapshot_id=pin)
    assert _status(pinned) == "provider_gap_reviewed"
    with pytest.raises(PriceQualityError, match="2024-10-28.*provider_gap_reviewed"):
        later.get_fo_prices(
            "NIFTY", "2024-10-25", "2024-10-28", snapshot_id=pin, price_quality="strict"
        )


def test_march_30_2021_is_an_approved_missing_fo_bhavcopy_on_an_open_session(
    make_lake, clock, http
):
    lake = build_fo_lake(make_lake, clock, http, calendar_with(2021))
    first, missing, last = "2021-03-26", "2021-03-30", "2021-03-31"
    future = NIFTY_OCT.but(expiry="2021-04-29")
    serve_fo_session(http, first, [future])
    serve_fo_session(http, last, [future])
    serve_cm(http, missing, [bar("ACME", 10)])
    candidate = lake.equity_evidence.all_facts["nse_fo_bhavcopy_missing_2021_03_30"]
    archive = candidate.payload["probed"][0]["url"]
    http.payloads[archive] = None
    alternate_oi = "https://nsearchives.nseindia.com/content/nsccl/fao_participant_oi_30032021.csv"
    http.payloads[alternate_oi] = b"Client Type,Future Index Long,Future Index Short\nClient,100,90"
    market_activity = "https://nsearchives.nseindia.com/archives/fo/mkt/fo30032021.zip"
    http.payloads[market_activity] = b"synthetic alternate report"

    cm = lake.get_equity_prices("ACME", missing, missing, price_quality="strict")
    assert cm["backtest_eligible"].item()
    coverage = lake.fo_price_coverage("NIFTY", first, last)
    sessions = coverage.sessions.set_index("date")
    assert sessions.loc["2021-03-29", ["calendar_status", "file_status"]].tolist() == [
        "closed",
        "closed",
    ]
    assert sessions.loc[missing, ["calendar_status", "file_status"]].tolist() == [
        "open",
        "provider_gap_reviewed",
    ]
    assert sessions.loc[[first, last], "file_status"].tolist() == ["valid", "valid"]
    assert coverage.gaps["reason"].tolist() == ["provider_gap_reviewed"]
    assert coverage.summary["closed_days"] == 3
    assert coverage.summary["failed_days"] == 0 and coverage.summary["reviewed_gap_days"] == 1
    assert not coverage.summary["market_files_complete"]
    assert coverage.summary["market_files_complete_except_reviewed_gaps"]
    bars = lake.get_fo_prices("NIFTY", first, last)
    assert bars["session_date"].dt.date.astype(str).tolist() == [first, last]
    with pytest.raises(PriceQualityError, match=missing):
        lake.get_fo_prices("NIFTY", first, last, price_quality="strict")
    assert archive in http.calls
    assert alternate_oi not in http.calls and market_activity not in http.calls
    offline = lake.fo_price_coverage("NIFTY", missing, missing, cache="offline")
    assert _status(offline, missing) == "provider_gap_reviewed"


def test_an_unapproved_gap_or_a_bad_file_is_still_a_failure(make_lake, clock, http):
    serve_sessions(http, ["2024-10-25"])
    lake = build_fo_lake(make_lake, clock, http)
    lake._equity_evidence = evidence(_gap(), approve=False)
    assert _status(lake.fo_price_coverage("NIFTY", "2024-10-25", "2024-10-28")) == (
        "archive_missing_open"
    )
    serve_fo_session(http, "2024-10-28", [NIFTY_OCT.but(close="inf")])
    lake._equity_evidence = evidence(_gap())
    coverage = lake.fo_price_coverage("NIFTY", "2024-10-28", "2024-10-28")
    assert _status(coverage) == "invalid_file"  # a gap never hides a file that is bad


def test_a_pin_made_without_a_gap_keeps_its_failure(make_lake, clock, http):
    serve_sessions(http, ["2024-10-25"])
    lake = build_fo_lake(make_lake, clock, http)
    lake.fo_price_coverage("NIFTY", "2024-10-25", "2024-10-28")
    pin = lake.snapshot_fo_contracts("2024-10-25", "2024-10-28")
    lake._equity_evidence = evidence(_gap())
    pinned = lake.fo_price_coverage("NIFTY", "2024-10-25", "2024-10-28", snapshot_id=pin)
    assert _status(pinned) == "not_in_snapshot"


def test_a_file_nse_publishes_after_the_gap_is_stored_normally(make_lake, clock, http):
    serve_sessions(http, ["2024-10-25", "2024-10-28"])
    lake = build_fo_lake(make_lake, clock, http)
    lake._equity_evidence = evidence(_gap())
    assert _status(lake.fo_price_coverage("NIFTY", "2024-10-25", "2024-10-28")) == "valid"


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"dataset": "nse_cm_bhavcopy"}, "dataset must be one of"),
        ({"segment": "CM"}, "files are segment FO"),
        ({"probed": []}, "probed must list"),
        ({"probed": [{"url": "https://x", "status": 500}]}, "404 on every probed URL"),
        ({"key": "30-03-2021"}, "key"),
    ],
)
def test_source_file_gap_payload_checks(changes, message):
    with pytest.raises(EvidenceError, match=message):
        evidence(_gap(**changes))


def test_a_source_file_gap_cannot_be_a_fact():
    with pytest.raises(EvidenceError, match="recorded as a known_gap"):
        evidence(_gap() | {"state": "fact"})


def test_a_cut_off_session_file_is_an_incomplete_download_not_an_invalid_file(
    fo_lake, http, lake_folder
):
    url = serve_fo_session(http, "2024-10-25", [NIFTY_OCT])
    whole = http.payloads[url]
    http.payloads[url] = whole[: len(whole) // 2]
    coverage = fo_lake.fo_price_coverage("NIFTY", "2024-10-25", "2024-10-25")
    assert coverage.sessions["file_status"].tolist() == ["incomplete_download"]
    assert coverage.summary["failed_days"] == 1
    (saved,) = (lake_folder / "_rejected").rglob("*.bin")
    assert saved.read_bytes() == whole[: len(whole) // 2]
    http.payloads[url] = whole  # a later run gets the whole file and stores it
    coverage = fo_lake.fo_price_coverage("NIFTY", "2024-10-25", "2024-10-25")
    assert coverage.sessions["file_status"].tolist() == ["valid"]


def test_market_file_completeness_is_separate_from_contract_gaps(fo_lake, http):
    serve_sessions(http, OCT_WEEK[:2])
    serve_fo_session(http, OCT_WEEK[2], [NIFTY_OCT, NIFTY_PUT])  # the call is missing on 29-Oct
    serve_sessions(http, OCT_WEEK[3:])
    coverage = fo_lake.fo_price_coverage("NIFTY", OCT_WEEK[0], OCT_WEEK[-1])
    assert coverage.summary["market_files_complete"] and coverage.summary["valid_files"] == 5
    contracts = coverage.contracts.set_index("contract_key")
    call = contracts.loc["NSE:FO:IDX:NIFTY:OPT:2024-10-31:24500.00:CE"]
    assert (call.sessions_present, call.gap_sessions, call.contract_complete) == (4, 1, False)
    future_row = contracts.loc[NIFTY_OCT_KEY]
    assert (future_row.sessions_present, future_row.contract_complete) == (5, True)
    assert future_row.first_observed == pd.Timestamp(OCT_WEEK[0])
    assert future_row.last_observed == pd.Timestamp(OCT_WEEK[-1])
    assert future_row.contract_status == "observed"


def test_absent_from_valid_file_is_a_gap_not_a_zero_bar(fo_lake, http):
    serve_sessions(http, OCT_WEEK[:1])
    serve_fo_session(http, OCT_WEEK[1], [NIFTY_OCT])
    serve_sessions(http, OCT_WEEK[2:3])
    coverage = fo_lake.fo_price_coverage("NIFTY", OCT_WEEK[0], OCT_WEEK[2])
    gaps = coverage.gaps[coverage.gaps["contract_key"].str.contains(":OPT:")]
    assert set(gaps["reason"]) == {"absent_from_valid_file"}
    assert set(gaps["session_date"]) == {pd.Timestamp(OCT_WEEK[1])}
    bars = fo_lake.get_fo_prices("NIFTY", OCT_WEEK[0], OCT_WEEK[2], option_type="CE")
    assert pd.Timestamp(OCT_WEEK[1]) not in set(bars["session_date"])
    unverified = fo_lake.fo_price_coverage("NIFTY", OCT_WEEK[0], OCT_WEEK[4])
    late = unverified.gaps[unverified.gaps["session_date"] >= pd.Timestamp(OCT_WEEK[3])]
    assert late.empty  # after the last observation is not inside the contract's span
    serve_sessions(http, OCT_WEEK[4:])
    spanned = fo_lake.fo_price_coverage(
        "NIFTY", OCT_WEEK[0], OCT_WEEK[4], contracts=[NIFTY_OCT_KEY]
    )
    row = spanned.contracts.iloc[0]
    assert (row.unverified_sessions, row.contract_complete) == (1, False)
    reasons = spanned.gaps.set_index("session_date")["reason"]
    assert reasons[pd.Timestamp(OCT_WEEK[3])] == "archive_missing_open"


def test_unknown_contract_is_not_observed_in_coverage(fo_lake, http):
    serve_sessions(http, OCT_WEEK[:1])
    typo = "NSE:FO:IDX:NIFTY:FUT:2024-10-30"
    coverage = fo_lake.fo_price_coverage(
        "NIFTY", "2024-10-25", "2024-10-25", contracts=[typo, NIFTY_OCT_KEY]
    )
    status = coverage.contracts.set_index("contract_key")["contract_status"]
    assert status.to_dict() == {NIFTY_OCT_KEY: "observed", typo: "not_observed"}
    missing = coverage.contracts.set_index("contract_key").loc[typo]
    assert missing.sessions_present == 0 and not missing.contract_complete
    with pytest.raises(ValueError, match="resolve_fo_contract"):
        fo_lake.fo_price_coverage(None, "2024-10-25", "2024-10-25", contracts=[35382])
    with pytest.raises(ValueError, match="RELIANCE"):
        fo_lake.fo_price_coverage("NIFTY", "2024-10-25", "2024-10-25", contracts=[REL_FUT_KEY])


@pytest.mark.parametrize(
    "filters",
    [
        {},
        {"instrument": "OPTIDX"},
        {"option_type": "call"},
        {"strike": "24500"},
        {"expiry": "2024-10-31"},
    ],
)
def test_coverage_filters_match_get_fo_prices(fo_lake, http, filters):
    serve_sessions(http, OCT_WEEK[:2])
    coverage = fo_lake.fo_price_coverage(None, OCT_WEEK[0], OCT_WEEK[1], **filters)
    bars = fo_lake.get_fo_prices(None, OCT_WEEK[0], OCT_WEEK[1], **filters)
    assert set(coverage.contracts["contract_id"]) == set(bars["contract_id"])
    assert master_calls(http) == []


def test_coverage_incomplete_with_future_or_not_yet_available_days(fo_lake, http, clock):
    clock.set_india_time(2025, 1, 10, 16, 0)  # Friday's file isn't final yet
    serve_sessions(http, ["2025-01-09"], [NIFTY_OCT.but(expiry="2025-01-30")])
    coverage = fo_lake.fo_price_coverage("NIFTY", "2025-01-09", "2025-01-13")
    status = coverage.sessions.set_index("date")["file_status"]
    assert status["2025-01-10"] == "not_yet_available" and status["2025-01-13"] == "future"
    assert coverage.summary["not_yet_available_days"] == 4
    assert coverage.summary["failed_days"] == 0 and coverage.summary["unresolved_days"] == 0
    assert not coverage.summary["market_files_complete"]


# ----- Pins, as_of and old versions -----


def correct(http, close):
    serve_sessions(http, OCT_WEEK[:1], [NIFTY_OCT.but(close=close), NIFTY_CALL])


def test_contract_pin_reproduces_prices_until_they_are_pruned(fo_lake, http):
    serve_sessions(http, OCT_WEEK[:1])
    first = fo_lake.get_fo_prices("NIFTY", OCT_WEEK[0], OCT_WEEK[0])
    pin = fo_lake.snapshot_fo_contracts(OCT_WEEK[0], OCT_WEEK[0])
    correct(http, "10.50")
    current = fo_lake.get_fo_prices("NIFTY", OCT_WEEK[0], OCT_WEEK[0], cache="refresh")
    assert current.set_index("contract_key").loc[NIFTY_OCT_KEY, "close"] == 10.5
    pinned = fo_lake.get_fo_prices("NIFTY", OCT_WEEK[0], OCT_WEEK[0], snapshot_id=pin)
    pd.testing.assert_frame_equal(pinned, first)
    correct(http, "10.75")
    fo_lake.get_fo_prices("NIFTY", OCT_WEEK[0], OCT_WEEK[0], cache="refresh")
    fo_lake.prune("nse_fo_session_contracts", OCT_WEEK[0])
    with pytest.raises(HistoryUnavailableError):
        fo_lake.get_fo_prices("NIFTY", OCT_WEEK[0], OCT_WEEK[0], snapshot_id=pin)


def test_as_of_reads_the_prior_session_revision(fo_lake, http):
    serve_sessions(http, OCT_WEEK[:1])
    first = fo_lake.get_fo_prices("NIFTY", OCT_WEEK[0], OCT_WEEK[0])
    correct(http, "10.50")
    fo_lake.get_fo_prices("NIFTY", OCT_WEEK[0], OCT_WEEK[0], cache="refresh")
    moment = first["available_at"].max()
    old = fo_lake.get_fo_prices("NIFTY", OCT_WEEK[0], OCT_WEEK[0], as_of=moment)
    pd.testing.assert_frame_equal(old, first)


def test_price_only_pin_survives_an_evidence_version_change(fo_lake, http, monkeypatch):
    serve_day(http, OCT_WEEK[0], "2024-10-24", MARKET)
    first = fo_lake.get_fo_prices("NIFTY", OCT_WEEK[0], OCT_WEEK[0], with_specs=True)
    pin = fo_lake.snapshot_fo_contracts(OCT_WEEK[0], OCT_WEEK[0])
    monkeypatch.setattr("dsc_datalake.data_lake.FO_EVIDENCE_VERSION", "a-later-review")
    pinned = fo_lake.get_fo_prices("NIFTY", OCT_WEEK[0], OCT_WEEK[0], snapshot_id=pin)
    pd.testing.assert_frame_equal(pinned, first.loc[:, FO_BAR_COLUMNS], check_like=False)
    coverage = fo_lake.fo_price_coverage("NIFTY", OCT_WEEK[0], OCT_WEEK[0], snapshot_id=pin)
    assert coverage.summary["market_files_complete"]


def test_with_specs_pin_refuses_another_evidence_version(fo_lake, http, monkeypatch):
    serve_day(http, OCT_WEEK[0], "2024-10-24", MARKET)
    fo_lake.get_fo_prices("NIFTY", OCT_WEEK[0], OCT_WEEK[0], with_specs=True)
    pin = fo_lake.snapshot_fo_contracts(OCT_WEEK[0], OCT_WEEK[0])
    monkeypatch.setattr("dsc_datalake.data_lake.FO_EVIDENCE_VERSION", "a-later-review")
    with pytest.raises(ValueError, match="evidence version"):
        fo_lake.get_fo_prices("NIFTY", OCT_WEEK[0], OCT_WEEK[0], snapshot_id=pin, with_specs=True)


def version_1_pin(make_lake, clock, http):
    """A pin made by a lake whose session files are the DSC-32 (version 1) dataset."""
    serve_day(http, OCT_WEEK[0], "2024-10-24", MARKET)
    old = build_fo_lake(make_lake, clock, http)
    old._datasets[SESSION] = (replace(nse_fo_session_contracts, version=1), old._find(SESSION)[1])
    old.get_fo_contract_specs(NIFTY_OCT_KEY, OCT_WEEK[0], resolve_underlying=False)
    return old.snapshot_fo_contracts(OCT_WEEK[0], OCT_WEEK[0])


def test_version_1_pin_raises_history_unavailable_for_prices_and_specs(make_lake, clock, http):
    pin = version_1_pin(make_lake, clock, http)
    lake = build_fo_lake(make_lake, clock, http)
    with pytest.raises(HistoryUnavailableError, match="dataset version 1"):
        lake.get_fo_prices("NIFTY", OCT_WEEK[0], OCT_WEEK[0], snapshot_id=pin)
    with pytest.raises(HistoryUnavailableError, match="dataset version 1"):
        lake.get_fo_contract_specs(NIFTY_OCT_KEY, OCT_WEEK[0], snapshot_id=pin)


def test_version_1_pin_is_reported_in_price_coverage(make_lake, clock, http):
    pin = version_1_pin(make_lake, clock, http)
    lake = build_fo_lake(make_lake, clock, http)
    coverage = lake.fo_price_coverage("NIFTY", OCT_WEEK[0], OCT_WEEK[0], snapshot_id=pin)
    day = coverage.sessions.iloc[0]
    assert day.file_status == "history_unavailable" and "version 2" in day.detail
    assert not coverage.summary["market_files_complete"]


def test_units_attr_names_every_quantity_column():
    bars = bars_of([NIFTY_OCT])
    quantities = {
        c for c in FO_BAR_COLUMNS if c != "token" and str(bars[c].dtype) in ("float64", "Int64")
    }
    assert quantities | {"strike"} == set(bars.attrs["units"])


def test_price_calls_point_unresolved_days_to_fo_price_coverage(fo_lake, caplog):
    fo_lake.get_fo_prices("NIFTY", "2018-03-03", "2018-03-04")
    assert "See fo_price_coverage" in caplog.text
    assert "See fo_contract_coverage" not in caplog.text
    caplog.clear()
    fo_lake.find_fo_contracts("NIFTY", "2018-03-03")
    assert "See fo_contract_coverage" in caplog.text


def test_offline_read_of_an_older_version_says_so(make_lake, clock, http):
    version_1_pin(make_lake, clock, http)
    lake = build_fo_lake(make_lake, clock, http)
    for call in (
        lambda: lake.get_fo_prices("NIFTY", OCT_WEEK[0], OCT_WEEK[0], cache="offline"),
        lambda: lake.find_fo_contracts("NIFTY", OCT_WEEK[0], cache="offline"),
    ):
        with pytest.raises(CacheMissError, match="another dataset version"):
            call()


def test_price_unit_and_expiry_session():
    bars = bars_of([REL_FUT, NIFTY_OCT.but(expiry="2024-10-25")]).set_index("underlying_symbol")
    assert bars.loc["RELIANCE", "price_unit"] == "inr_per_share"
    assert bars.loc["NIFTY", "price_unit"] == "index_points"
    assert bars.loc["NIFTY", "expiry_session"] and not bars.loc["RELIANCE", "expiry_session"]


def test_counts_up_to_int64_stay_exact_through_parsing_and_bars():
    big = str(2**63 - 1)
    row = udiff([NIFTY_OCT.but(oi=big, chg_oi=str(2**53 + 1), lot=1)]).iloc[0]
    assert row.open_interest == 2**63 - 1 and row.change_in_oi == 2**53 + 1
    bar = bars_of([NIFTY_OCT.but(oi=big, chg_oi=str(2**53 + 1), lot=1)]).iloc[0]
    assert bar.open_interest_raw == 2**63 - 1 and bar.open_interest_contracts == 2**63 - 1
    assert bar.change_in_oi_contracts == 2**53 + 1
    with pytest.raises(InvalidArchiveError):  # beyond int64: rejected, never wrapped
        udiff([NIFTY_OCT.but(oi=str(2**63))])


def test_known_at_excludes_same_day_and_late_backfill_for_futures_and_options(fo_lake, http, clock):
    day = "2024-10-25"
    serve_fo_session(http, day, [NIFTY_OCT, NIFTY_CALL])
    historical = fo_lake.get_fo_prices("NIFTY", day, day)
    assert set(historical["instrument"]) == {"FUTIDX", "OPTIDX"}
    for early in (
        f"{day}T15:30:00+05:30",
        "2024-10-28T09:15:00+05:30",
        pd.Timestamp(clock()) - pd.Timedelta(microseconds=1),
    ):
        with pytest.raises(HistoryUnavailableError):
            fo_lake.get_fo_prices("NIFTY", day, day, known_at=early)
    pd.testing.assert_frame_equal(
        historical,
        fo_lake.get_fo_prices("NIFTY", day, day, known_at=clock()),
    )
    with pytest.raises(ValueError, match="timezone-aware"):
        fo_lake.get_fo_prices("NIFTY", day, day, known_at=day)
    with pytest.raises(ValueError, match="with_specs"):
        fo_lake.get_fo_prices("NIFTY", day, day, known_at=clock(), with_specs=True)


def test_known_at_does_not_read_a_later_corrected_bar(fo_lake, http):
    day = OCT_WEEK[0]
    serve_sessions(http, OCT_WEEK[:1])
    original = fo_lake.get_fo_prices("NIFTY", day, day)
    cutoff = original["available_at"].max()
    correct(http, "10.50")
    corrected = fo_lake.get_fo_prices("NIFTY", day, day, cache="refresh")
    assert corrected.set_index("contract_key").loc[NIFTY_OCT_KEY, "close"] == 10.5
    pd.testing.assert_frame_equal(
        original, fo_lake.get_fo_prices("NIFTY", day, day, known_at=cutoff)
    )
    with pytest.raises(ValueError, match="later than known_at"):
        fo_lake.get_fo_prices(
            "NIFTY", day, day, as_of=corrected["available_at"].max(), known_at=cutoff
        )
    with pytest.raises(ValueError, match="snapshot_id"):
        fo_lake.get_fo_prices("NIFTY", day, day, snapshot_id="not-read", known_at=cutoff)


def test_observed_intraday_specs_use_only_the_prior_master(fo_lake, http, clock):
    day = "2024-10-25"
    prior = "2024-10-24"
    serve_master(http, prior, [NIFTY_OCT, NIFTY_CALL])
    clock.set_india_time(2024, 10, 24, 20)
    fo_lake.get("nse_fo_contract_master", keys=prior)
    clock.set_india_time(2024, 10, 25, 9)
    fo_lake.get_exchange_calendar(prior, day)
    with pytest.raises(UnknownIdentityError):
        fo_lake.get_fo_contract_specs([NIFTY_OCT_KEY, NIFTY_CALL.token], day, known_at=clock())

    clock.advance(minutes=15)
    specs = fo_lake.get_fo_contract_specs([NIFTY_OCT_KEY, NIFTY_CALL.token], day, known_at=clock())
    assert set(specs["instrument"]) == {"FUTIDX", "OPTIDX"}
    assert specs["master_sha256"].notna().all() and specs["session_sha256"].isna().all()
    assert specs["units_per_contract"].tolist() == [25, 25]
    assert session_calls(http) == []

    clock.set_india_time(2024, 10, 25, 15, 30)
    with pytest.raises(HistoryUnavailableError):
        fo_lake.get_fo_contract_specs(NIFTY_OCT_KEY, day, known_at=clock())
    assert session_calls(http) == []
