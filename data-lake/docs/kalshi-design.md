# Kalshi minute candles: source design and acceptance

## Scope and authorization

The first slice supports an explicit binary market, with native one-minute public candles and
separate market observations. It does not discover an entire universe, infer an oldest available
date, reconstruct trade tapes, link to an equity or another venue, sign in to Kalshi, request
private data, place orders, schedule work, or backfill anything. Cross-provider joins require
separate reviewed mappings. Synthetic fixture coverage is not provider acceptance.

Public availability is not a license. The [Kalshi Developer Agreement, §§1, 3, 3.1][terms]
restricts API use and collection/storage and requires permission for sharing. A project's
provider-specific written permission must permit the intended API use and exact Azure research
storage. Use/edit the approval selector only after that review. The library records a nonsecret
approval reference, reviewer and date, not a credential or a license. The separate website data
terms are not a substitute for API permission. No account details or approval are bundled.
The catalogue stays **Limited**; no permission for exporter/shared lake migration, redistribution,
model training, bulk backfill, or automation is inferred.

No constructor defaults, environment settings, ordinary CLI, or equity calls enable Kalshi. The only real
entry point is an explicit, dedicated lake bound to an already configured Azure Storage
ContainerClient. It must use the literal canonical HTTPS Azure Blob endpoint, exact approved
account/container, and exact dedicated prefix ending `_restricted_kalshi`. Its Azure SDK client
requires standard verified TLS with redirects and secondary-host retries disabled so the approved selector is not rewritten.
No default live example,
credential or endpoint override is shipped. Generic lake copy rejects this subtree whether
targeted directly or encountered under a parent, before writing any files. This is a library
boundary; Azure RBAC and operators still control external Azure SDK/CLI access and exports.

Synthetic fixtures run only in a disposable local lake, use distinct source identity, accept no
transport/storage target, and never make HTTP or Azure calls.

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
  response bodies, request paths/parameters, HTTP status, observation times and the nonsecret
  approval in force when captured, using the shared
  receipt/hashing mechanism. No publication timestamp is assumed. Reads using `as_of` select
  locally retained commits (not provider point-in-time history); pins and receipts use existing
  current-plus-previous retention. A historical caller never fetches or joins current outcomes.
  Renewing approval for the same selector changes subsequent audit envelopes, not cache identity;
  it does not replay or rewrite an existing accepted day.
- No raw real data is checked in. The test suite exercises public DataLake query/pin and
  offline replay paths with synthetic packets, cache windows/failures, schema, identity,
  clock semantics, Azure binding, transport denial and copy protection without network use.

The separate bounded example runner plans without constructing Azure or making API calls. It
cannot execute without all approved storage fields and an explicit execution flag. Execution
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
