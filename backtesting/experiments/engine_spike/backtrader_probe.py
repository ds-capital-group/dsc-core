"""Minimal native Backtrader probe, not a production adapter."""


def run(case):
    import backtrader as bt
    import pandas as pd

    rows = pd.DataFrame(case["bars"])
    symbols = sorted(rows.symbol.unique())
    output = dict(fills=[], orders=[], valuations=[])
    intents = {}
    for i, intent in enumerate(case["instructions"]):
        intents.setdefault(intent["decision_session"], []).append((i, intent))

    class Probe(bt.Strategy):
        def __init__(self):
            self.sent = set()
            self.refs = {}
            self.bits_seen = {}

        def notify_order(self, order):
            local_id = self.refs[order.ref]
            output["orders"].append(
                dict(
                    order_id=local_id,
                    status=order.getstatusname(),
                    symbol=order.data._name,
                    session=bt.num2date(self.datetime[0]).date().isoformat(),
                )
            )
            bits = list(order.executed.exbits)
            for bit in bits[self.bits_seen.get(order.ref, 0) :]:
                output["fills"].append(
                    dict(
                        order_id=local_id,
                        symbol=order.data._name,
                        session=bt.num2date(bit.dt).date().isoformat(),
                        quantity=float(bit.size),
                        price=float(bit.price),
                        fee=float(bit.comm),
                    )
                )
            self.bits_seen[order.ref] = len(bits)

        def next(self):
            day = bt.num2date(self.datetime[0]).date().isoformat()
            if day in self.sent:
                return
            self.sent.add(day)
            output["valuations"].append(
                dict(
                    session=day,
                    cash=float(self.broker.getcash()),
                    equity=float(self.broker.getvalue()),
                    positions={d._name: float(self.getposition(d).size) for d in self.datas},
                )
            )
            for local_id, item in sorted(
                intents.get(day, []), key=lambda pair: (pair[1]["quantity"] >= 0, pair[1]["symbol"])
            ):
                data = self.getdatabyname(item["symbol"])
                qty = item["quantity"]
                order = (
                    self.buy(data=data, size=qty) if qty > 0 else self.sell(data=data, size=-qty)
                )
                self.refs[order.ref] = local_id

    engine = bt.Cerebro(stdstats=False, cheat_on_open=False)
    engine.broker.setcash(case["initial_cash"])
    engine.broker.set_coc(False)
    engine.broker.set_coo(False)
    engine.broker.setcommission(commission=case["fee_rate"], stocklike=True)
    if case["max_fill"] is not None:
        engine.broker.set_filler(bt.fillers.FixedSize(size=case["max_fill"]))
    for symbol in symbols:
        frame = rows[rows.symbol == symbol].copy()
        frame.index = pd.DatetimeIndex(frame.session)
        frame.index = frame.index.as_unit("ns")
        engine.adddata(bt.feeds.PandasData(dataname=frame), name=symbol)
    engine.addstrategy(Probe)
    engine.run(runonce=False, preload=False)
    return output
