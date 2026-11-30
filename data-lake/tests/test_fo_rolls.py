"""Futures roll maps, continuous series and roll-day PnL (DSC-33), offline.

The pure builders run on synthetic bars (`roll_bars`) and calendars (`roll_calendar`) so every
rule can be pinned exactly; the lake calls run on synthetic NSE files served by `FakeHttp`.
Values that matter mirror the gate-0 probe of real files: NIFTY's November 2024 future crossed
the October one on 30-Oct-2024, the January 2025 future kept the 25 lot while February's was 75,
and the BANKNIFTY March 2024 future was re-dated on 29-Feb-2024.
"""

from dataclasses import replace
from datetime import date
from decimal import Decimal

import numpy as np
import pandas as pd
import pyarrow as pa
import pytest
from corporate_action_fixtures import FakeHttp
from nse_fo_fixtures import (
    Leg,
    calendar_with_2023,
    future,
    redating,
    roll_bars,
    roll_calendar,
    serve_day,
    serve_days,
    session_days,
)
from nse_fo_fixtures import fo_lake as build_fo_lake

from dsc_datalake import FetchFailedError, UnknownIdentityError, fo_notional
from dsc_datalake.datasets.fo_contract_specs import AMENDMENT_COLUMNS
from dsc_datalake.datasets.fo_rolls import (
    CONTINUOUS_COLUMNS,
    CONTINUOUS_SCHEMA,
    ROLL_MAP_COLUMNS,
    ROLL_MAP_SCHEMA,
    ROLL_VERSION,
    RollInputs,
    build_continuous_futures,
    build_roll_map,
)
from dsc_datalake.datasets.nse_fo_contracts import contract_id

SEP, OCT, NOV, DEC = "2024-09-26", "2024-10-31", "2024-11-28", "2024-12-26"
CLOSED_2024 = ["2024-10-02", "2024-11-15"]
DAYS = session_days("2024-09-16", "2024-11-29", CLOSED_2024)
SEP_LEG, OCT_LEG = Leg(SEP, base=23900), Leg(OCT, base=24000)
NOV_LEG, DEC_LEG = Leg(NOV, base=24100), Leg(DEC, base=24200, listed_from="2024-09-27")
LEGS = [SEP_LEG, OCT_LEG, NOV_LEG, DEC_LEG]


def cid(expiry: str, symbol: str = "NIFTY") -> str:
    return contract_id(f"NSE:FO:IDX:{symbol}:FUT:{expiry}")


def make_inputs(
    days=DAYS,
    legs=LEGS,
    *,
    start="2024-10-21",
    today="2025-01-10",
    calendar=None,
    amendments=(),
    bars=None,
):
    first = days[0]
    return RollInputs(
        bars=roll_bars(days, legs) if bars is None else bars,
        calendar=roll_calendar(first, "2025-03-31", CLOSED_2024) if calendar is None else calendar,
        amendments=pd.DataFrame(list(amendments), columns=AMENDMENT_COLUMNS),
        start=date.fromisoformat(start),
        today=date.fromisoformat(today),
        evidence_version="test-evidence",
    )


def by_day(frame: pd.DataFrame) -> pd.DataFrame:
    return frame.set_index(frame["session_date"].dt.strftime("%Y-%m-%d"))


def roll_days(frame: pd.DataFrame) -> list[str]:
    return frame.loc[frame["roll"], "session_date"].dt.strftime("%Y-%m-%d").tolist()


# ----- The expiry rule, candidates and the warm-up -----


def test_n0_rolls_on_the_expiry_session_into_the_next_contract():
    frame = by_day(build_roll_map(make_inputs()))
    assert roll_days(frame) == ["2024-10-31", "2024-11-28"]
    expiry = frame.loc["2024-10-31"]
    assert (expiry.held_contract_id, expiry.target_contract_id) == (cid(OCT), cid(NOV))
    assert (expiry.trigger, expiry.decision_status, expiry.execution_status) == (
        "sessions_window",
        "triggered",
        "executed",
    )
    assert expiry.held_after_contract_id == cid(NOV)
    assert expiry.decision_session == pd.Timestamp("2024-10-30")
    assert frame.loc["2024-11-01", "held_contract_id"] == cid(NOV)
    assert (frame.loc["2024-10-30", "decision_status"], frame.loc["2024-10-30", "roll"]) == (
        "hold",
        False,
    )


def test_n_counts_trading_sessions_not_weekdays():
    # 30-Oct closed: with N=2 the two sessions left after 28-Oct are 29 and 31 October.
    closed = [*CLOSED_2024, "2024-10-30"]
    days = session_days("2024-09-16", "2024-11-29", closed)
    calendar = roll_calendar(days[0], "2025-03-31", closed)
    frame = by_day(build_roll_map(make_inputs(days, calendar=calendar), sessions_before=2))
    assert roll_days(frame)[0] == "2024-10-28"
    assert frame.loc["2024-10-28", ["sessions_left_min", "sessions_left_max"]].tolist() == [2, 2]
    plain = by_day(build_roll_map(make_inputs(), sessions_before=2))
    assert roll_days(plain)[0] == "2024-10-29"


def test_without_publication_evidence_every_day_is_a_possible_session():
    # 2018-like: expiry Tuesday 27-Mar; N=2 truly means rolling on Friday 23-Mar.
    legs = [Leg("2018-03-27", base=10000), Leg("2018-04-26", base=10100)]
    days = session_days("2018-02-01", "2018-04-10")
    unknown = roll_calendar(days[0], "2018-06-30", published=None)
    frame = by_day(
        build_roll_map(
            make_inputs(days, legs, start="2018-03-19", calendar=unknown), sessions_before=2
        )
    )
    friday = frame.loc["2018-03-23"]
    assert friday.decision_status == "unresolved:sessions_unknown" and not friday.roll
    assert (friday.sessions_left_min, friday.sessions_left_max) == (0, 4)
    assert friday.calendar_basis == "no_publication_evidence" and not friday.provisional
    assert roll_days(frame)[0] == "2018-03-26"
    known = roll_calendar(days[0], "2018-06-30")
    exact = build_roll_map(
        make_inputs(days, legs, start="2018-03-19", calendar=known), sessions_before=2
    )
    assert roll_days(exact)[0] == "2018-03-23"
    assert set(exact["calendar_basis"]) == {"point_in_time"}


def test_n0_is_exact_without_any_calendar_evidence():
    legs = [Leg("2018-03-27", base=10000), Leg("2018-04-26", base=10100)]
    days = session_days("2018-02-01", "2018-04-10")
    frame = build_roll_map(make_inputs(days, legs, start="2018-03-19", calendar={}))
    assert roll_days(frame) == ["2018-03-27"]


def test_a_window_past_the_lakes_calendar_is_provisional():
    days = session_days("2024-09-16", "2024-10-28", CLOSED_2024)
    calendar = {
        d: r
        for d, r in roll_calendar(days[0], "2024-12-31").items()
        if d.isoformat() <= "2024-10-28"
    }
    frame = by_day(
        build_roll_map(
            make_inputs(days, start="2024-09-23", today="2024-10-28", calendar=calendar),
            sessions_before=2,
        )
    )
    last = frame.loc["2024-10-28"]
    assert last.provisional and last.calendar_basis == "point_in_time"
    assert (last.sessions_left_min, last.sessions_left_max) == (0, 3)
    assert last.decision_status == "unresolved:sessions_unknown"
    # September's window ends before today, so that row is final.
    assert not frame.loc["2024-09-23", "provisional"]
    assert frame.loc["2024-09-23", "held_contract_id"] == cid(SEP)


def test_an_expiry_conflict_holds_until_the_expiry_session():
    conflicted = replace(OCT_LEG, conflict={d: "actual_expiry_differs" for d in DAYS})
    frame = by_day(
        build_roll_map(make_inputs(legs=[SEP_LEG, conflicted, NOV_LEG, DEC_LEG]), sessions_before=2)
    )
    assert frame.loc["2024-10-29", "decision_status"] == "unresolved:expiry_conflict"
    assert roll_days(frame)[0] == "2024-10-31"


def test_duplicate_successor_expiries_never_choose_a_target():
    twin = Leg(NOV, base=24150, key="NSE:FO:IDX:NIFTY:FUT:2024-11-28X")
    frame = by_day(build_roll_map(make_inputs(legs=[*LEGS, twin])))
    expiry = frame.loc["2024-10-31"]
    assert expiry.execution_status == "failed:duplicate_expiry" and not expiry.roll
    assert pd.isna(expiry.target_contract_id) and pd.isna(expiry.held_after_contract_id)
    restart = frame.loc["2024-11-01"]
    assert restart.break_reason == "roll_failed" and restart.execution_status == "entered"
    # Two Novembers are never chosen between: the restart takes the nearest unambiguous one.
    assert restart.held_after_contract_id == cid(DEC)


def test_a_contract_listed_only_on_the_roll_session_is_never_its_target():
    late_nov = replace(NOV_LEG, listed_from="2024-10-31")
    frame = by_day(build_roll_map(make_inputs(legs=[SEP_LEG, OCT_LEG, late_nov, DEC_LEG])))
    expiry = frame.loc["2024-10-31"]
    # S = 30-Oct lists October and December only, so the successor is December, never a
    # contract first seen in the expiry session's own file.
    assert expiry.target_contract_id == cid(DEC) and expiry.roll


def test_no_successor_on_s_fails_at_expiry_and_restarts_when_one_is_listed():
    late = [SEP_LEG, OCT_LEG, replace(NOV_LEG, listed_from="2024-10-31")]
    frame = by_day(build_roll_map(make_inputs(legs=late)))
    expiry = frame.loc["2024-10-31"]
    assert expiry.execution_status == "failed:no_successor" and pd.isna(expiry.target_contract_id)
    restart = frame.loc["2024-11-01"]
    assert restart.break_reason == "no_successor"
    assert pd.isna(restart.held_contract_id) and restart.execution_status == "entered"
    assert restart.held_after_contract_id == cid(NOV)
    assert frame.loc["2024-11-04", "held_contract_id"] == cid(NOV)


def test_the_holding_never_moves_past_the_second_nearest_future():
    frame = build_roll_map(make_inputs(start="2024-09-16"), sessions_before=15)
    for row in frame.itertuples():
        if pd.isna(row.held_contract_id):
            continue
        listed = sorted(
            leg.expiry for leg in LEGS if leg.expiry >= row.session_date.strftime("%Y-%m-%d")
        )
        assert row.held_expiry_date.strftime("%Y-%m-%d") in listed[:2]


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"rule": "momentum"}, "rule"),
        ({"sessions_before": 16}, "sessions_before"),
        ({"sessions_before": -1}, "sessions_before"),
        ({"sessions_before": True}, "sessions_before"),
        ({"sessions_before": 2.0}, "sessions_before"),
    ],
)
def test_bad_rule_options_raise(options, message):
    with pytest.raises(ValueError, match=message):
        build_roll_map(make_inputs(), **options)


def test_option_bars_never_roll():
    bars = roll_bars(DAYS, LEGS)
    bars.loc[0, "instrument"] = "OPTIDX"
    with pytest.raises(ValueError, match="Options never roll"):
        build_roll_map(make_inputs(bars=bars))


def test_roll_map_has_the_exact_schema_attrs_and_lineage():
    frame = build_roll_map(make_inputs())
    assert list(frame.columns) == ROLL_MAP_COLUMNS
    pa.Table.from_pandas(frame, schema=ROLL_MAP_SCHEMA, preserve_index=False, safe=True)
    assert frame.attrs["dsc_frame"] == "nse_fo_roll_map" and frame.attrs["executable"] is False
    assert (
        frame.attrs["roll_version"] == ROLL_VERSION and "slippage" in frame.attrs["execution_model"]
    )
    assert frame.attrs["roll_rule"] == "expiry:sessions_before=0"
    assert (frame["roll_version"] == ROLL_VERSION).all()
    row = by_day(frame).loc["2024-10-31"]
    assert row.session_evidence_url.endswith("2024-10-31.zip")
    assert row.decision_evidence_sha256 == f"{20241030:064x}"
    assert row.available_at >= pd.Timestamp("2024-10-31 14:00", tz="UTC")
    assert frame["session_date"].min() == pd.Timestamp("2024-10-21")


def test_no_bars_give_a_typed_empty_frame():
    frame = build_roll_map(make_inputs(bars=roll_bars(DAYS, LEGS).iloc[0:0]))
    assert frame.empty and list(frame.columns) == ROLL_MAP_COLUMNS


# ----- No future information -----


def window(start, end="2024-11-29"):
    """Inputs as a lake call over [start, end] would read them: from start - 45 days."""
    first = (pd.Timestamp(start) - pd.Timedelta(days=45)).strftime("%Y-%m-%d")
    days = [d for d in DAYS if first <= d <= end]
    return make_inputs(days, start=start)


@pytest.mark.parametrize("rule", ["expiry", "open_interest"])
def test_overlapping_starts_agree_on_every_canonical_row(rule):
    legs = oi_legs()
    base = build_continuous_futures(
        window_with(legs, "2024-10-01"),
        units=75,
        rule=rule,
        sessions_before=2,
        adjustment="difference",
    )
    for start in ["2024-10-07", "2024-10-25", "2024-10-31", "2024-11-01", "2024-11-12"]:
        later = build_continuous_futures(
            window_with(legs, start),
            units=75,
            rule=rule,
            sessions_before=2,
            adjustment="difference",
        )
        assert (later["state_basis"] == "canonical").all()
        same = base[base["session_date"] >= pd.Timestamp(start)].reset_index(drop=True)
        relative = ["continuous_price", "adjustment_offset", "adjustment_factor", "stretch_start"]
        pd.testing.assert_frame_equal(later.drop(columns=relative), same.drop(columns=relative))
        shift = (later["continuous_price"] - same["continuous_price"]).dropna().round(9).unique()
        assert len(shift) == 1  # one constant offset per stretch (no breaks here)


def window_with(legs, start, end="2024-11-29"):
    first = (pd.Timestamp(start) - pd.Timedelta(days=45)).strftime("%Y-%m-%d")
    days = [d for d in DAYS if first <= d <= end]
    return make_inputs(days, legs, start=start)


@pytest.mark.parametrize("rule", ["expiry", "open_interest"])
def test_extending_end_never_changes_earlier_rows(rule):
    legs = oi_legs()
    full = build_continuous_futures(
        window_with(legs, "2024-10-14"), units=25, rule=rule, sessions_before=2, adjustment="ratio"
    )
    for end in ["2024-10-28", "2024-10-30", "2024-10-31", "2024-11-05"]:
        short = build_continuous_futures(
            window_with(legs, "2024-10-14", end),
            units=25,
            rule=rule,
            sessions_before=2,
            adjustment="ratio",
        )
        pd.testing.assert_frame_equal(
            short, full[full["session_date"] <= pd.Timestamp(end)].reset_index(drop=True)
        )


@pytest.mark.parametrize("cut", ["2024-10-25", "2024-10-29", "2024-10-31"])
def test_changing_data_after_a_session_never_changes_rows_up_to_it(cut):
    legs = oi_legs()
    plain = build_continuous_futures(
        window_with(legs, "2024-10-14"), units=25, rule="open_interest", adjustment="difference"
    )
    noisy = [
        replace(
            leg,
            settle={d: leg.base * 3 for d in DAYS if d > cut},
            oi={**(leg.oi or {}), **{d: 7 for d in DAYS if d > cut}},
        )
        for leg in legs
    ]
    changed = build_continuous_futures(
        window_with(noisy, "2024-10-14"), units=25, rule="open_interest", adjustment="difference"
    )
    up_to = pd.Timestamp(cut)
    pd.testing.assert_frame_equal(
        changed[changed["session_date"] <= up_to], plain[plain["session_date"] <= up_to]
    )


def oi_legs():
    """October and November futures whose contract open interest crosses as in October 2024."""
    held = {d: 500000 - 1000 * i for i, d in enumerate(DAYS)}
    nxt = {d: 40000 + 1000 * i for i, d in enumerate(DAYS)}
    nxt["2024-10-29"] = 225745
    held["2024-10-29"] = 334090
    nxt["2024-10-30"], held["2024-10-30"] = 312699, 243207
    nov_held = {d: 600000 for d in DAYS}
    dec_next = {d: 50000 for d in DAYS}
    september = {d: 700000 - 30000 * i for i, d in enumerate(DAYS)}
    return [
        Leg(SEP, base=23900, oi=september),
        Leg(OCT, base=24000, oi=held),
        Leg(NOV, base=24100, oi={**nxt, **{d: nov_held[d] for d in DAYS if d > OCT}}),
        Leg(DEC, base=24200, oi=dec_next, listed_from="2024-09-27"),
    ]


# ----- The open-interest crossover, latching and execution -----


def oi_inputs(oct_oi, nov_oi, *, nov=None, oct_leg=None, **options):
    october = oct_leg or replace(OCT_LEG, oi={d: oct_oi.get(d, 500000) for d in DAYS})
    november = nov or replace(NOV_LEG, oi={d: nov_oi.get(d, 1000) for d in DAYS})
    september = replace(SEP_LEG, oi={d: 900000 for d in DAYS})
    december = replace(DEC_LEG, oi={d: 10 for d in DAYS})
    return make_inputs(legs=[september, october, november, december], **options)


def oi_map(inputs, **options):
    return by_day(build_roll_map(inputs, rule="open_interest", **options))


def test_a_crossover_on_s_rolls_on_the_next_session_only():
    frame = oi_map(oi_inputs({}, {"2024-10-24": 600000, "2024-10-25": 610000}))
    assert not frame.loc["2024-10-24", "roll"]  # its own crossover is known only after the close
    row = frame.loc["2024-10-25"]
    assert (row.roll, row.trigger, row.decision_session) == (
        True,
        "oi_crossover",
        pd.Timestamp("2024-10-24"),
    )
    assert (row.held_oi_contracts, row.target_oi_contracts) == (500000, 600000)
    assert roll_days(frame)[0] == "2024-10-25"


def test_the_roll_sessions_own_open_interest_never_changes_its_decision():
    plain = oi_map(oi_inputs({}, {"2024-10-24": 600000}))
    changed = oi_map(oi_inputs({}, {"2024-10-24": 600000, "2024-10-25": 1}))
    assert plain.loc["2024-10-25", "roll"] and changed.loc["2024-10-25", "roll"]
    noisy = oi_map(oi_inputs({}, {"2024-10-23": 999999}))
    assert (
        noisy.loc["2024-10-23", "decision_status"] == "hold" and not noisy.loc["2024-10-23", "roll"]
    )


def test_ties_and_leads_at_the_start_of_a_holding_are_not_crossovers():
    tied = oi_map(oi_inputs({"2024-10-24": 7000}, {"2024-10-24": 7000}))
    assert roll_days(tied)[0] == "2024-10-31"  # only the expiry backstop
    assert tied.loc["2024-10-31", "trigger"] == "backstop"
    # December leads November from the first decision of the November holding.
    leading = replace(DEC_LEG, oi={d: 10**7 for d in DAYS})
    inputs = make_inputs(
        legs=[
            SEP_LEG,
            replace(OCT_LEG, oi={d: 5 for d in DAYS}),
            replace(NOV_LEG, oi={d: 4 for d in DAYS}),
            leading,
        ]
    )
    frame = oi_map(inputs)
    assert frame.loc["2024-11-01", "decision_status"] == "no_crossover:lead_without_prior"
    assert frame.loc["2024-11-04", "decision_status"] == "hold"  # still leading: no crossing
    assert roll_days(frame)[-1] == "2024-11-28"


def test_open_interest_uses_contracts_never_raw_units():
    # The January 2025 case: raw units would cross two sessions before contract counts do.
    inputs = oi_inputs({}, {})
    bars = inputs.bars.copy()
    bars["open_interest_raw"] = 10**12  # never read
    frame = oi_map(replace(inputs, bars=bars))
    assert roll_days(frame)[0] == "2024-10-31"


def test_missing_open_interest_is_unresolved_and_the_backstop_still_rolls():
    nov = replace(NOV_LEG, oi={})
    frame = oi_map(oi_inputs({}, {}, nov=nov))
    assert frame.loc["2024-10-25", "decision_status"] == "unresolved:oi_missing:target"
    assert roll_days(frame)[0] == "2024-10-31"
    held_missing = oi_map(oi_inputs({}, {}, oct_leg=replace(OCT_LEG, oi={})))
    assert held_missing.loc["2024-10-25", "decision_status"] == "unresolved:oi_missing:held"


def test_legacy_sessions_have_no_contract_open_interest_so_only_the_backstop_rolls():
    legs = [
        Leg("2019-03-28", base=11000),
        Leg("2019-04-25", base=11100),
        Leg("2019-02-28", base=10900),
    ]
    days = session_days("2019-01-21", "2019-04-05")
    frame = by_day(
        build_roll_map(
            make_inputs(
                days, legs, start="2019-03-01", calendar=roll_calendar(days[0], "2019-06-30")
            ),
            rule="open_interest",
            sessions_before=2,
        )
    )
    assert frame.loc["2019-03-20", "decision_status"] == "unresolved:oi_missing:held"
    row = frame.loc["2019-03-26"]
    assert (row.roll, row.trigger) == (True, "backstop")


def test_a_latched_roll_survives_an_oi_reversal_and_waits_for_prices():
    nov = replace(
        NOV_LEG,
        oi={d: 1000 for d in DAYS} | {"2024-10-24": 600000, "2024-10-25": 1, "2024-10-28": 1},
        settle={"2024-10-25": None},
    )
    frame = oi_map(oi_inputs({}, {}, nov=nov))
    assert frame.loc["2024-10-25", "execution_status"] == "pending:target_settlement_missing"
    later = frame.loc["2024-10-28"]
    assert (later.decision_status, later.trigger, later.roll) == ("latched", "oi_crossover", True)
    assert later.target_contract_id == cid(NOV)


def test_pending_reasons_name_the_missing_leg():
    held_missing = replace(OCT_LEG, oi={d: 500000 for d in DAYS}, settle={"2024-10-25": None})
    frame = oi_map(oi_inputs({}, {"2024-10-24": 600000}, oct_leg=held_missing))
    assert frame.loc["2024-10-25", "execution_status"] == "pending:held_settlement_missing"
    assert frame.loc["2024-10-28", "roll"]
    delisted = replace(
        NOV_LEG, oi={d: 1000 for d in DAYS} | {"2024-10-24": 600000}, listed_until="2024-10-24"
    )
    gone = oi_map(oi_inputs({}, {}, nov=delisted))
    assert gone.loc["2024-10-25", "execution_status"] == "pending:target_not_listed"


def test_a_roll_still_pending_at_expiry_fails_and_the_next_session_restarts():
    nov = replace(NOV_LEG, settle={"2024-10-31": None})
    frame = by_day(build_roll_map(oi_inputs({}, {}, nov=nov)))
    expiry = frame.loc["2024-10-31"]
    assert expiry.execution_status == "failed:target_settlement_missing" and not expiry.roll
    assert pd.isna(expiry.held_after_contract_id)
    restart = frame.loc["2024-11-01"]
    assert (restart.break_reason, restart.execution_status) == ("roll_failed", "entered")
    assert restart.held_after_contract_id == cid(NOV)


# ----- Links, breaks and recovery -----

BN_OLD = "NSE:FO:IDX:BANKNIFTY:FUT:2024-03-28"
BN_NEW = "NSE:FO:IDX:BANKNIFTY:FUT:2024-03-27"
BN_DAYS = session_days(
    "2024-01-15",
    "2024-04-05",
    ["2024-01-22", "2024-01-26", "2024-03-08", "2024-03-25", "2024-03-29"],
)


def banknifty(*amendments, **options):
    legs = [
        Leg("2024-02-28", symbol="BANKNIFTY", lot=15, base=46000),
        Leg("2024-03-28", symbol="BANKNIFTY", lot=15, base=46100, listed_until="2024-02-29"),
        Leg("2024-03-27", symbol="BANKNIFTY", lot=15, base=46100, listed_from="2024-03-01"),
        Leg("2024-04-24", symbol="BANKNIFTY", lot=15, base=46200),
    ]
    closed = ["2024-01-22", "2024-01-26", "2024-03-08", "2024-03-25", "2024-03-29"]
    inputs = make_inputs(
        BN_DAYS, legs, start="2024-02-26", amendments=amendments,
        calendar=roll_calendar(BN_DAYS[0], "2024-06-30", closed),
    )  # fmt: skip
    return by_day(build_continuous_futures(inputs, units=15, **options))


def test_a_reviewed_exact_redating_continues_the_position():
    frame = banknifty(redating(BN_OLD, BN_NEW, "2024-03-01"))
    linked = frame.loc["2024-03-01"]
    assert linked.held_contract_id == contract_id(BN_NEW) and pd.isna(linked.break_reason)
    assert (linked.link, linked.link_status, linked.link_evidence) == (
        "expiry_revised",
        "reviewed",
        "NSE/FAOP/60011",
    )
    assert linked.linked_from_contract_id == contract_id(BN_OLD)
    assert linked.held_expiry_date == pd.Timestamp("2024-03-27")
    # PnL runs from the old contract's last settlement into the re-dated one.
    assert linked.reference_price == frame.loc["2024-02-29", "settlement_price"]
    assert linked.pnl_status == "ok" and linked.pnl_points == pytest.approx(
        linked.settlement_price - linked.reference_price
    )
    assert roll_days(frame) == ["2024-02-28", "2024-03-27"]


@pytest.mark.parametrize(
    "amendment",
    [
        {"status": "unexplained"},
        {"status": "matches_deferred_circular_only"},
        {"status": "contradicts_reviewed_circular"},
        {"boundary": "bracketed"},
    ],
)
def test_an_unaccepted_redating_breaks_and_restarts_in_the_canonical_pick(amendment):
    frame = banknifty(redating(BN_OLD, BN_NEW, "2024-03-01", **amendment))
    restart = frame.loc["2024-03-01"]
    assert restart.break_reason == "held_contract_absent"
    assert restart.held_contract_id == contract_id(BN_OLD)
    assert pd.isna(restart.settlement_price) and pd.isna(restart.pnl_points)
    assert restart.pnl_status == "break" and restart.stretch_start
    # The re-dated contract isn't in S's file, so the nearest S lists and D prices is April.
    assert restart.held_after_contract_id == contract_id("NSE:FO:IDX:BANKNIFTY:FUT:2024-04-24")
    assert restart.execution_status == "entered"


def test_a_legacy_redating_without_tokens_breaks():
    frame = banknifty()  # no amendment rows at all, as for legacy files
    assert frame.loc["2024-03-01", "break_reason"] == "held_contract_absent"


def test_a_latched_target_follows_a_reviewed_redating():
    # An OI crossover on 28-Feb latches the April future (25-Apr). It can't trade on 29-Feb
    # (no settlement); April is re-dated to 24-Apr from 1-Mar, and the latch moves with it.
    apr_old = "NSE:FO:IDX:BANKNIFTY:FUT:2024-04-25"
    apr_new = "NSE:FO:IDX:BANKNIFTY:FUT:2024-04-24"
    oi_held = {d: 500000 for d in BN_DAYS}
    oi_target = {d: 1000 for d in BN_DAYS} | {"2024-02-28": 600000}
    legs = [
        Leg("2024-02-14", symbol="BANKNIFTY", base=45900),
        Leg("2024-03-14", symbol="BANKNIFTY", base=46000, oi=oi_held),
        Leg(
            "2024-04-25", symbol="BANKNIFTY", base=46200, listed_until="2024-02-29",
            oi=oi_target, settle={"2024-02-29": None},
        ),
        Leg("2024-04-24", symbol="BANKNIFTY", base=46200, listed_from="2024-03-01", oi=oi_target),
    ]  # fmt: skip
    closed = ["2024-01-22", "2024-01-26", "2024-03-08", "2024-03-25", "2024-03-29"]
    inputs = make_inputs(
        BN_DAYS, legs, start="2024-02-20", amendments=[redating(apr_old, apr_new, "2024-03-01")],
        calendar=roll_calendar(BN_DAYS[0], "2024-06-30", closed),
    )  # fmt: skip
    frame = by_day(build_roll_map(inputs, rule="open_interest"))
    pending = frame.loc["2024-02-29"]
    assert pending.execution_status == "pending:target_settlement_missing"
    assert pending.target_contract_id == contract_id(apr_old)
    moved = frame.loc["2024-03-01"]
    assert (moved.decision_status, moved.roll) == ("latched", True)
    assert moved.target_contract_id == contract_id(apr_new)
    assert moved.held_after_contract_id == contract_id(apr_new)


def test_an_index_lot_revision_is_a_link_that_keeps_exposure():
    lots = {d: 25 for d in DAYS if d >= "2024-10-21"}
    legs = [
        SEP_LEG,
        replace(OCT_LEG, lot=50, lots=lots),
        replace(NOV_LEG, lot=50, lots=lots),
        DEC_LEG,
    ]
    unexplained = by_day(
        build_continuous_futures(make_inputs(legs=legs, start="2024-10-14"), units=50)
    )
    row = unexplained.loc["2024-10-21"]
    assert (row.link, row.link_status) == ("lot_revision", "unexplained") and pd.isna(
        row.break_reason
    )
    assert unexplained.loc["2024-10-18", "contracts_held"] == 1.0 and row.contracts_held == 2.0
    assert row.pnl_inr == exact_inr(row, 50)  # exposure in units unchanged
    change = {
        "relation": "same_contract",
        "field": "units_per_contract",
        "from_contract_id": cid(OCT),
        "to_contract_id": cid(OCT),
        "first_session_after": pd.Timestamp("2024-10-21"),
        "status": "reviewed",
        "evidence": "NSE/FAOP/61415",
        "boundary": "exact",
    }
    reviewed = by_day(
        build_roll_map(make_inputs(legs=legs, start="2024-10-14", amendments=[change]))
    )
    row = reviewed.loc["2024-10-21"]
    assert (row.link, row.link_status, row.link_evidence) == (
        "lot_revision",
        "reviewed",
        "NSE/FAOP/61415",
    )


def test_a_held_contract_expiring_on_a_day_without_a_session_row_breaks():
    days = [d for d in DAYS if d != OCT]
    frame = by_day(build_roll_map(make_inputs(days)))
    restart = frame.loc["2024-11-01"]
    assert restart.break_reason == "held_expired_unobserved" and restart.held_contract_id == cid(
        OCT
    )
    assert restart.held_after_contract_id == cid(NOV) and restart.execution_status == "entered"


def test_nothing_to_enter_retries_with_the_same_reason():
    days = [d for d in DAYS if d != OCT]
    nov = replace(NOV_LEG, settle={"2024-11-01": None})
    dec = replace(DEC_LEG, settle={"2024-11-01": None})
    frame = by_day(build_roll_map(make_inputs(days, [SEP_LEG, OCT_LEG, nov, dec])))
    first = frame.loc["2024-11-01"]
    assert (first.break_reason, first.execution_status) == (
        "held_expired_unobserved",
        "not_entered:no_candidate",
    )
    retry = frame.loc["2024-11-04"]
    assert (retry.break_reason, retry.execution_status) == ("held_expired_unobserved", "entered")
    assert pd.isna(retry.held_contract_id)


def test_the_series_ends_when_the_underlying_stops_listing_futures():
    days = [d for d in DAYS if d <= "2024-11-08"]
    legs = [
        SEP_LEG,
        OCT_LEG,
        replace(NOV_LEG, listed_until="2024-11-05"),
        replace(DEC_LEG, listed_until="2024-11-05"),
    ]
    frame = build_roll_map(make_inputs(days, legs))
    assert frame["session_date"].max() == pd.Timestamp("2024-11-05")


# ----- Continuous series and PnL -----


def continuous(inputs=None, *, units=75, **options):
    return by_day(build_continuous_futures(inputs or make_inputs(), units=units, **options))


def legs_with_basis():
    """October settles at 100 on its expiry, November at 110 the same session."""
    october = replace(OCT_LEG, settle={"2024-10-30": 99.0, "2024-10-31": 100.0})
    november = replace(
        NOV_LEG, settle={"2024-10-30": 109.0, "2024-10-31": 110.0, "2024-11-01": 111.0}
    )
    return [SEP_LEG, october, november, DEC_LEG]


def test_the_roll_basis_never_appears_in_pnl():
    frame = continuous(make_inputs(legs=legs_with_basis()), adjustment="difference")
    roll = frame.loc["2024-10-31"]
    assert roll.roll and roll.pnl_points == 1.0  # October's own move, 99 -> 100
    assert roll.roll_basis_points == 10.0 and roll.target_settlement_price == 110.0
    after = frame.loc["2024-11-01"]
    assert (after.reference_price, after.pnl_points) == (110.0, 1.0)  # November 110 -> 111
    assert frame.loc["2024-10-31", "pnl_inr"] + after.pnl_inr == 2 * 75.0
    assert after.continuous_price - roll.continuous_price == 1.0  # not 11


def exact_inr(row, units) -> Decimal:
    move = Decimal(repr(float(row.settlement_price))) - Decimal(repr(float(row.reference_price)))
    return (move * units).quantize(Decimal("0.01"))


def specs_row(bars, key, day) -> pd.Series:
    rows = bars[(bars["contract_key"] == key) & (bars["session_date"] == pd.Timestamp(day))]
    return rows.iloc[0]


def leg_reconciles(frame, bars, key, entry_day, exit_day, units):
    entry = specs_row(bars, key, entry_day)
    exit_ = specs_row(bars, key, exit_day)
    c_in, c_out = units // int(entry.units_per_contract), units // int(exit_.units_per_contract)
    held = frame[(frame.index > entry_day) & (frame.index <= exit_day)]
    total = Decimal(str(round(held["pnl_inr"].sum(), 2)))
    expected = fo_notional(exit_, exit_.settlement_price, c_out) - fo_notional(
        entry, entry.settlement_price, c_in
    )
    assert total == expected.quantize(Decimal("0.01"))


def test_pnl_per_leg_reconciles_with_fo_notional():
    inputs = make_inputs(start="2024-09-27")
    frame = continuous(inputs, units=75)
    assert frame.loc["2024-10-31", "contracts_held"] == 3.0
    leg_reconciles(frame, inputs.bars, OCT_LEG.contract_key, "2024-09-26", "2024-10-31", 75)
    leg_reconciles(frame, inputs.bars, NOV_LEG.contract_key, "2024-10-31", "2024-11-28", 75)


def test_an_nse_lot_conversion_mid_leg_keeps_exposure_and_reconciles():
    # NIFTY 26-Apr-2024: existing contracts went from 50 to 25; 50 units = 1 then 2 contracts.
    days = session_days(
        "2024-03-11",
        "2024-05-31",
        ["2024-03-25", "2024-03-29", "2024-04-11", "2024-04-17", "2024-05-01", "2024-05-20"],
    )
    lots = {d: 25 for d in days if d >= "2024-04-26"}
    legs = [
        Leg("2024-03-28", lot=50, base=22000),
        Leg("2024-04-25", lot=50, base=22100),
        Leg("2024-05-30", lot=50, lots=lots, base=22200),
        Leg("2024-06-27", lot=50, lots=lots, base=22300),
    ]
    inputs = make_inputs(
        days,
        legs,
        start="2024-04-26",
        calendar=roll_calendar(
            days[0],
            "2024-08-31",
            ["2024-03-25", "2024-03-29", "2024-04-11", "2024-04-17", "2024-05-01", "2024-05-20"],
        ),
    )
    frame = continuous(inputs, units=50)
    assert (
        frame.loc["2024-04-26", "contracts_held"] == 2.0 and not frame["contracts_not_whole"].any()
    )
    leg_reconciles(
        frame, inputs.bars, "NSE:FO:IDX:NIFTY:FUT:2024-05-30", "2024-04-25", "2024-05-30", 50
    )


def jan_2025(units):
    days = session_days("2024-12-02", "2025-02-28", ["2024-12-25", "2025-02-26"])
    legs = [
        Leg("2024-12-26", base=23700),
        Leg("2025-01-30", base=23800),
        Leg("2025-02-27", lot=75, base=23900, listed_from="2024-12-27"),
        Leg("2025-03-27", lot=75, base=24000, listed_from="2025-01-31"),
    ]
    inputs = make_inputs(
        days,
        legs,
        start="2025-01-20",
        today="2025-03-10",
        calendar=roll_calendar(days[0], "2025-04-30", ["2024-12-25", "2025-02-26"]),
    )
    return inputs, continuous(inputs, units=units)


def test_25_lot_into_75_lot_with_75_units_is_3_then_1_contract():
    inputs, frame = jan_2025(75)
    assert frame.loc["2025-01-30", "contracts_held"] == 3.0
    assert frame.loc["2025-01-31", "contracts_held"] == 1.0
    assert not frame["contracts_not_whole"].any()
    leg_reconciles(
        frame, inputs.bars, "NSE:FO:IDX:NIFTY:FUT:2025-02-27", "2025-01-30", "2025-02-27", 75
    )


def test_25_lot_into_75_lot_with_25_units_is_flagged_as_a_fractional_contract():
    _, frame = jan_2025(25)
    assert frame.loc["2025-01-30", ["contracts_held", "contracts_not_whole"]].tolist() == [
        1.0,
        False,
    ]
    feb = frame.loc["2025-01-31"]
    assert feb.contracts_held == pytest.approx(1 / 3) and feb.contracts_not_whole
    assert feb.pnl_inr == exact_inr(feb, 25)  # exposure, not a rounded contract


@pytest.mark.parametrize("adjustment", ["difference", "ratio"])
def test_offsets_and_factors_back_adjust_to_any_session(adjustment):
    frame = continuous(make_inputs(legs=legs_with_basis()), adjustment=adjustment)
    for anchor in ["2024-10-31", "2024-11-12", "2024-11-29"]:
        x = frame.loc[anchor]
        held_after_price = x.target_settlement_price if x.roll else x.settlement_price
        if adjustment == "difference":
            moved = frame["continuous_price"] - x.adjustment_offset
        else:
            moved = frame["continuous_price"] / x.adjustment_factor
        assert moved.loc[anchor] == pytest.approx(held_after_price)
    offsets = frame["adjustment_offset" if adjustment == "difference" else "adjustment_factor"]
    changes = frame.index[offsets.round(9).diff().fillna(0) != 0].tolist()
    assert changes == ["2024-10-31", "2024-11-28"]  # only on roll rows


def test_the_continuous_equations():
    diff = continuous(make_inputs(legs=legs_with_basis()), adjustment="difference")
    ratio = continuous(make_inputs(legs=legs_with_basis()), adjustment="ratio")
    none = continuous(make_inputs(legs=legs_with_basis()), adjustment="none")
    first = diff.index[0]
    assert diff.loc[first, "continuous_price"] == diff.loc[first, "settlement_price"]
    assert diff.loc[first, "stretch_start"] and not diff.iloc[1:]["stretch_start"].any()
    steps = diff["continuous_price"].diff().iloc[1:]
    assert (steps.round(9) == diff["pnl_points"].iloc[1:].round(9)).all()
    returns = ratio["continuous_price"].pct_change().iloc[1:]
    expected = (ratio["settlement_price"] / ratio["reference_price"] - 1).iloc[1:]
    assert (returns.round(12) == expected.round(12)).all()
    assert (none["continuous_price"] == none["settlement_price"]).all()
    assert none["adjustment_offset"].isna().all() and none["adjustment_factor"].isna().all()


def test_a_missing_price_stays_null_and_the_next_session_spans_it():
    october = replace(OCT_LEG, settle={"2024-10-22": None})
    full = continuous(make_inputs(), adjustment="difference")
    gap = continuous(
        make_inputs(legs=[SEP_LEG, october, NOV_LEG, DEC_LEG]), adjustment="difference"
    )
    missing = gap.loc["2024-10-22"]
    assert missing.pnl_status == "price_missing" and pd.isna(missing.continuous_price)
    assert pd.isna(missing.pnl_points) and pd.isna(missing.adjustment_offset)
    spanned = gap.loc["2024-10-23"]
    assert spanned.pnl_status == "spans_sessions"
    assert spanned.pnl_from_session == pd.Timestamp("2024-10-21")
    assert gap["pnl_inr"].sum() == full["pnl_inr"].sum()  # exact Decimals
    assert spanned.continuous_price == full.loc["2024-10-23", "continuous_price"]


def test_a_restart_anchors_a_new_stretch_at_its_entry_price():
    days = [d for d in DAYS if d != OCT]
    frame = continuous(make_inputs(days), adjustment="difference")
    restart = frame.loc["2024-11-01"]
    assert restart.stretch_start and restart.pnl_status == "break"
    entry = specs_row(make_inputs(days).bars, NOV_LEG.contract_key, "2024-11-01").settlement_price
    assert restart.continuous_price == entry and restart.adjustment_offset == 0.0
    assert frame.loc["2024-11-04", "reference_price"] == entry


def test_a_short_position_flips_the_sign():
    long = continuous(make_inputs(), units=75)
    short = continuous(make_inputs(), units=-75)
    assert (short["pnl_inr"].dropna() == -long["pnl_inr"].dropna()).all()
    assert (short["contracts_held"] == -long["contracts_held"]).all()


def test_inr_needs_reviewed_terms_and_is_rounded_to_paise():
    legs = [
        Leg("2019-02-28", base=10900.333),
        Leg("2019-03-28", base=11000.333),
        Leg("2019-04-25", base=11100.1),
    ]
    days = session_days("2019-01-21", "2019-04-05")
    old = continuous(
        make_inputs(days, legs, start="2019-03-01", calendar=roll_calendar(days[0], "2019-06-30"))
    )
    row = old.iloc[1]
    assert (
        pd.isna(row.pnl_inr)
        and row.pnl_inr_status == "terms_unresolved:value_per_price_unit:outside_reviewed_window"
    )
    assert row.pnl_points == pytest.approx(3.0)  # Friday 1-Mar to Monday 4-Mar
    frame = continuous(
        make_inputs(
            legs=[
                replace(OCT_LEG, settle={"2024-10-22": 24000.333, "2024-10-23": 24001.111}),
                *LEGS[2:],
            ]
            + [SEP_LEG]
        ),
        units=3,
    )
    assert frame.loc["2024-10-23", "pnl_inr"] == Decimal("2.33")  # 0.778 x 3, to the paisa


def test_continuous_frame_has_the_exact_schema_and_attrs():
    frame = build_continuous_futures(make_inputs(), units=75, adjustment="ratio")
    assert list(frame.columns) == CONTINUOUS_COLUMNS
    pa.Table.from_pandas(frame, schema=CONTINUOUS_SCHEMA, preserve_index=False, safe=True)
    assert frame.attrs["dsc_frame"] == "nse_continuous_futures"
    assert frame.attrs["adjustment"] == "ratio" and frame.attrs["executable"] is False
    assert frame.attrs["units"]["pnl_inr"].startswith("INR") and (frame["units"] == 75).all()
    assert all(isinstance(v, Decimal) for v in frame["pnl_inr"].dropna())


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"units": 0}, "units"),
        ({"units": True}, "units"),
        ({"units": 7.5}, "units"),
        ({"units": 25, "adjustment": "panama"}, "adjustment"),
    ],
)
def test_bad_continuous_options_raise(options, message):
    with pytest.raises(ValueError, match=message):
        build_continuous_futures(make_inputs(), **options)


# ----- Lake calls on synthetic NSE files -----

NIFTY_EXPIRIES = [
    "2024-08-29",
    "2024-09-26",
    "2024-10-31",
    "2024-11-28",
    "2024-12-26",
    "2025-01-30",
]


@pytest.fixture
def http():
    return FakeHttp()


@pytest.fixture
def lake(make_lake, clock, http):
    return build_fo_lake(make_lake, clock, http)


def session_calls(http) -> list[str]:
    return [u for u in http.calls if "BhavCopy_NSE_FO_" in u or "/DERIVATIVES/" in u]


def master_calls(http) -> list[str]:
    return [u for u in http.calls if "NSE_FO_contract_" in u]


def nifty_market(day: str, symbol="NIFTY", expiries=NIFTY_EXPIRIES, lot=25, **changes):
    """Three serial futures listed on `day`; settlements rise a point a day; next month's
    contract count overtakes the near month three sessions before expiry."""
    ordinal = (date.fromisoformat(day) - date(2024, 1, 1)).days
    live = [e for e in expiries if e >= day][:3]
    contracts = []
    for rank, expiry in enumerate(live):
        near_days = (date.fromisoformat(live[0]) - date.fromisoformat(day)).days
        if rank == 0:
            count = 400000 if near_days > 4 else 100000
        elif rank == 1:
            count = 50000 if near_days > 4 else 300000
        else:
            count = 1000
        contracts.append(
            future(
                symbol,
                expiry,
                token=30000 + NIFTY_EXPIRIES.index(expiry) if expiry in NIFTY_EXPIRIES else 39999,
                lot=lot,
                start="2024-01-01",
                settle_price=f"{24000 + 100 * rank + ordinal:.2f}",
                close=f"{24000 + 100 * rank + ordinal:.2f}",
                oi=str(count * lot),
                **changes,
            )
        )
    return contracts


def open_days(lake, first: str, last: str) -> list[str]:
    calendar = lake.get_exchange_calendar(first, last, segments="FO")
    opened = calendar[calendar["trading_status"] == "open"]["session_date"]
    return [d.strftime("%Y-%m-%d") for d in opened]


def serve_range(http, lake, first: str, last: str, market=nifty_market) -> list[str]:
    """Every open FO session in [first, last] with its prior master, like NSE's archive."""
    before = (date.fromisoformat(first) - pd.Timedelta(days=10)).strftime("%Y-%m-%d")
    days = open_days(lake, before, last)
    pairs = [(d, p) for p, d in zip(days, days[1:], strict=False) if d >= first]
    serve_days(http, pairs, market)
    return [d for d, _ in pairs]


class SharedLake:
    """One lake filled once for the read-only lake tests (serving ~65 sessions is slow)."""

    def __init__(self, root):
        from datetime import datetime

        from conftest import INDIA, FakeClock

        from dsc_datalake import DataLake

        self.http = FakeHttp()
        self.clock = FakeClock(datetime(2025, 1, 10, 20, 0, tzinfo=INDIA))
        self.lake = build_fo_lake(
            lambda: DataLake(root=root, clock=self.clock, add_built_in_datasets=False),
            self.clock,
            self.http,
        )
        serve_range(self.http, self.lake, "2024-09-05", "2024-11-29")
        self.prices = self.lake.get_fo_prices("NIFTY", "2024-09-05", "2024-11-29", with_specs=True)
        self._frames: dict = {}

    def frame(self, call: str, *args, **options) -> pd.DataFrame:
        """A live (not pinned) result, computed once per arguments; callers must not mutate it."""
        key = (call, args, tuple(sorted(options.items())))
        if key not in self._frames:
            self._frames[key] = getattr(self.lake, call)("NIFTY", *args, **options)
        return self._frames[key]


@pytest.fixture(scope="module")
def nifty(tmp_path_factory):
    return SharedLake(tmp_path_factory.mktemp("nifty") / "lake")


def test_lake_roll_map_reads_the_warm_up_once_and_shares_files_with_prices(nifty):
    sessions, masters = len(session_calls(nifty.http)), len(master_calls(nifty.http))
    assert sessions and masters
    frame = nifty.frame("get_fo_roll_map", "2024-10-21", "2024-11-08")
    assert (len(session_calls(nifty.http)), len(master_calls(nifty.http))) == (sessions, masters)
    assert frame["session_date"].min() == pd.Timestamp("2024-10-21")
    assert (frame["state_basis"] == "canonical").all()
    assert roll_days(frame) == ["2024-10-31"]
    assert frame.attrs["evidence_version"] and frame["master_sha256"].notna().all()


def test_lake_rows_do_not_depend_on_start_or_end(nifty):
    options = dict(units=75, rule="open_interest", adjustment="difference")
    wide = nifty.frame("get_continuous_futures", "2024-10-21", "2024-11-29", **options)
    narrow = nifty.frame("get_continuous_futures", "2024-11-04", "2024-11-20", **options)
    window = (wide["session_date"] >= pd.Timestamp("2024-11-04")) & (
        wide["session_date"] <= pd.Timestamp("2024-11-20")
    )
    relative = ["continuous_price", "adjustment_offset", "adjustment_factor", "stretch_start"]
    pd.testing.assert_frame_equal(
        narrow.drop(columns=relative).reset_index(drop=True),
        wide[window].drop(columns=relative).reset_index(drop=True),
    )
    # The contract count overtakes three sessions before October's expiry: rolled from S.
    row = by_day(wide).loc[roll_days(wide)[0]]
    assert row.trigger == "oi_crossover" and row.roll
    assert row.target_oi_contracts > row.held_oi_contracts


def test_lake_pnl_reconciles_per_leg_with_terms_from_the_masters(nifty):
    frame = by_day(nifty.frame("get_continuous_futures", "2024-10-21", "2024-11-29", units=75))
    assert (frame["value_per_price_unit"].dropna() == 1.0).all()
    assert frame.loc["2024-10-31", "roll_basis_points"] == 100.0  # Nov settles 100 above Oct
    nov = "NSE:FO:IDX:NIFTY:FUT:2024-11-28"
    leg_reconciles(frame, nifty.prices, nov, "2024-10-31", "2024-11-28", 75)
    assert (frame["pnl_inr_status"] == "ok").all()


def test_lake_unknown_underlying_raises_after_a_valid_file(nifty):
    with pytest.raises(UnknownIdentityError, match="NIFTTY"):
        nifty.lake.get_fo_roll_map("NIFTTY", "2024-10-21", "2024-10-25")


def test_an_underlying_gone_from_start_on_is_known_from_the_warm_up(lake, http):
    # NIFTY futures are listed until 18-Oct; from 21-Oct the files list only BANKNIFTY.
    def market(day):
        if day < "2024-10-21":
            return nifty_market(day)
        return nifty_market(day, symbol="BANKNIFTY", underlying_token=26009, lot=15)

    serve_range(http, lake, "2024-09-01", "2024-10-25", market)
    gone = pd.Timestamp("2024-10-21")
    calls = {
        "get_fo_roll_map": {},
        "get_continuous_futures": dict(units=75, adjustment="difference"),
    }
    for call, options in calls.items():
        wide = getattr(lake, call)("NIFTY", "2024-10-18", "2024-10-25", **options)
        narrow = getattr(lake, call)("NIFTY", "2024-10-21", "2024-10-25", **options)
        wide = wide[wide["session_date"] >= gone].reset_index(drop=True)
        assert len(narrow) == 5 and (narrow["break_reason"] == "underlying_not_listed").all()
        assert (narrow["state_basis"] == "canonical").all()
        held = narrow["held_contract_key"]
        assert held.iloc[0] == "NSE:FO:IDX:NIFTY:FUT:2024-10-31" and held.iloc[1:].isna().all()
        pd.testing.assert_frame_equal(narrow, wide)
    with pytest.raises(UnknownIdentityError, match="NIFTTY"):
        lake.get_fo_roll_map("NIFTTY", "2024-10-21", "2024-10-25")


def test_lake_errors(lake, http):
    for bad in (None, ["NIFTY"], ""):
        with pytest.raises(ValueError, match="underlying"):
            lake.get_fo_roll_map(bad, "2024-10-21", "2024-10-25")
    with pytest.raises(ValueError, match="2015"):
        lake.get_fo_roll_map("NIFTY", "2014-12-31", "2015-01-05")
    with pytest.raises(ValueError, match="rule"):
        lake.get_fo_roll_map("NIFTY", "2024-10-21", "2024-10-25", rule="calendar")
    with pytest.raises(ValueError, match="units"):
        lake.get_continuous_futures("NIFTY", "2024-10-21", "2024-10-25", units=0)
    with pytest.raises(ValueError, match="start must not be after end"):
        lake.get_fo_roll_map("NIFTY", "2024-10-25", "2024-10-21")
    assert http.calls == []  # all refused before any download
    weekend = lake.get_continuous_futures("NIFTY", "2024-10-26", "2024-10-27", units=25)
    assert weekend.empty and list(weekend.columns) == CONTINUOUS_COLUMNS


def test_lake_failed_expiry_session_file_raises(lake, http):
    serve_range(http, lake, "2024-09-05", "2024-10-31")
    url = next(u for u in list(http.payloads) if "20241031" in u and "BhavCopy" in u)
    del http.payloads[url]
    with pytest.raises(FetchFailedError, match="2024-10-31"):
        lake.get_fo_roll_map("NIFTY", "2024-10-21", "2024-10-31")


def stock_market(day):
    return nifty_market(day, symbol="RELIANCE", lot=250, stock=True, settle="P")


def test_lake_stock_futures_get_roll_maps_but_no_continuous_series(lake, http):
    serve_range(http, lake, "2024-09-05", "2024-11-01", stock_market)
    frame = lake.get_fo_roll_map("RELIANCE", "2024-10-21", "2024-11-01")
    assert set(frame["instrument"]) == {"FUTSTK"} and roll_days(frame) == ["2024-10-31"]
    with pytest.raises(ValueError, match="DSC-43"):
        lake.get_continuous_futures("RELIANCE", "2024-10-21", "2024-11-01", units=250)


def test_lake_reviewed_redating_links_through_the_coverage_amendments(make_lake, clock, http):
    lake = build_fo_lake(make_lake, clock, http, calendar_with_2023())
    bank = dict(underlying_token=26009, lot=15, start="2024-01-01")
    expiries_before = ["2024-01-25", "2024-02-29", "2024-03-28", "2024-04-25"]
    expiries_after = ["2024-03-27", "2024-04-24", "2024-05-29"]
    tokens = {
        "2024-01-25": 71000,
        "2024-02-29": 71440,
        "2024-03-28": 36611,
        "2024-03-27": 36611,
        "2024-04-25": 52220,
        "2024-04-24": 52220,
        "2024-05-29": 46923,
    }

    def market(day):
        expiries = expiries_before if day <= "2024-02-29" else expiries_after
        live = [e for e in expiries if e >= day][:3]
        ordinal = (date.fromisoformat(day) - date(2024, 1, 1)).days
        return [
            future(
                "BANKNIFTY",
                e,
                token=tokens[e],
                settle_price=f"{46000 + 100 * i + ordinal:.2f}",
                oi=str(15 * (1000 - i)),
                **bank,
            )
            for i, e in enumerate(live)
        ]

    serve_range(http, lake, "2024-01-01", "2024-03-08", market)
    frame = by_day(lake.get_continuous_futures("BANKNIFTY", "2024-02-26", "2024-03-08", units=15))
    linked = frame.loc["2024-03-01"]
    assert (linked.link, linked.link_status, linked.link_evidence) == (
        "expiry_revised", "reviewed", "NSE/FAOP/60011",
    )  # fmt: skip
    assert linked.held_contract_key == "NSE:FO:IDX:BANKNIFTY:FUT:2024-03-27"
    assert pd.isna(linked.break_reason) and linked.pnl_status == "ok"


# ----- Pins, versions, offline and as_of -----


def test_a_pin_covering_the_warm_up_reproduces_both_frames(nifty):
    live_map = nifty.frame("get_fo_roll_map", "2024-10-21", "2024-11-08")
    live = nifty.frame("get_continuous_futures", "2024-10-21", "2024-11-29", units=75)
    pin = nifty.lake.snapshot_fo_contracts("2024-09-06", "2024-11-29")
    assert nifty.lake.snapshot_info(pin)["roll_version"] == ROLL_VERSION
    calls = len(nifty.http.calls)
    pinned_map = nifty.lake.get_fo_roll_map("NIFTY", "2024-10-21", "2024-11-08", snapshot_id=pin)
    pinned = nifty.lake.get_continuous_futures(
        "NIFTY", "2024-10-21", "2024-11-29", units=75, snapshot_id=pin
    )
    pd.testing.assert_frame_equal(pinned_map, live_map)
    pd.testing.assert_frame_equal(pinned, live)
    assert len(nifty.http.calls) == calls


def test_a_pin_must_cover_the_warm_up(nifty):
    pin = nifty.lake.snapshot_fo_contracts("2024-10-21", "2024-11-08")
    with pytest.raises(ValueError, match="Pin from 2024-09-06"):
        nifty.lake.get_fo_roll_map("NIFTY", "2024-10-21", "2024-11-08", snapshot_id=pin)


def test_pins_refuse_another_roll_or_evidence_version(nifty, monkeypatch):
    pin = nifty.lake.snapshot_fo_contracts("2024-09-06", "2024-11-08")
    monkeypatch.setattr("dsc_datalake.data_lake.ROLL_VERSION", "a-later-version")
    with pytest.raises(ValueError, match="roll version"):
        nifty.lake.get_fo_roll_map("NIFTY", "2024-10-21", "2024-11-08", snapshot_id=pin)
    monkeypatch.undo()
    monkeypatch.setattr("dsc_datalake.data_lake.FO_EVIDENCE_VERSION", "a-later-review")
    with pytest.raises(ValueError, match="evidence version"):
        nifty.lake.get_continuous_futures(
            "NIFTY", "2024-10-21", "2024-11-08", units=25, snapshot_id=pin
        )


def test_a_pin_from_before_rolls_is_refused_by_roll_calls_only(nifty):
    pin = nifty.lake.snapshot_fo_contracts("2024-09-06", "2024-11-08")
    path = f"_snapshots/{pin}.json"
    document = nifty.lake.storage.read_json(path)
    document.pop("roll_version")
    nifty.lake.storage.write_json(path, document)
    with pytest.raises(ValueError, match="roll version None"):
        nifty.lake.get_fo_roll_map("NIFTY", "2024-10-21", "2024-11-08", snapshot_id=pin)
    prices = nifty.lake.get_fo_prices("NIFTY", "2024-10-21", "2024-10-25", snapshot_id=pin)
    assert not prices.empty


def test_roll_calls_refuse_as_of_because_it_cant_reproduce_the_versions(nifty):
    moment = pd.Timestamp(nifty.clock()).tz_convert("UTC")
    calls = len(nifty.http.calls)
    for call in (
        lambda: nifty.lake.get_fo_roll_map("NIFTY", "2024-10-21", "2024-11-08", as_of=moment),
        lambda: nifty.lake.get_continuous_futures(
            "NIFTY", "2024-10-21", "2024-11-08", units=25, as_of=moment
        ),
    ):
        with pytest.raises(ValueError, match="snapshot_fo_contracts"):
            call()
    assert len(nifty.http.calls) == calls


def test_an_offline_restart_reproduces_the_roll_map(nifty):
    live = nifty.frame("get_fo_roll_map", "2024-10-21", "2024-11-08")
    from dsc_datalake import DataLake

    silent = FakeHttp()
    restarted = build_fo_lake(
        lambda: DataLake(
            root=nifty.lake.settings.root, clock=nifty.clock, add_built_in_datasets=False
        ),
        nifty.clock,
        silent,
    )
    offline = restarted.get_fo_roll_map("NIFTY", "2024-10-21", "2024-11-08", cache="offline")
    pd.testing.assert_frame_equal(offline, live)
    assert silent.calls == []


def test_fractional_contracts_are_flagged_and_warned_once(nifty, caplog):
    frame = nifty.lake.get_continuous_futures("NIFTY", "2024-11-04", "2024-11-08", units=10)
    assert frame["contracts_not_whole"].all() and (frame["contracts_held"] == 0.4).all()
    assert caplog.text.count("fo_fractional_contracts") == 1
    whole = nifty.frame("get_continuous_futures", "2024-10-21", "2024-11-29", units=75)
    assert not whole["contracts_not_whole"].any()


def test_windows_past_the_lakes_calendar_are_provisional_and_warned(nifty, caplog):
    saved = nifty.clock.now
    try:
        nifty.clock.set_india_time(2024, 11, 20, 21)
        frame = nifty.lake.get_fo_roll_map(
            "NIFTY", "2024-11-04", "2024-11-20", sessions_before=5, cache="offline"
        )
    finally:
        nifty.clock.now = saved
    # Every row holds November (expiry 28-Nov), whose window reaches past the moved "today".
    assert frame["provisional"].all() and caplog.text.count("fo_roll_provisional") == 1
    assert (frame["held_expiry_date"] == pd.Timestamp("2024-11-28")).all()


# ----- QA regressions -----


def test_a_session_that_doesnt_list_the_underlying_is_a_row_and_a_break():
    # 23-Oct's file is valid but lists no NIFTY future: it must not be skipped, which made
    # 24-Oct decide from 22-Oct and its PnL bridge 23-Oct silently.
    days = [d for d in DAYS]
    bars = roll_bars(days, LEGS)
    bars = bars[bars["session_date"] != pd.Timestamp("2024-10-23")].reset_index(drop=True)
    lineage = {
        date.fromisoformat(d): {
            "evidence_url": f"https://example.test/{d}.zip",
            "evidence_sha256": f"{int(d.replace('-', '')):064x}",
            "revision_id": f"rev-{d}",
            "available_at": pd.Timestamp(d, tz="UTC") + pd.Timedelta(hours=14),
            "availability_basis": "lake_commit",
        }
        for d in days
    }
    inputs = replace(make_inputs(bars=bars), sessions=lineage)
    frame = by_day(build_continuous_futures(inputs, units=25))
    gap = frame.loc["2024-10-23"]
    assert gap.break_reason == "underlying_not_listed" and gap.held_contract_id == cid(OCT)
    assert gap.pnl_status == "break" and pd.isna(gap.pnl_points)
    assert gap.session_evidence_url.endswith("2024-10-23.zip")
    after = frame.loc["2024-10-24"]
    assert after.decision_session == pd.Timestamp("2024-10-23")
    assert after.execution_status == "not_entered:no_candidate"  # 23-Oct lists nothing
    assert frame.loc["2024-10-25", "execution_status"] == "entered"
    assert frame.loc["2024-10-25", "break_reason"] == "underlying_not_listed"
    assert frame.loc["2024-10-28", "pnl_status"] == "ok"


def test_days_without_proof_of_closure_are_counted_and_name_the_pnl_gap():
    inputs = replace(make_inputs(), unresolved_days=frozenset({date(2024, 10, 26)}))
    frame = by_day(build_continuous_futures(inputs, units=25))
    monday = frame.loc["2024-10-28"]
    assert monday.unverified_days_before == 1 and monday.pnl_status == "spans_unverified_days"
    assert monday.pnl_points == pytest.approx(
        monday.settlement_price - frame.loc["2024-10-25", "settlement_price"]
    )
    assert frame.loc["2024-10-25", "unverified_days_before"] == 0


def test_the_oi_crossover_is_keyed_to_the_target_contract():
    # November stays below October, then stops being listed; December, already above
    # October, becomes the target. That is a lead, not a crossover of December.
    october = replace(OCT_LEG, oi={d: 500000 for d in DAYS})
    november = replace(NOV_LEG, oi={d: 1000 for d in DAYS}, listed_until="2024-10-22")
    december = replace(DEC_LEG, oi={d: 600000 for d in DAYS})
    september = replace(SEP_LEG, oi={d: 900000 for d in DAYS})
    frame = oi_map(make_inputs(legs=[september, october, november, december]))
    switched = frame.loc["2024-10-24"]  # S = 23-Oct: November gone, December the target
    assert switched.target_oi_contracts == 600000 and not switched.roll
    assert switched.decision_status == "no_crossover:lead_without_prior"
    assert roll_days(frame)[0] == "2024-10-31"
    assert frame.loc["2024-10-31", "trigger"] == "backstop"


def test_a_missing_successor_is_taken_once_s_lists_one():
    # N=2 triggers on 29-Oct with no successor listed; November appears in 30-Oct's file and
    # the roll trades on 31-Oct instead of failing at expiry.
    legs = [SEP_LEG, OCT_LEG, replace(NOV_LEG, listed_from="2024-10-30")]
    frame = by_day(build_roll_map(make_inputs(legs=legs), sessions_before=2))
    assert frame.loc["2024-10-29", "execution_status"] == "pending:no_successor"
    assert frame.loc["2024-10-30", "execution_status"] == "pending:no_successor"
    expiry = frame.loc["2024-10-31"]
    assert (expiry.roll, expiry.target_contract_id) == (True, cid(NOV))
    assert pd.isna(frame.loc["2024-11-01", "break_reason"])


def test_large_units_are_exact_to_the_paisa_or_refused():
    october = replace(OCT_LEG, settle={"2024-10-22": 24000.0, "2024-10-23": 24000.05})
    frame = by_day(
        build_continuous_futures(
            make_inputs(legs=[SEP_LEG, october, NOV_LEG, DEC_LEG]), units=10**8
        )
    )
    assert frame.loc["2024-10-23", "pnl_inr"] == 5_000_000.0
    for bad in (10**8 + 1, -(10**8) - 1, 2**70, np.int64(2**62)):
        with pytest.raises(ValueError, match="at most"):
            build_continuous_futures(make_inputs(), units=bad)


def test_calendar_evidence_is_in_the_lineage_and_availability():
    calendar = roll_calendar(DAYS[0], "2025-03-31", CLOSED_2024, fetched_at="2025-01-09")
    frame = by_day(build_roll_map(make_inputs(calendar=calendar), sessions_before=2))
    row = frame.loc["2024-10-25"]
    assert row.calendar_evidence == "test holiday list 2024"
    assert row.calendar_evidence_sha256 == f"{2024:064x}"
    assert row.available_at == pd.Timestamp("2025-01-09", tz="UTC")  # the calendar's receipt
    at_expiry = by_day(build_roll_map(make_inputs(calendar=calendar))).loc["2024-10-31"]
    # On its own expiry session the window is empty: no calendar day was consulted.
    assert at_expiry.held_contract_id == cid(OCT) and pd.isna(at_expiry.calendar_evidence)


def test_lake_rows_name_the_calendar_evidence(nifty):
    frame = nifty.frame("get_fo_roll_map", "2024-10-21", "2024-11-08")
    used = frame[frame["sessions_left_max"] > 0]
    assert used["calendar_evidence"].str.contains("2024").all()
    assert used["calendar_evidence_sha256"].notna().all()


def test_fo_run_keeps_only_the_asked_for_futures_in_memory(lake, http):
    from nse_fo_fixtures import option

    market = [
        future("NIFTY", "2024-10-31", token=1, lot=25),
        option("NIFTY", "2024-10-31", "24500", "CE", token=2, lot=25),
        future("RELIANCE", "2024-10-31", token=3, lot=250, stock=True),
    ]
    serve_day(http, "2024-10-25", "2024-10-24", market)
    run = lake._fo_run(
        {"NIFTY"}, date(2024, 10, 25), date(2024, 10, 25), cache="normal", snapshot_id=None,
        as_of=None, instruments=("FUTIDX", "FUTSTK"),
    )  # fmt: skip
    session, _, master, _ = run["parts"][date(2024, 10, 25)]
    assert set(session["instrument"]) == {"FUTIDX"} and set(session["underlying_symbol"]) == {
        "NIFTY"
    }
    assert set(master["instrument"]) == {"FUTIDX"}
    assert run["sessions"]["session_rows_in_file"].iloc[0] == 3  # the file itself was whole


# ----- QA regressions, second round -----


@pytest.mark.parametrize("old_version", ["1", "2"])
def test_the_roll_version_moved_with_the_qa_rule_changes_and_old_pins_refuse(nifty, old_version):
    assert ROLL_VERSION == "3"
    pin = nifty.lake.snapshot_fo_contracts("2024-09-06", "2024-11-08")
    path = f"_snapshots/{pin}.json"
    document = nifty.lake.storage.read_json(path)
    document["roll_version"] = old_version
    nifty.lake.storage.write_json(path, document)
    with pytest.raises(ValueError, match=f"roll version {old_version}"):
        nifty.lake.get_fo_roll_map("NIFTY", "2024-10-21", "2024-11-08", snapshot_id=pin)


def oi_gap(change):
    """October 500k contracts against November 1k, until `change` edits the bars."""
    legs = [
        replace(SEP_LEG, oi={d: 900000 for d in DAYS}),
        replace(OCT_LEG, oi={d: 500000 for d in DAYS}),
        replace(
            NOV_LEG, oi={d: 1000 for d in DAYS} | {d: 600000 for d in DAYS if d >= "2024-10-23"}
        ),
        replace(DEC_LEG, oi={d: 10 for d in DAYS}),
    ]
    bars = change(roll_bars(DAYS, legs))
    return by_day(build_roll_map(make_inputs(bars=bars), rule="open_interest"))


def test_a_target_that_vanishes_and_returns_above_the_held_contract_is_not_a_crossover():
    nov = contract_id(NOV_LEG.contract_key)
    gone = oi_gap(
        lambda b: b[
            ~((b["contract_id"] == nov) & (b["session_date"] == pd.Timestamp("2024-10-22")))
        ]
    )
    # S = 22-Oct lacks November, so December (below October) is the target that session.
    gap = gone.loc["2024-10-23"]
    assert (gap.target_oi_contracts, gap.decision_status) == (10, "hold")
    back = gone.loc["2024-10-24"]  # S = 23-Oct: November back, already above October
    assert back.decision_status == "no_crossover:lead_without_prior" and not back.roll
    assert roll_days(gone)[0] == "2024-10-31"
    # Control: with November listed throughout, the same counts are a real crossover.
    plain = oi_gap(lambda b: b)
    assert (plain.loc["2024-10-24", "trigger"], plain.loc["2024-10-24", "roll"]) == (
        "oi_crossover",
        True,
    )


def test_an_ambiguous_target_resets_the_crossover_memory():
    def twin(bars):
        extra = bars[
            (bars["contract_key"] == NOV_LEG.contract_key)
            & (bars["session_date"] == pd.Timestamp("2024-10-22"))
        ].copy()
        extra["contract_key"] = NOV_LEG.contract_key + "X"
        extra["contract_id"] = contract_id(NOV_LEG.contract_key + "X")
        return pd.concat([bars, extra], ignore_index=True)

    frame = oi_gap(twin)
    assert frame.loc["2024-10-23", "decision_status"].startswith("unresolved:")
    assert frame.loc["2024-10-24", "decision_status"] == "no_crossover:lead_without_prior"
    assert roll_days(frame)[0] == "2024-10-31"


def test_a_missing_count_resets_the_crossover_memory():
    nov = contract_id(NOV_LEG.contract_key)

    def blank(bars):
        bars = bars.copy()
        hit = (bars["contract_id"] == nov) & (bars["session_date"] == pd.Timestamp("2024-10-22"))
        bars.loc[hit, "open_interest_contracts"] = pd.NA
        return bars

    frame = oi_gap(blank)
    assert frame.loc["2024-10-23", "decision_status"].startswith("unresolved:oi_missing:target")
    assert frame.loc["2024-10-24", "decision_status"] == "no_crossover:lead_without_prior"


def test_open_interest_beyond_2_53_stays_exact_up_to_int64():
    big = 2**63 - 1
    legs = [
        SEP_LEG,
        replace(OCT_LEG, oi={d: big for d in DAYS}),
        replace(NOV_LEG, oi={d: 2**53 + 1 for d in DAYS}),
        DEC_LEG,
    ]
    frame = by_day(build_roll_map(make_inputs(legs=legs), rule="open_interest"))
    row = frame.loc["2024-10-22"]
    assert (row.held_oi_contracts, row.target_oi_contracts) == (big, 2**53 + 1)
    assert int(row.held_oi_contracts) > 0


def test_pnl_inr_is_an_exact_decimal_at_the_units_limit():
    october = replace(OCT_LEG, settle={"2024-10-22": 24000.01, "2024-10-23": 99999.99})
    frame = by_day(
        build_continuous_futures(
            make_inputs(legs=[SEP_LEG, october, NOV_LEG, DEC_LEG]), units=10**8
        )
    )
    value = frame.loc["2024-10-23", "pnl_inr"]
    assert isinstance(value, Decimal) and value == Decimal("7599998000000.00")
    pa.Table.from_pandas(
        frame.reset_index(drop=True), schema=CONTINUOUS_SCHEMA, preserve_index=False
    )
