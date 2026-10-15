"""Serialization and independent ledger validation; never simulates order matching."""

import hashlib
import json
import math
from pathlib import Path

TOLERANCE = 1e-8


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def fingerprint(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def save_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, sort_keys=True, indent=2, allow_nan=False) + "\n")


def validate(case, result):
    """Reconcile native events to independent cash/share and final economic oracles."""
    errors = []
    final = result["valuations"][-1]

    def check(label, actual, expected):
        if not math.isclose(actual, expected, abs_tol=TOLERANCE, rel_tol=0):
            errors.append(f"{label}: expected {expected}, got {actual}")

    for field in ["cash", "equity"]:
        check(field, final[field], case["expected"][field])
    for symbol, quantity in case["expected"]["positions"].items():
        check(symbol, final["positions"].get(symbol, 0), quantity)
    last_prices, by_day = {}, {}
    for b in case["bars"]:
        by_day.setdefault(b["session"], {})[b["symbol"]] = b["close"]
    cash = case["initial_cash"]
    positions = dict.fromkeys(case["expected"]["positions"], 0.0)
    for row in result["valuations"]:
        day = row["session"]
        last_prices.update(by_day[day])
        # These two fixtures explicitly assume immediate dividend cash on the ex-date.
        # General pay-date/receivable behavior belongs to DSC-22/23.
        for action in case["actions"]:
            if action["session"] == day:
                if action["kind"] == "split":
                    positions["A"] *= action["ratio"]
                else:
                    cash += positions["A"] * action["amount_per_share"]
        for fill in result["fills"]:
            if fill["session"] == day:
                cash -= fill["quantity"] * fill["price"] + fill["fee"]
                positions[fill["symbol"]] += fill["quantity"]
        check(f"{day} cash/fills", row["cash"], cash)
        for symbol, quantity in positions.items():
            check(f"{day} {symbol}/fills", row["positions"].get(symbol, 0), quantity)
        value = row["cash"] + sum(q * last_prices[s] for s, q in row["positions"].items())
        check(f"{day} equity identity", row["equity"], value)
    instructions = case["instructions"]
    bars = {(b["session"], b["symbol"]): b for b in case["bars"]}
    quantities, budgets = {}, {}
    for fill in result["fills"]:
        order_id = fill["order_id"]
        if not isinstance(order_id, int) or not 0 <= order_id < len(instructions):
            errors.append("unknown order ID")
            continue
        intent = instructions[order_id]
        if intent["symbol"] != fill["symbol"] or intent["decision_session"] >= fill["session"]:
            errors.append(f"fill without a prior decision for its order: {fill}")
        bar = bars.get((fill["session"], fill["symbol"]))
        if bar is None:
            errors.append("fill on a missing symbol bar")
        else:
            check("next-open price", fill["price"], bar["open"])
        check(
            "per-fill synthetic fee",
            fill["fee"],
            abs(fill["quantity"]) * fill["price"] * case["fee_rate"],
        )
        quantities[order_id] = quantities.get(order_id, 0) + fill["quantity"]
        if quantities[order_id] * intent["quantity"] < 0 or abs(quantities[order_id]) > abs(
            intent["quantity"]
        ):
            errors.append("wrong sign or overfilled order")
        if not float(fill["quantity"]).is_integer():
            errors.append("fractional share fill")
        key = fill["session"], fill["symbol"]
        budgets[key] = budgets.get(key, 0) + abs(fill["quantity"])
        if case["max_fill"] is not None and budgets[key] > case["max_fill"]:
            errors.append("per-session cap exceeded")
    return errors
