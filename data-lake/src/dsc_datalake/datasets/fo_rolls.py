"""Causal futures roll maps, continuous series and roll-day PnL, built on read from daily bars.

Nothing here is stored. `DataLake.get_fo_roll_map` and `DataLake.get_continuous_futures` read
one underlying's futures bars (with each session's terms), the FO calendar and the reviewed
amendments, and these functions turn them into rows. See docs/usage.md for every column.

**Rows.** One row per valid whole-market session, including an explicit break when it
does not list the underlying.
`held_contract_id` is the position at the session's open (held from the previous settlement);
`roll` means it moves into `target_contract_id` at this session's settlement;
`held_after_contract_id` is the position after the settlement.

**Session ordering.** The decision for session D uses only the previous session's file
(S): its listed futures, their expiries and open interest, and the FO calendar as published by
00:00 India time on D. D's own file supplies only the settlement prices the switch trades at.
These are selected archive vintages, which may have been corrected or downloaded later.
The model does not prove their bytes were available at the historical decision time.

**Rules.** "expiry" rolls once at most N trading sessions *provably* remain before the held
contract's last trading date: a day the calendar can't prove closed counts as a possible
session. "open_interest" rolls on a crossover of `open_interest_contracts` (the next contract
strictly greater on S after being less than or equal on an earlier resolved session of the same
holding), always backed by the expiry rule with the same N.

**Canonical state.** The caller reads a warm-up before `start`. After the first expiry session
the holding is always the nearest unexpired future, whatever path led there, so every later row
is `state_basis="canonical"` and the same for any `start`.

**Outputs are theoretical settlement rebalances** at NSE's daily settlement prices: no slippage,
spread, fees, taxes, margin, delivery or integer-contract feasibility.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

import numpy as np
import pandas as pd
import pyarrow as pa

from dsc_datalake.datasets.exchange_calendar import INDIA_TIMEZONE
from dsc_datalake.datasets.fo_contract_specs import RESOLVED_LOT, RESOLVED_MULTIPLIER
from dsc_datalake.datasets.nse_fo_prices import exact_int64

ROLL_VERSION = "3"
"""Bump when a rule, status, column or equation changes; pins made under another version refuse.
2: every valid session is a row, OI crossovers per target, successors taken when listed,
calendar lineage, exact Decimal INR (QA fixes before the first merge).
3: reset OI comparison memory across days with no file and no proof of closure;
label archive-based results as retrospective rather than strict point-in-time replay."""
ROLL_WARMUP_DAYS = 45
"""Calendar days read before `start`: longer than the longest gap between monthly expiries."""
ROLLS_FROM = date(2015, 1, 1)
"""Legacy unit conventions before 2015 are unaudited; nothing earlier is read."""
ROLL_RULES = ("expiry", "open_interest")
ADJUSTMENTS = ("none", "difference", "ratio")
MAX_SESSIONS_BEFORE = 15
"""Keeps the holding within the two nearest serial months, so a successor is always listed."""
FUTURES = ("FUTIDX", "FUTSTK")
POINT_DECIMALS = 8
"""Settlements have at most two decimals; rounding differences removes float noise only."""
MAX_UNITS = 10**8
"""A sanity bound on the exposure (far above any NSE position); `pnl_inr` is an exact Decimal
at any size, so the bound is not what makes it exact."""
PNL_INR_TYPE = pa.decimal128(38, 2)
"""`pnl_inr` is exact: (settlement - reference) x units x value per point, from the published
two-decimal prices, rounded half-even to the paisa only at the end."""
NSE_FO_ROLL_MAP = "nse_fo_roll_map"
NSE_CONTINUOUS_FUTURES = "nse_continuous_futures"
EXECUTION_MODEL = (
    "theoretical settlement rebalance; excludes slippage, spread, fees, taxes, margin, delivery "
    "and integer-contract feasibility"
)
STOCK_FUTURES_FOLLOW_UP = "DSC-43"

POINT_IN_TIME = "point_in_time"
NO_PUBLICATION_EVIDENCE = "no_publication_evidence"
CALENDAR_UNAVAILABLE = "calendar_unavailable"

_TS = pa.timestamp("us", tz="UTC")
ROLL_MAP_SCHEMA = pa.schema(
    [
        pa.field("session_date", pa.date32(), nullable=False),
        pa.field("underlying_symbol", pa.string(), nullable=False),
        pa.field("instrument", pa.string(), nullable=False),
        ("held_contract_id", pa.string()),
        ("held_contract_key", pa.string()),
        ("held_expiry_date", pa.date32()),
        ("linked_from_contract_id", pa.string()),
        ("target_contract_id", pa.string()),
        ("target_contract_key", pa.string()),
        ("target_expiry_date", pa.date32()),
        ("held_after_contract_id", pa.string()),
        ("held_after_contract_key", pa.string()),
        pa.field("roll", pa.bool_(), nullable=False),
        ("decision_session", pa.date32()),
        pa.field("unverified_days_before", pa.int32(), nullable=False),
        ("trigger", pa.string()),
        pa.field("decision_status", pa.string(), nullable=False),
        pa.field("execution_status", pa.string(), nullable=False),
        ("sessions_left_min", pa.int32()),
        ("sessions_left_max", pa.int32()),
        pa.field("provisional", pa.bool_(), nullable=False),
        pa.field("calendar_basis", pa.string(), nullable=False),
        ("held_oi_contracts", pa.int64()),
        ("target_oi_contracts", pa.int64()),
        ("link", pa.string()),
        ("link_status", pa.string()),
        ("link_evidence", pa.string()),
        ("break_reason", pa.string()),
        pa.field("state_basis", pa.string(), nullable=False),
        pa.field("session_evidence_url", pa.string(), nullable=False),
        pa.field("session_evidence_sha256", pa.string(), nullable=False),
        ("session_revision_id", pa.string()),
        ("decision_evidence_sha256", pa.string()),
        ("master_sha256", pa.string()),
        ("calendar_evidence", pa.string()),
        ("calendar_evidence_sha256", pa.string()),
        pa.field("available_at", _TS, nullable=False),
        pa.field("availability_basis", pa.string(), nullable=False),
        pa.field("roll_rule", pa.string(), nullable=False),
        pa.field("roll_version", pa.string(), nullable=False),
        pa.field("evidence_version", pa.string(), nullable=False),
    ]
)
ROLL_MAP_COLUMNS = ROLL_MAP_SCHEMA.names
CONTINUOUS_SCHEMA = pa.schema(
    [
        *ROLL_MAP_SCHEMA,
        ("settlement_price", pa.float64()),
        ("target_settlement_price", pa.float64()),
        ("roll_basis_points", pa.float64()),
        ("reference_price", pa.float64()),
        ("pnl_from_session", pa.date32()),
        pa.field("units", pa.int64(), nullable=False),
        ("units_per_contract", pa.int64()),
        ("contracts_held", pa.float64()),
        pa.field("contracts_not_whole", pa.bool_(), nullable=False),
        ("pnl_points", pa.float64()),
        ("value_per_price_unit", pa.float64()),
        ("pnl_inr", PNL_INR_TYPE),
        pa.field("pnl_status", pa.string(), nullable=False),
        pa.field("pnl_inr_status", pa.string(), nullable=False),
        ("continuous_price", pa.float64()),
        ("adjustment_offset", pa.float64()),
        ("adjustment_factor", pa.float64()),
        pa.field("stretch_start", pa.bool_(), nullable=False),
    ]
)
CONTINUOUS_COLUMNS = CONTINUOUS_SCHEMA.names
UNITS = {
    "settlement_price": "price_unit (index points)",
    "target_settlement_price": "price_unit (index points)",
    "roll_basis_points": "price_unit (index points)",
    "reference_price": "price_unit (index points)",
    "pnl_points": "price_unit per underlying unit",
    "pnl_inr": "INR (exact Decimal)",
    "value_per_price_unit": "INR per price_unit per underlying unit",
    "units": "underlying units (constant exposure)",
    "units_per_contract": "underlying units per contract",
    "contracts_held": "contracts (theoretical when not whole)",
    "held_oi_contracts": "contracts",
    "target_oi_contracts": "contracts",
    "continuous_price": "price_unit, adjusted (not executable)",
    "adjustment_offset": "price_unit",
    "adjustment_factor": "ratio",
    "sessions_left_min": "FO sessions",
    "sessions_left_max": "FO sessions",
}
"""Unit of every quantity column."""

INPUT_COLUMNS = [
    "session_date",
    "contract_id",
    "contract_key",
    "instrument",
    "underlying_symbol",
    "expiry_date",
    "settlement_price",
    "open_interest_contracts",
    "session_lot",
    "evidence_url",
    "evidence_sha256",
    "revision_id",
    "available_at",
    "availability_basis",
]
"""Bar columns the builders need; spec columns (`units_per_contract`, `lot_status`,
`value_per_price_unit`, `multiplier_status`, `expiry_conflict`) are used when present."""


@dataclass(frozen=True)
class RollInputs:
    """Everything one roll computation reads. Built by `DataLake`; tests build it directly.

    `bars` are one underlying's futures bars from the warm-up start to the end, `calendar`
    maps India dates to FO calendar rows (with `trading_status` and `status_available_at`),
    `amendments` is `find_amendments` output, `masters` maps a session to its prior master's
    (sha256, available_at). Days after `today` are not in the calendar yet.

    `sessions` maps every session with a valid whole-market file to its lineage
    (`evidence_url`, `evidence_sha256`, `revision_id`, `available_at`, `availability_basis`),
    so a session that doesn't list the underlying still gets a row; without it, the sessions
    are the days `bars` covers. `unresolved_days` are days with no file and no proof the
    market was closed.
    """

    bars: pd.DataFrame
    calendar: Mapping[date, Mapping]
    amendments: pd.DataFrame
    start: date
    today: date
    evidence_version: str
    masters: Mapping[date, tuple] | None = None
    sessions: Mapping[date, Mapping] | None = None
    unresolved_days: frozenset = frozenset()


def check_roll_options(rule: str, sessions_before) -> None:
    if rule not in ROLL_RULES:
        raise ValueError(f"rule must be one of {list(ROLL_RULES)}, not {rule!r}")
    if (
        isinstance(sessions_before, bool)
        or not isinstance(sessions_before, int | np.integer)
        or not 0 <= sessions_before <= MAX_SESSIONS_BEFORE
    ):
        raise ValueError(
            f"sessions_before must be a whole number from 0 to {MAX_SESSIONS_BEFORE}, "
            f"not {sessions_before!r}"
        )


def check_continuous_options(units, adjustment: str) -> None:
    if isinstance(units, bool) or not isinstance(units, int | np.integer) or units == 0:
        raise ValueError(
            f"units must be a non-zero whole number of underlying units, not {units!r}"
        )
    if abs(int(units)) > MAX_UNITS:
        raise ValueError(
            f"units must be at most {MAX_UNITS:,} underlying units in size, not {units!r}: "
            "larger positions can't be carried exactly to the paisa"
        )
    if adjustment not in ADJUSTMENTS:
        raise ValueError(f"adjustment must be one of {list(ADJUSTMENTS)}, not {adjustment!r}")


def roll_rule_name(rule: str, sessions_before: int) -> str:
    return f"{rule}:sessions_before={int(sessions_before)}"


def build_roll_map(inputs: RollInputs, *, rule: str = "expiry", sessions_before: int = 0):
    """The roll map for sessions from `inputs.start` on (see `ROLL_MAP_COLUMNS`)."""
    check_roll_options(rule, sessions_before)
    rows = _simulate(inputs, rule, int(sessions_before))
    returned = [r for r in rows if r["session_date"] >= inputs.start]
    frame = _typed(_frame(returned, ROLL_MAP_SCHEMA), ROLL_MAP_SCHEMA)
    frame.attrs = _attrs(NSE_FO_ROLL_MAP, inputs, rule, sessions_before)
    return frame


def build_continuous_futures(
    inputs: RollInputs,
    *,
    units: int,
    rule: str = "expiry",
    sessions_before: int = 0,
    adjustment: str = "none",
):
    """The roll map plus settlement PnL at constant `units` and a forward-anchored series."""
    check_roll_options(rule, sessions_before)
    check_continuous_options(units, adjustment)
    rows = _simulate(inputs, rule, int(sessions_before))
    _pnl(rows, inputs, int(units))
    returned = [r for r in rows if r["session_date"] >= inputs.start]
    _continuous(returned, adjustment)
    frame = _typed(_frame(returned, CONTINUOUS_SCHEMA), CONTINUOUS_SCHEMA)
    frame.attrs = {
        **_attrs(NSE_CONTINUOUS_FUTURES, inputs, rule, sessions_before),
        "adjustment": adjustment,
    }
    return frame


def empty_frame(schema: pa.Schema, attrs: dict) -> pd.DataFrame:
    frame = _typed(pd.DataFrame(columns=schema.names), schema)
    frame.attrs = attrs
    return frame


def frame_attrs(kind: str, inputs: RollInputs, rule: str, sessions_before: int, **extra) -> dict:
    return {**_attrs(kind, inputs, rule, sessions_before), **extra}


# ----- The state machine -----


@dataclass(frozen=True)
class _Window:
    """Session bounds for one decision window, and the calendar evidence they rest on."""

    low: int
    high: int
    provisional: bool
    basis: str
    evidence: tuple = ()
    sha256: tuple = ()
    fetched_at: pd.Timestamp | None = None


_EXPIRY_SESSION = _Window(0, 0, False, POINT_IN_TIME)


class _Calendar:
    """Session counts for decision windows, using only what NSE had published by a moment."""

    def __init__(self, rows: Mapping[date, Mapping], today: date):
        self.rows = rows
        self.today = today
        self._cache: dict = {}

    def window(self, day: date, expiry: date) -> _Window:
        """FO sessions strictly after `day` through `expiry`, as known at 00:00 India on `day`."""
        key = (day, expiry)
        if key in self._cache:
            return self._cache[key]
        moment = pd.Timestamp(day, tz=INDIA_TIMEZONE).tz_convert("UTC")
        low = high = 0
        provisional, basis = False, POINT_IN_TIME
        evidence, sha256, fetched = set(), set(), []
        current = day + timedelta(days=1)
        while current <= expiry:
            row = self.rows.get(current)
            if row is None:
                high += 1
                provisional = True
                if current <= self.today:
                    basis = CALENDAR_UNAVAILABLE
            else:
                known = row.get("status_available_at")
                published = known is not None and not pd.isna(known)
                status = row.get("trading_status")
                if published and pd.Timestamp(known) <= moment and status in ("open", "closed"):
                    if status == "open":
                        low += 1
                        high += 1
                    evidence.add(_value(row, "status_evidence"))
                    sha256.add(_value(row, "status_evidence_sha256"))
                else:
                    high += 1
                    if not published and basis == POINT_IN_TIME:
                        basis = NO_PUBLICATION_EVIDENCE
                received = _value(row, "fetched_at")
                if received is not None:
                    fetched.append(pd.Timestamp(received))
            current += timedelta(days=1)
        self._cache[key] = _Window(
            low,
            high,
            provisional,
            basis,
            tuple(sorted(e for e in evidence if e)),
            tuple(sorted(h for h in sha256 if h)),
            max(fetched) if fetched else None,
        )
        return self._cache[key]


def _value(row: Mapping | None, column: str):
    if row is None:
        return None
    value = row.get(column)
    if value is None or (not isinstance(value, str | Decimal) and pd.isna(value)):
        return None
    return value


def _day(value) -> date:
    return pd.Timestamp(value).date()


def _simulate(inputs: RollInputs, rule: str, sessions_before: int) -> list[dict]:
    bars = inputs.bars
    if bars is None or bars.empty:
        return []
    instruments = set(bars["instrument"])
    if not instruments <= set(FUTURES):
        raise ValueError(f"Options never roll; got {sorted(instruments - set(FUTURES))} rows")
    if len(instruments) > 1 or bars["underlying_symbol"].nunique() > 1:
        raise ValueError("A roll map is for one underlying and one futures instrument")
    records = bars.sort_values(["session_date", "contract_key"]).to_dict("records")
    by_day: dict[date, dict[str, dict]] = {}
    expiry: dict[str, date] = {}
    key_of: dict[str, str] = {}
    for record in records:
        day = _day(record["session_date"])
        by_day.setdefault(day, {})[record["contract_id"]] = record
        expiry[record["contract_id"]] = _day(record["expiry_date"])
        key_of[record["contract_id"]] = record["contract_key"]
    links, lot_changes = _links(inputs.amendments)
    calendar = _Calendar(inputs.calendar or {}, inputs.today)
    masters = inputs.masters or {}
    sessions = inputs.sessions or {}
    unresolved = sorted(inputs.unresolved_days)
    symbol = records[0]["underlying_symbol"]
    instrument = records[0]["instrument"]
    rule_name = roll_rule_name(rule, sessions_before)
    # Every session with a valid file is a row, listed or not: skipping one would make the
    # next decision use the session before it, and its PnL bridge it silently.
    days = sorted(set(by_day) | set(sessions))

    after: str | None = None  # the position after the previous row's settlement
    pending_break: str | None = None
    latch: dict | None = None
    prior: dict | None = None  # last resolved OI relation: {"target": id, "relation": le|gt}
    canonical = False
    rows: list[dict] = []
    for index, day in enumerate(days):
        today_rows = by_day.get(day, {})
        previous = days[index - 1] if index else None
        before_rows = by_day.get(previous, {}) if previous else {}
        row = _blank_row(day, symbol, instrument, rule_name, inputs.evidence_version)
        row["state_basis"] = "canonical" if canonical else "query_start"
        row["decision_session"] = previous
        row["unverified_days_before"] = (
            sum(1 for d in unresolved if previous < d < day) if previous else 0
        )
        decision_gap = rows[-1]["unverified_days_before"] if rows else 0
        if row["unverified_days_before"] or decision_gap:
            # D compares S's OI with the earlier file's OI. A gap before S invalidates
            # that comparison too, even when S and D themselves are consecutive.
            prior = None
        _lineage(row, day, previous, today_rows, before_rows, sessions, masters.get(day))

        # Candidates come from S's file; a reviewed re-dating on D carries their identity over.
        candidates = []
        for cid in before_rows:
            moved = links.get((cid, day))
            target_id = moved[0] if moved else cid
            target_expiry = expiry.get(target_id, expiry[cid])
            if target_expiry >= day:
                candidates.append((target_expiry, target_id, cid))
        candidates.sort()

        held = None
        if after is not None:
            if after in today_rows:
                held = after
            elif (after, day) in links:
                held, evidence = links[(after, day)]
                row.update(
                    linked_from_contract_id=after,
                    link="expiry_revised",
                    link_status="reviewed",
                    link_evidence=evidence,
                )
            else:
                if not today_rows:
                    reason = "underlying_not_listed"
                elif expiry[after] < day:
                    reason = "held_expired_unobserved"
                else:
                    reason = "held_contract_absent"
                row["break_reason"] = reason
                row["held_contract_id"] = after
                row["held_contract_key"] = key_of.get(after)
                row["held_expiry_date"] = expiry.get(after)
                latch, prior = None, None
        elif pending_break is not None:
            row["break_reason"] = pending_break

        if latch is not None and latch["target"] is not None:
            if latch["target"] not in today_rows:
                moved = links.get((latch["target"], day))
                if moved:
                    latch["target"] = moved[0]
        if prior is not None and (prior["target"], day) in links:
            prior = dict(prior, target=links[(prior["target"], day)][0])

        if held is not None:
            row.update(
                held_contract_id=held,
                held_contract_key=key_of[held],
                held_expiry_date=expiry[held],
            )
            _lot_link(row, held, today_rows, before_rows, lot_changes, day)
            held_expiry = expiry[held]
            window = _EXPIRY_SESSION if held_expiry <= day else calendar.window(day, held_expiry)
            _window_columns(row, window)
            later = [c for c in candidates if c[0] > held_expiry and c[1] != held]
            target = later[0][1] if later else None
            ambiguous = len(later) > 1 and later[1][0] == later[0][0]
            source_row = before_rows.get(row["linked_from_contract_id"] or held)
            target_source = later[0][2] if later else None
            row["held_oi_contracts"] = _value(source_row, "open_interest_contracts")
            row["target_oi_contracts"] = _value(
                before_rows.get(target_source), "open_interest_contracts"
            )
            if latch is not None:
                row["decision_status"] = "latched"
                row["trigger"] = latch["trigger"]
                if latch["target"] is None and target is not None and not ambiguous:
                    # The roll had no successor (or two); S now lists exactly one: take it.
                    latch.update(target=target, ambiguous=False)
            else:
                nearest = candidates[0][0] if candidates else held_expiry
                if nearest < held_expiry:
                    # In the second-nearest: never roll further, and no comparison to carry.
                    status, trigger, prior = "hold", None, None
                else:
                    status, trigger, prior = _decide(
                        rule, sessions_before, row, day, held_expiry, window,
                        _value(source_row, "expiry_conflict"), prior,
                        None if ambiguous else target,
                    )  # fmt: skip
                if trigger is not None and ambiguous and held_expiry > day:
                    status, trigger = "unresolved:duplicate_expiry", None
                if trigger is not None:
                    latch = {"target": None if ambiguous else target, "trigger": trigger}
                    latch["ambiguous"] = ambiguous
                row["decision_status"] = status
                row["trigger"] = trigger
            after = held
            if latch is not None:
                target = latch["target"]
                if target is not None:
                    row.update(
                        target_contract_id=target,
                        target_contract_key=key_of.get(target),
                        target_expiry_date=expiry.get(target),
                    )
                reason = _pending(latch, held, today_rows)
                if reason is None:
                    row["roll"] = True
                    row["execution_status"] = "executed"
                    after, latch, prior = target, None, None
                elif held_expiry <= day:
                    row["execution_status"] = f"failed:{reason}"
                    pending_break = "no_successor" if reason == "no_successor" else "roll_failed"
                    after, latch, prior = None, None, None
                else:
                    row["execution_status"] = f"pending:{reason}"
            if after is not None:
                pending_break = None
        elif previous is None:
            row["decision_status"] = "unresolved:no_decision_session"
            row["execution_status"] = "not_entered:no_decision_session"
            after = None
        else:
            row["decision_status"] = "entry"
            pick = _entry_pick(day, candidates, today_rows, calendar, sessions_before)
            if pick is None:
                row["execution_status"] = "not_entered:no_candidate"
                after = None
                if row["break_reason"] in (
                    "held_contract_absent",
                    "held_expired_unobserved",
                    "underlying_not_listed",
                ):
                    pending_break = row["break_reason"]
            else:
                _window_columns(row, calendar.window(day, expiry[pick]))
                row["execution_status"] = "entered"
                after, pending_break, latch, prior = pick, None, None, None
        if after is not None:
            row["held_after_contract_id"] = after
            row["held_after_contract_key"] = key_of.get(after)
        row["_today"] = today_rows
        rows.append(row)
        if any(expiry[cid] == day for cid in today_rows):
            canonical = True  # after an expiry the holding is the nearest unexpired future
    return rows


def _window_columns(row: dict, window: _Window) -> None:
    row.update(
        sessions_left_min=window.low,
        sessions_left_max=window.high,
        provisional=window.provisional,
        calendar_basis=window.basis,
        calendar_evidence=";".join(window.evidence) or None,
        calendar_evidence_sha256=";".join(window.sha256) or None,
    )
    if window.fetched_at is not None:
        row["available_at"] = max(row["available_at"], window.fetched_at)


def _blank_row(day, symbol, instrument, rule_name, evidence_version) -> dict:
    row = {column: None for column in CONTINUOUS_COLUMNS}
    row.update(
        session_date=day,
        underlying_symbol=symbol,
        instrument=instrument,
        roll=False,
        execution_status="none",
        provisional=False,
        calendar_basis=POINT_IN_TIME,
        roll_rule=rule_name,
        roll_version=ROLL_VERSION,
        evidence_version=evidence_version,
        contracts_not_whole=False,
        stretch_start=False,
    )
    return row


def _lineage(row, day, previous, today_rows, before_rows, sessions, master) -> None:
    """The session file behind the row, the decision session's file and the prior master."""
    own = sessions.get(day) or next(iter(today_rows.values()))
    row["session_evidence_url"] = own["evidence_url"]
    row["session_evidence_sha256"] = own["evidence_sha256"]
    row["session_revision_id"] = _value(own, "revision_id")
    row["availability_basis"] = own["availability_basis"]
    times = [pd.Timestamp(own["available_at"])]
    before = sessions.get(previous) if previous else None
    if before is None and before_rows:
        before = next(iter(before_rows.values()))
    if before is not None:
        row["decision_evidence_sha256"] = before["evidence_sha256"]
        times.append(pd.Timestamp(before["available_at"]))
    if master:
        sha, published = master
        row["master_sha256"] = sha
        if published is not None and not pd.isna(published):
            times.append(pd.Timestamp(published))
    row["available_at"] = max(times)


def _links(amendments: pd.DataFrame | None):
    """Accepted re-datings {(from_id, first session after): (to_id, evidence)} and lot changes."""
    links: dict = {}
    lots: dict = {}
    if amendments is None or amendments.empty:
        return links, lots
    for a in amendments.to_dict("records"):
        first = a.get("first_session_after")
        if first is None or pd.isna(first):
            continue
        day = _day(first)
        if (
            a.get("field") == "identity"
            and a.get("relation") == "expiry_revised"
            and a.get("status") == "reviewed"
            and a.get("boundary") == "exact"
        ):
            links[(a["from_contract_id"], day)] = (a["to_contract_id"], a.get("evidence"))
        elif a.get("field") == "units_per_contract":
            lots[(a["to_contract_id"], day)] = (a.get("status"), a.get("evidence"))
    return links, lots


def _lot(row: Mapping | None):
    """The session's units per contract: the verified term, else the file's lot; never a
    lot the dated evidence contradicts."""
    status = _value(row, "lot_status")
    if status in RESOLVED_LOT:
        return int(row["units_per_contract"])
    if status is not None and str(status).startswith("conflict"):
        return None
    value = _value(row, "session_lot")
    return None if value is None else int(value)


def _lot_link(row, held, today_rows, before_rows, lot_changes, day) -> None:
    now = _lot(today_rows.get(held))
    then = _lot(before_rows.get(row["linked_from_contract_id"] or held))
    if now is None or then is None or now == then:
        return
    status, evidence = lot_changes.get((held, day), ("unexplained", None))
    if status not in ("reviewed",):
        status = "unexplained"
    kinds = [k for k in (row["link"], "lot_revision") if k]
    row["link"] = ";".join(kinds)
    row["link_status"] = ";".join(s for s in (row["link_status"], status) if s)
    row["link_evidence"] = ";".join(e for e in (row["link_evidence"], evidence) if e) or None


def _decide(rule, sessions_before, row, day, held_expiry, window, conflict, prior, target):
    """(decision status, trigger or None, updated OI relation) for a held nearest future."""
    on_expiry = held_expiry <= day
    in_window = on_expiry or window.high <= sessions_before
    reasons: list[str] = []
    if conflict and not on_expiry:
        in_window = False
        reasons.append("expiry_conflict")
    elif not in_window and window.low <= sessions_before:
        reasons.append("sessions_unknown")
    status, trigger = "hold", None
    if rule == "open_interest":
        crossed, prior, unresolved, lead = _crossover(row, prior, target)
        if crossed:
            trigger = "oi_crossover"
        elif lead:
            status = "no_crossover:lead_without_prior"
        if unresolved:
            reasons.insert(0, unresolved)
        if trigger is None and in_window:
            trigger = "backstop"
    elif in_window:
        trigger = "sessions_window"
    if trigger is not None:
        return "triggered", trigger, prior
    if reasons:
        return "unresolved:" + ";".join(reasons), None, prior
    return status, None, prior


def _crossover(row, prior, target):
    """(crossed, updated prior, unresolved reason, lead at start) from S's contract counts.

    A crossover is target > held on S after target <= held on the previous decision session,
    for the same target with both counts resolved. Any session without that (no target, two
    targets, a missing count) resets the memory, so a target that disappears and comes back
    above the held contract, or a data gap, never fires a roll."""
    held, target_oi = row["held_oi_contracts"], row["target_oi_contracts"]
    if target is None:
        return False, None, "oi_missing:target", False
    if held is None:
        return False, None, "oi_missing:held", False
    if target_oi is None:
        return False, None, "oi_missing:target", False
    if prior is not None and prior["target"] != target:
        prior = None
    relation = "gt" if target_oi > held else "le"
    crossed = relation == "gt" and prior is not None and prior["relation"] == "le"
    lead = relation == "gt" and prior is None
    return crossed, {"target": target, "relation": relation}, None, lead


def _pending(latch, held, today_rows) -> str | None:
    """Why the latched roll can't trade at this settlement, or None when it can."""
    if latch["target"] is None:
        return "duplicate_expiry" if latch.get("ambiguous") else "no_successor"
    if latch["target"] not in today_rows:
        return "target_not_listed"
    if _value(today_rows.get(held), "settlement_price") is None:
        return "held_settlement_missing"
    if _value(today_rows[latch["target"]], "settlement_price") is None:
        return "target_settlement_missing"
    return None


def _entry_pick(day, candidates, today_rows, calendar, sessions_before):
    """The nearest of S's futures the rule wouldn't roll out of at this settlement.

    Two futures with one expiry are never chosen between; the next expiry is considered."""
    shared = {e for e, n in pd.Series([c[0] for c in candidates]).value_counts().items() if n > 1}
    for expiry, cid, _ in candidates:
        if expiry <= day or cid not in today_rows or expiry in shared:
            continue
        if _value(today_rows[cid], "settlement_price") is None:
            continue
        if calendar.window(day, expiry).high > sessions_before:
            return cid
    return None


# ----- PnL and the continuous series -----


def _pnl(rows: list[dict], inputs: RollInputs, units: int) -> None:
    ref_price = ref_session = None
    previous_day = None
    for row in rows:
        today_rows = row["_today"]
        held = row["held_contract_id"]
        after = row["held_after_contract_id"]
        broken = row["break_reason"] is not None
        held_row = None if broken or held is None else today_rows.get(held)
        price = _value(held_row, "settlement_price")
        after_row = today_rows.get(after) if after else None
        row["units"] = units
        row["settlement_price"] = price
        if row["target_contract_id"] and row["target_contract_id"] in today_rows:
            row["target_settlement_price"] = _value(
                today_rows[row["target_contract_id"]], "settlement_price"
            )
        lot_row = held_row if held_row is not None else after_row
        lot = _lot(lot_row)
        row["units_per_contract"] = lot
        if lot:
            row["contracts_held"] = units / lot
            row["contracts_not_whole"] = units % lot != 0
        if broken:
            row["pnl_status"] = "break"
        elif held_row is None:
            entered = row["execution_status"] == "entered"
            row["pnl_status"] = "series_start" if entered else "no_position"
        elif price is None:
            row["pnl_status"] = "price_missing"
        elif ref_price is None:
            row["pnl_status"] = "no_reference"
        else:
            row["pnl_points"] = round(price - ref_price, POINT_DECIMALS)
            row["reference_price"] = ref_price
            row["pnl_from_session"] = ref_session
            if ref_session != previous_day:
                row["pnl_status"] = "spans_sessions"
            elif row["unverified_days_before"]:
                # A day between the two sessions had no file and no proof the market was shut.
                row["pnl_status"] = "spans_unverified_days"
            else:
                row["pnl_status"] = "ok"
        vpu_row = held_row if held_row is not None else after_row
        status = _value(vpu_row, "multiplier_status")
        value = _value(vpu_row, "value_per_price_unit")
        if status in RESOLVED_MULTIPLIER and value is not None:
            row["value_per_price_unit"] = float(value)
        if row["pnl_points"] is None:
            row["pnl_inr_status"] = "no_pnl"
        elif row["value_per_price_unit"] is None:
            row["pnl_inr_status"] = (
                f"terms_unresolved:value_per_price_unit:{status or 'not_joined'}"
            )
        else:
            move = Decimal(repr(float(price))) - Decimal(repr(float(ref_price)))
            row["pnl_inr"] = (move * units * Decimal(str(value))).quantize(Decimal("0.01"))
            row["pnl_inr_status"] = "ok"
        # The next reference: this priced row, or the incoming contract's entry price.
        if row["roll"] or row["execution_status"] == "entered":
            ref_price = _value(after_row, "settlement_price")
            ref_session = row["session_date"]
            if row["roll"]:
                row["roll_basis_points"] = round(ref_price - price, POINT_DECIMALS)
        elif price is not None:
            ref_price, ref_session = price, row["session_date"]
        elif after is None:
            ref_price = ref_session = None
        previous_day = row["session_date"]


def _continuous(rows: list[dict], adjustment: str) -> None:
    current = None  # the last non-null continuous price of the stretch
    for row in rows:
        today_rows = row.pop("_today", {})
        after = row["held_after_contract_id"]
        after_price = _value(today_rows.get(after), "settlement_price") if after else None
        price = row["settlement_price"]
        value = None
        if row["execution_status"] == "entered":
            value = after_price
            row["stretch_start"] = value is not None
        elif row["break_reason"] is not None or row["held_contract_id"] is None:
            value = None
        elif current is None:
            value = price
            row["stretch_start"] = value is not None
        elif adjustment == "none":
            value = price
        elif adjustment == "difference":
            if row["pnl_points"] is not None:
                value = current + row["pnl_points"]
        elif price is not None and row["reference_price"]:
            value = current * price / row["reference_price"]
        row["continuous_price"] = value
        if value is not None:
            current = value
            if adjustment != "none" and after_price is not None:
                row["adjustment_offset"] = value - after_price
                row["adjustment_factor"] = value / after_price if after_price else None
        if after is None:
            current = None
        if row["pnl_status"] is None:
            row["pnl_status"] = "no_position"
        if row["pnl_inr_status"] is None:
            row["pnl_inr_status"] = "no_pnl"


def _attrs(kind: str, inputs: RollInputs, rule: str, sessions_before: int) -> dict:
    return {
        "dsc_frame": kind,
        "roll_version": ROLL_VERSION,
        "roll_rule": roll_rule_name(rule, sessions_before),
        "evidence_version": inputs.evidence_version,
        "price_basis": "settlement",
        "currency": "INR",
        "execution_model": EXECUTION_MODEL,
        "executable": False,
        "replay": "retrospective",
        "point_in_time_safe": False,
        "units": dict(UNITS),
    }


def _frame(rows: list[dict], schema: pa.Schema) -> pd.DataFrame:
    """Object columns straight from the row values: building a frame from dicts turns an int
    column with gaps into float64 first, which rounds counts above 2**53."""
    return pd.DataFrame(
        {name: pd.Series([row[name] for row in rows], dtype=object) for name in schema.names}
    )


def _typed(frame: pd.DataFrame, schema: pa.Schema) -> pd.DataFrame:
    frame = frame.loc[:, schema.names].copy()
    for name in schema.names:
        kind = schema.field(name).type
        if kind == pa.date32():
            frame[name] = pd.to_datetime(frame[name]).dt.date
        elif kind == _TS:
            frame[name] = pd.to_datetime(frame[name], utc=True)
        elif kind in (pa.int64(), pa.int32()):
            frame[name] = exact_int64(frame[name])
        elif kind == pa.float64():
            frame[name] = frame[name].astype("float64")
        elif kind == PNL_INR_TYPE:
            values = [None if v is None or pd.isna(v) else Decimal(v) for v in frame[name]]
            frame[name] = pd.Series(values, index=frame.index, dtype=object)
        elif kind == pa.bool_():
            frame[name] = frame[name].astype(bool)
    table = pa.Table.from_pandas(frame, schema=schema, preserve_index=False, safe=True)
    result = table.to_pandas(
        types_mapper={pa.int64(): pd.Int64Dtype(), pa.int32(): pd.Int32Dtype()}.get
    )
    for name in schema.names:
        if schema.field(name).type == pa.date32():
            result[name] = pd.to_datetime(result[name]).astype("datetime64[ns]")
    return result
