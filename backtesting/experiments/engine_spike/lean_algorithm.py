"""LEAN Python algorithm used ONLY for the synthetic comparison."""

import json
from pathlib import Path

from AlgorithmImports import (
    CashAmount,
    DataNormalizationMode,
    FeeModel,
    ImmediateSettlementModel,
    OrderFee,
    OrderStatus,
    QCAlgorithm,
    Resolution,
)


class SyntheticFee(FeeModel):
    def __init__(self, rate):
        self.rate = rate

    def get_order_fee(self, parameters):
        value = abs(float(parameters.order.quantity)) * float(parameters.security.price) * self.rate
        return OrderFee(CashAmount(value, "USD"))


class EngineProbe(QCAlgorithm):
    def initialize(self):
        self.case = json.loads(Path(self.get_parameter("case-path")).read_text())
        self.set_start_date(2024, 1, 2)
        self.set_end_date(2024, 1, 8)
        self.set_cash(self.case["initial_cash"])
        self.set_benchmark(lambda dt: 1)
        self.settings.minimum_order_margin_portfolio_percentage = 0
        self.output = dict(fills=[], orders=[], valuations=[])
        self.symbols_by_name = {}
        self.order_ids = {}
        self.saved_days = set()
        for name in sorted({b["symbol"] for b in self.case["bars"]}):
            security = self.add_equity("SPIKE" + name, Resolution.MINUTE, fill_forward=False)
            security.set_data_normalization_mode(DataNormalizationMode.RAW)
            security.set_fee_model(SyntheticFee(self.case["fee_rate"]))
            security.set_settlement_model(ImmediateSettlementModel())
            self.symbols_by_name[name] = security.symbol
        self.reverse_symbols = {s: n for n, s in self.symbols_by_name.items()}

    def on_data(self, data):
        # Local minute fixture has only an opening observation and a closing observation.
        # Submit after the closing observation; native MOO supplies the next session price.
        if self.time.hour != 16 or self.time.minute != 0:
            return
        day = self.time.date().isoformat()
        if day in self.saved_days:
            return
        self.saved_days.add(day)
        self.output["valuations"].append(
            dict(
                session=day,
                cash=float(self.portfolio.cash),
                equity=float(self.portfolio.total_portfolio_value),
                positions={
                    name: float(self.portfolio[symbol].quantity)
                    for name, symbol in self.symbols_by_name.items()
                },
            )
        )
        for i, item in sorted(
            enumerate(self.case["instructions"]),
            key=lambda pair: (pair[1]["quantity"] >= 0, pair[1]["symbol"]),
        ):
            if item["decision_session"] == day:
                ticket = self.market_on_open_order(
                    self.symbols_by_name[item["symbol"]], item["quantity"], tag=str(i)
                )
                self.order_ids[ticket.order_id] = i

    def on_order_event(self, event):
        order = self.transactions.get_order_by_id(event.order_id)
        name = self.reverse_symbols[event.symbol]
        self.output["orders"].append(
            dict(
                order_id=int(order.tag),
                session=self.time.date().isoformat(),
                symbol=name,
                status=str(event.status),
            )
        )
        if event.status in [OrderStatus.FILLED, OrderStatus.PARTIALLY_FILLED]:
            self.output["fills"].append(
                dict(
                    order_id=int(order.tag),
                    session=self.time.date().isoformat(),
                    symbol=name,
                    quantity=float(event.fill_quantity),
                    price=float(event.fill_price),
                    fee=float(event.order_fee.value.amount),
                )
            )

    def on_end_of_algorithm(self):
        Path(self.get_parameter("result-path")).write_text(
            json.dumps(self.output, sort_keys=True, indent=2) + "\n"
        )
