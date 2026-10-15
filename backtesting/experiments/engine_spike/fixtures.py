"""Small synthetic inputs and independent hand-calculated expectations (no provider data)."""

from copy import deepcopy

DATES = ["2024-01-02", "2024-01-03", "2024-01-04", "2024-01-05", "2024-01-08"]


def bars(symbol, opens, closes):
    return [
        dict(
            session=d,
            symbol=symbol,
            open=o,
            high=max(o, c) + 1,
            low=min(o, c) - 1,
            close=c,
            volume=1000,
        )
        for d, o, c in zip(DATES, opens, closes, strict=True)
    ]


def instruction(day, symbol, quantity):
    return dict(decision_session=DATES[day], symbol=symbol, quantity=quantity)


def cases():
    base = dict(
        initial_cash=1000.0,
        fee_rate=0.0,
        max_fill=None,
        bars=bars("A", [99, 100, 120, 125, 130], [100, 110, 120, 125, 130]),
        instructions=[instruction(0, "A", 5)],
        actions=[],
    )
    result = {}
    for name in [
        "buy_hold",
        "round_trip",
        "rebalance",
        "fees",
        "opening_gap",
        "partial",
        "missing_session",
        "split_unhandled",
        "dividend_unhandled",
    ]:
        result[name] = deepcopy(base)
    result["buy_hold"]["expected"] = dict(cash=500.0, equity=1150.0, positions={"A": 5.0})
    for name in ["round_trip", "fees"]:
        result[name]["instructions"].append(instruction(1, "A", -5))
    result["round_trip"]["expected"] = dict(cash=1100.0, equity=1100.0, positions={"A": 0.0})
    result["fees"]["fee_rate"] = 0.01  # Artificial oracle fee, NOT a broker tariff.
    result["fees"]["expected"] = dict(cash=1089.0, equity=1089.0, positions={"A": 0.0})

    result["rebalance"]["bars"] += bars("B", [49, 50, 40, 43, 44], [50, 45, 42, 44, 45])
    # At D0 known close/NAV: targets .4 A + .4 B => 4 A, 8 B.
    # At D1 known close/NAV=1000: .2 A + .6 B => 1 A, 13 B (cash-reservation probe).
    # The common rebalance below instead uses .5 B => 11 B, affordable before selling.
    # Frozen order intents isolate execution from strategy implementation in this spike.
    result["rebalance"]["instructions"] = [
        instruction(0, "A", 4),
        instruction(0, "B", 8),
        instruction(1, "A", -3),
        instruction(1, "B", 5),
    ]
    result["rebalance"]["expected"] = dict(
        cash=360.0, equity=1075.0, positions={"A": 1.0, "B": 13.0}
    )
    result["opening_gap"]["instructions"] = [instruction(0, "A", 10)]
    result["opening_gap"]["bars"][1].update(open=150, high=161, low=149, close=160)
    result["opening_gap"]["expected"] = dict(cash=1000.0, equity=1000.0, positions={"A": 0.0})
    result["partial"]["max_fill"] = 2
    result["partial"]["expected"] = dict(cash=435.0, equity=1085.0, positions={"A": 5.0})
    # An unrelated B feed advances the engine while A has no bar on D2.
    result["missing_session"]["bars"] = [
        b for b in base["bars"] if b["session"] != DATES[2]
    ] + bars("B", [50] * 5, [50] * 5)
    result["missing_session"]["instructions"].append(instruction(1, "A", -5))
    result["missing_session"]["expected"] = dict(
        cash=1125.0, equity=1125.0, positions={"A": 0.0, "B": 0.0}
    )
    result["split_unhandled"]["bars"] = bars("A", [100, 100, 50, 55, 60], [100, 100, 50, 55, 60])
    result["split_unhandled"]["actions"] = [dict(session=DATES[2], kind="split", ratio=2)]
    result["split_unhandled"]["expected"] = dict(cash=500.0, equity=1100.0, positions={"A": 10.0})
    result["dividend_unhandled"]["bars"] = bars("A", [100, 100, 98, 98, 98], [100, 100, 98, 98, 98])
    result["dividend_unhandled"]["actions"] = [
        dict(session=DATES[2], kind="dividend", amount_per_share=2)
    ]
    result["dividend_unhandled"]["expected"] = dict(cash=510.0, equity=1000.0, positions={"A": 5.0})
    # Preserve the original rebalance as a separate decision-time cash-reservation probe.
    result["cash_reservation"] = deepcopy(result["rebalance"])
    result["cash_reservation"]["expected"] = dict(
        cash=560.0, equity=1050.0, positions={"A": 1.0, "B": 8.0}
    )
    # A smaller second purchase fits the cash known at submission on every engine.
    result["rebalance"]["instructions"][-1]["quantity"] = 3
    result["rebalance"]["expected"] = dict(
        cash=440.0, equity=1065.0, positions={"A": 1.0, "B": 11.0}
    )
    result["partial_fees"] = deepcopy(result["partial"])
    result["partial_fees"]["fee_rate"] = 0.01
    result["partial_fees"]["expected"] = dict(cash=429.35, equity=1079.35, positions={"A": 5.0})
    return result
