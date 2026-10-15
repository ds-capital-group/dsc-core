// DSC-19 fixture bridge: native LEAN owns all trading/accounting; no Python.NET.
using System.Text.Json;
using QuantConnect;
using QuantConnect.Algorithm;
using QuantConnect.Data;
using QuantConnect.Brokerages;
using QuantConnect.Orders;
using QuantConnect.Orders.Fees;
using QuantConnect.Orders.Fills;
using QuantConnect.Securities;

public class EngineProbe : QCAlgorithm
{
    private JsonElement fixture;
    private readonly Dictionary<string, Symbol> symbols = new();
    private readonly List<object> fills = new();
    private readonly List<object> orders = new();
    private readonly List<object> valuations = new();
    private readonly HashSet<string> recorded = new();

    public override void Initialize()
    {
        fixture = JsonDocument.Parse(File.ReadAllText(GetParameter("case-path"))).RootElement.Clone();
        SetStartDate(2024, 1, 2);
        SetEndDate(2024, 1, 8);
        SetCash(fixture.GetProperty("initial_cash").GetDecimal());
        SetBrokerageModel(BrokerageName.Default, AccountType.Cash);
        SetBenchmark(_ => 1m);
        Settings.MinimumOrderMarginPortfolioPercentage = 0;
        foreach (var name in fixture.GetProperty("bars").EnumerateArray()
                     .Select(row => row.GetProperty("symbol").GetString()).Distinct().Order())
        {
            var security = AddEquity("SPIKE" + name, Resolution.Minute, fillForward: false, dataNormalizationMode: DataNormalizationMode.Raw);
            security.SetFeeModel(new FixtureFee(fixture.GetProperty("fee_rate").GetDecimal()));
            security.SetSettlementModel(new ImmediateSettlementModel());
            if (fixture.GetProperty("max_fill").ValueKind != JsonValueKind.Null)
                security.SetFillModel(new DailyCap(fixture.GetProperty("max_fill").GetDecimal(), fixture.GetProperty("fee_rate").GetDecimal()));
            symbols[name] = security.Symbol;
        }
    }

    public override void OnData(Slice data)
    {
        if (Time.Hour != 16 || Time.Minute != 0) return;
        var day = Time.ToString("yyyy-MM-dd");
        if (!recorded.Add(day)) return;
        valuations.Add(new {
            session = day, cash = Portfolio.Cash, equity = Portfolio.TotalPortfolioValue,
            positions = symbols.ToDictionary(pair => pair.Key, pair => Portfolio[pair.Value].Quantity)
        });
        var indexed = fixture.GetProperty("instructions").EnumerateArray()
            .Select((row, index) => (row, index))
            .Where(pair => pair.row.GetProperty("decision_session").GetString() == day)
            .OrderBy(pair => pair.row.GetProperty("quantity").GetDecimal() >= 0)
            .ThenBy(pair => pair.row.GetProperty("symbol").GetString());
        foreach (var (row, index) in indexed)
            MarketOnOpenOrder(symbols[row.GetProperty("symbol").GetString()],
                              row.GetProperty("quantity").GetDecimal(), tag: index.ToString());
    }

    public override void OnOrderEvent(OrderEvent item)
    {
        var order = Transactions.GetOrderById(item.OrderId);
        var name = symbols.Single(pair => pair.Value == item.Symbol).Key;
        orders.Add(new { order_id = int.Parse(order.Tag), session = Time.ToString("yyyy-MM-dd"),
                         symbol = name, status = item.Status.ToString().ToUpperInvariant() });
        if (item.Status == OrderStatus.Filled || item.Status == OrderStatus.PartiallyFilled)
            fills.Add(new {
                order_id = int.Parse(order.Tag), session = Time.ToString("yyyy-MM-dd"), symbol = name,
                quantity = item.FillQuantity, price = item.FillPrice, fee = item.OrderFee.Value.Amount
            });
    }

    public override void OnEndOfAlgorithm()
    {
        File.WriteAllText(GetParameter("result-path"), JsonSerializer.Serialize(
            new { fills, orders, valuations }, new JsonSerializerOptions { WriteIndented = true }));
    }

    private class FixtureFee(decimal rate) : FeeModel
    {
        public override OrderFee GetOrderFee(OrderFeeParameters p) =>
            new(new CashAmount(Math.Abs(p.Order.Quantity) * p.Security.Price * rate, "USD"));
    }

    private class DailyCap(decimal cap, decimal feeRate) : EquityFillModel
    {
        private readonly Dictionary<int, decimal> filled = new();
        private readonly Dictionary<DateTime, decimal> used = new();
        public override OrderEvent MarketOnOpenFill(Security asset, MarketOnOpenOrder order)
        {
            var day = asset.LocalTime.Date;
            var remaining = Math.Abs(order.Quantity) - filled.GetValueOrDefault(order.Id);
            var budget = cap - used.GetValueOrDefault(day);
            if (budget <= 0)
                return new OrderEvent(order, asset.LocalTime.ConvertToUtc(asset.Exchange.TimeZone),
                                      OrderFee.Zero);
            var item = base.MarketOnOpenFill(asset, order);
            if (item.Status != OrderStatus.Filled) return item;
            var quantity = Math.Min(remaining, budget);
            item.FillQuantity = quantity * Math.Sign(order.Quantity);
            item.Status = quantity == remaining ? OrderStatus.Filled : OrderStatus.PartiallyFilled;
            item.OrderFee = new OrderFee(new CashAmount(Math.Abs(item.FillQuantity) * item.FillPrice * feeRate, "USD"));
            filled[order.Id] = filled.GetValueOrDefault(order.Id) + quantity;
            used[day] = used.GetValueOrDefault(day) + quantity;
            return item;
        }
    }
}
