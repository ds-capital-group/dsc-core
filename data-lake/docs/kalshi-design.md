# Kalshi minute candles: source design and acceptance

## Scope and authorization

The first slice supports an explicit binary market, with native one-minute public candles and
separate market observations. It does not discover an entire universe, infer an oldest available
date, reconstruct trade tapes, link to an equity or another venue, sign in to Kalshi, request
private data, place orders, schedule work, or backfill anything. Cross-provider joins require
separate reviewed mappings. Synthetic fixture coverage is not provider acceptance.

Public availability is not a license. The [Kalshi Developer Agreement, §§1, 3, 3.1][terms]
restricts collection/storage and requires permission for sharing. Obtain relevant API-use and
storage permission before executing; an approval for a particular destination is not permission
to write elsewhere. The separate website terms are not a substitute for API permission.
The catalogue remains **Limited**; no permission for redistribution, model training, provider-wide
backfill, or automated runs is inferred.

The adapter uses the ordinary DataLake Storage interface. It does not inspect the caller's IP,
location, storage provider, account, container, endpoints, credentials or approval documents.
Kalshi applies its own access controls. The ordinary DataLake and environment configuration do
not automatically register the adapter; the explicit factory also refuses an implicit default
storage fallback. Python callers can select an approved destination via `kalshi_lake(root=...)`,
`kalshi_lake(storage=...)`, or standard DataLake configuration.

Candles, observations, receipts and pins are kept under the reserved `_restricted_kalshi` subtree
independent of the backend. The generic lake-copy helper refuses it whether targeted directly or
seen under a parent, before writing any files. This is a library boundary, not protection against
external storage tools or users with access to the backend.

Synthetic fixtures run only in a disposable local lake, use distinct source identity, accept no
transport/storage target, and never make network calls.

## Identities and facts

- Market: `kalshi:market:<market ticker>` (the sole candle key). Event and series identities:
  `kalshi:event:<event ticker>` and `kalshi:series:<series ticker>`. Case/punctuation is validated,
  and the relationships come from the market and event payloads, never ticker parsing.
- Binary YES/NO are sides of the same market. Returned prices are the provider's trade price
  and YES bid/ask observations, without implying that quote-only minutes are trades.
- A separate dated observation row stores provider outcome, settlement value, market times,
  archive routing cutoff/observation times, and request coverage. The date labels the requested
  candle day, not the date the market terms were effective or known. Open, close and settlement
  are different instants; observing a current settled outcome does not make it known on close
  or on the historical candle date. Preserve native provider result labels without inferencing.
- Settlement and the cutoff determine routing. An old minute on a still-live market goes to
  the live endpoint; an archived market goes to the historical one after its settlement is
  checked against the observed cutoff. At most one rediscovery is allowed on a 404 or stale-cutoff contradiction; unresolved
  or conflicting route evidence fails rather than interpreting a 404 as no data. Equality is
  not before the cutoff. The trade cutoff is unrelated and not used by this adapter.

## Request, validation and evidence

- One UTC day per request, up to seven days per query: inclusive candle-end bounds from
  00:01 through next 00:00. A candle belongs to the UTC day of its preceding minute. A day
  can be requested only after 00:05 UTC the following day. This lag is our safety buffer, not
  a Kalshi publication SLA or assurance that the latest data is final.
- The live call explicitly disables carry-forward. The historical API has no corresponding
  option. Reject out-of-window/synthetic-looking timestamps rather than synthesizing or filling
  bars. Preserve price, YES bid and YES ask separately. The live and historical schema families
  normalize to exact USD decimals and fractional contract quantities; nulls stay null. Reject
  bad ticker/event matches, malformed rows, bounds/precision failures, conflicting duplicates,
  and incomplete responses. Identical duplicates are deduplicated.
- Provider-empty means a valid resolved market and structurally valid 200 response with no
  candles for that queried day. It does not prove no trade, no quote, a closure, continuous
  coverage, or archival completeness. For a successful nonempty window neither missing minutes
  nor trade-only omissions are filled. Failure does not publish coverage and refresh failure
  must leave prior accepted history alone.
- Read-only fixed-origin HTTPS GET, limited to these documented paths. TLS defaults and
  environment's approved proxy settings apply; redirects, auth/access denials, rate-limit
  responses, non-JSON and invalid packets fail without bypass or fabricated data.
- Market metadata and candles publish in one revision per market key. Receipts capture exact
  response bodies, request paths/parameters, HTTP status and observation times using the shared
  receipt/hashing mechanism. No publication timestamp is assumed. Reads using `as_of` select
  locally retained commits (not provider point-in-time history); pins and receipts use existing
  current-plus-previous retention. A historical caller never fetches or joins current outcomes.
- No raw real data is checked in. The test suite exercises public DataLake query/pin and
  offline replay paths with synthetic packets, cache windows/failures, schema, identity,
  clock semantics, portable storage and cache reuse, transport denial and copy protection without network use.

The separate bounded example runner plans without opening storage or making API calls. It
requires an explicit storage configuration and execution flag. Execution
resumes via ordinary cache coverage and is not enabled or launched by this change.

## Primary references

- [Live candle schema and inclusive request bounds][live]
- [Historical candle schema and request cap][historical]
- [Historical cutoff and routing][cutoff]
- [Market metadata][market] and [event metadata][event]

[terms]: https://kalshi-public-docs.s3.amazonaws.com/Kalshi-Developer-Agreement.pdf
[live]: https://docs.kalshi.com/api-reference/market/get-market-candlesticks
[historical]: https://docs.kalshi.com/api-reference/historical/get-historical-market-candlesticks
[cutoff]: https://docs.kalshi.com/api-reference/historical/get-historical-cutoff-timestamps
[market]: https://docs.kalshi.com/api-reference/market/get-market
[event]: https://docs.kalshi.com/api-reference/events/get-event
