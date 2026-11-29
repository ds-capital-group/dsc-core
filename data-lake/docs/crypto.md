# Crypto market data pilot

This is an opt-in, read-only market data client. It does not place orders, configure recurring
ingestion or fetch anything when a normal DataLake is opened.

| Venue | 15-minute trade candles | Realized funding | Pilot limits |
| --- | --- | --- | --- |
| Binance | USDT spot, USDT linear perpetuals, active USDT options | Linear USDT perpetuals | Public option candles do not provide a verified expired chain |
| Bybit | USDT spot and USDT linear perpetuals | Linear USDT perpetuals | A regional or provider error is not missing market data |
| Deribit | Sparse option bars built from historical non-block trades | Not enabled | Use exact native contracts, including the lowercase `d` strike separator where present |

The pilot universe is BTC, ETH, SOL, BNB and XRP where the product is listed. Deribit does
not supply BNB options in this matrix. The pilot uses explicit contract symbols, not a
point-in-time option chain. Options do not include historical BBO, implied vol, or mark/index
prices and cannot be used as executable quotes.

Run from `data-lake/` using a destination approved for the data:

```bash
uv run python examples/crypto_backfill.py --root ./crypto-pilot \
  --start 2026-10-29 --end 2026-11-28 --approved-capture --funding \
  --instrument binance spot BTCUSDT \
  --instrument bybit perpetual BTCUSDT
```

The date arguments are inclusive UTC dates, covering a maximum of 31 completed UTC days.
The cutoff is 00:05 UTC the next morning. `--approved-capture` confirms that you have rights
to fetch the named products from that location and retain them in the chosen destination.
It is not an access override. Re-run with `--offline` and without `--approved-capture` to read
the same saved rows without contacting an exchange. To use a configured storage object in Python,
pass it explicitly to `crypto_lake(storage=..., start=..., end=...)` instead of `root`.
Python callers must explicitly supply `approved_capture=True` before an approved online fetch.

```python
from datetime import date
from dsc_datalake.datasets.crypto import crypto_id
from dsc_datalake.sources.crypto import crypto_lake

start, end = date(2026, 10, 29), date(2026, 11, 28)
lake = crypto_lake(root="./crypto-pilot", start=start, end=end)
bars = lake.get("crypto_15m_candles", [crypto_id("binance", "spot", "BTCUSDT")],
                start, end, cache="offline")
```

- `instrument_id` is `crypto:<exchange>:<product>:<native-symbol>`; the same symbol on two venues
  or as spot and perpetual is not the same instrument. `effective_at` is the candle open or
  funding timestamp. The completed interval ends 15 minutes after a candle's `effective_at`.
  `fetched_at` is local knowledge time, not historical availability.
- Spot and perp candles must have all 96 aligned opens per UTC day. Options are sparse and
  never forward-filled. A nonempty sparse response is reported as observed only and does not
  prove full historical coverage; empty sparse responses and provider errors fail rather than
  certify no trading. Deribit skips tagged block trades and cannot prove all historical trades
  were known at candle close.
- Prices and quantities use exact decimals. `price_unit` is USDT for Binance and Bybit, and
  the native settlement/quote denomination for Deribit option premiums. `volume` is native
  base quantity except Binance options, where it is native option quantity, not converted
  notional. `quote_volume` and `trade_count` are null where the feed does not provide them.
  `rate` is the signed funding fraction per event. It is never annualized or filled.
- JSON output is per instrument and dataset. A successful dense grid reports `exact_grid`;
  sparse options and funding report `observed_only`. Their cache manifest records the
  queried day range, not verified coverage of each date. A refresh explicitly queries it again.
  Any failed capture returns nonzero.
  A partial run may publish valid instruments independently, but failed instruments do not
  publish a new revision and are not written as a successful empty cache.

References: [Binance spot API](https://developers.binance.com/docs/binance-spot-api-docs/rest-api/market-data-endpoints),
[Binance futures API](https://developers.binance.com/docs/derivatives/usds-margined-futures/market-data/rest-api/Kline-Candlestick-Data),
[Binance options API](https://developers.binance.com/en/docs/catalog/core-trading-derivatives-trading-options/api/rest-api/market-data),
[Bybit V5 market API](https://bybit-exchange.github.io/docs/api-explorer/v5/market/market),
[Deribit historical instrument trades](https://docs.deribit.com/api-reference/market-data/public-get_last_trades_by_instrument_and_time).
