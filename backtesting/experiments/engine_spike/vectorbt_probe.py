"""Native vectorbt from_orders probe with explicitly delayed fixed order intents."""


def run(case):
    import numpy as np
    import pandas as pd
    import vectorbt as vbt

    rows = pd.DataFrame(case["bars"])
    closes = (
        rows.pivot(index="session", columns="symbol", values="close")
        .sort_index()
        .sort_index(axis=1)
    )
    opens = rows.pivot(index="session", columns="symbol", values="open").reindex_like(closes)
    sizes = pd.DataFrame(np.nan, index=closes.index, columns=closes.columns)
    ids = {}
    # Only locate the next bar; never use its price/volume to choose an order's size.
    for i, item in enumerate(case["instructions"]):
        candidates = opens.index[
            (opens.index > item["decision_session"]) & opens[item["symbol"]].notna()
        ]
        if len(candidates):
            day = candidates[0]
            sizes.loc[day, item["symbol"]] = item["quantity"]
            ids[(day, item["symbol"])] = i
    # Explicit sell-before-buy sequence for shared cash; stable symbol order within side.
    sequence = np.empty(sizes.shape, dtype=np.int64)
    for i, _day in enumerate(sizes.index):
        sequence[i] = sorted(
            range(len(sizes.columns)), key=lambda j: (not (sizes.iloc[i, j] < 0), j)
        )
    portfolio = vbt.Portfolio.from_orders(
        closes.ffill(),
        size=sizes,
        price=opens,
        init_cash=case["initial_cash"],
        fees=case["fee_rate"],
        cash_sharing=True,
        group_by=True,
        call_seq=sequence,
        size_granularity=1.0,
        direction="longonly",
        allow_partial=case["max_fill"] is not None,
        max_size=np.inf if case["max_fill"] is None else case["max_fill"],
        log=True,
        freq="1D",
        seed=0,
    )
    output = dict(fills=[], orders=[], valuations=[])
    for rec in portfolio.orders.records_arr:
        day, symbol = closes.index[int(rec["idx"])], closes.columns[int(rec["col"])]
        sign = 1 if int(rec["side"]) == 0 else -1
        output["fills"].append(
            dict(
                order_id=ids[(day, symbol)],
                session=day,
                symbol=symbol,
                quantity=float(rec["size"]) * sign,
                price=float(rec["price"]),
                fee=float(rec["fees"]),
            )
        )
    from vectorbt.portfolio.enums import OrderStatus, OrderStatusInfo

    names = {v: k for k, v in OrderStatus._asdict().items()}
    info_names = {v: k for k, v in OrderStatusInfo._asdict().items()}
    for rec in portfolio.logs.records_arr:
        day, symbol = closes.index[int(rec["idx"])], closes.columns[int(rec["col"])]
        if (day, symbol) in ids:
            output["orders"].append(
                dict(
                    order_id=ids[(day, symbol)],
                    session=day,
                    symbol=symbol,
                    status=names.get(int(rec["res_status"]), str(rec["res_status"])),
                    detail=info_names.get(int(rec["res_status_info"]), ""),
                )
            )
    cash, equity, positions = portfolio.cash(), portfolio.value(), portfolio.assets()
    for i, day in enumerate(closes.index):
        output["valuations"].append(
            dict(
                session=day,
                cash=float(cash.iloc[i]),
                equity=float(equity.iloc[i]),
                positions={
                    symbol: float(positions.iloc[i, j]) for j, symbol in enumerate(closes.columns)
                },
            )
        )
    return output
