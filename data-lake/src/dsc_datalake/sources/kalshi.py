"""Bounded Kalshi minute and market observations; opt-in approved Azure or synthetic fixtures."""

from __future__ import annotations

import base64
import json
import re
from collections import deque
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal, DecimalException
from http.client import HTTPException
from tempfile import TemporaryDirectory
from threading import Lock
from time import monotonic, sleep
from typing import TYPE_CHECKING, Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

import pandas as pd

from dsc_datalake.datasets.kalshi import (
    CANDLE_SCHEMA,
    KALSHI_DAY_LAG,
    KALSHI_MARKET_OBSERVATIONS,
    KALSHI_MINUTE_CANDLES,
    OBSERVATION_SCHEMA,
    OHLC,
    kalshi_id,
)
from dsc_datalake.sources.source import FetchRequest, FetchResult, Source, SourceError
from dsc_datalake.storage.restricted import KALSHI_RESTRICTED_PREFIX

KALSHI_API = "https://external-api.kalshi.com/trade-api/v2"
MAX_QUERY_DAYS = 7
_MAX_RESPONSE_BYTES = 2_000_000
_FIXED = re.compile(r"(?:0|[1-9][0-9]*)(?:\.[0-9]+)?", re.ASCII)


@dataclass(frozen=True)
class KalshiResponse:
    """Status and exact synthetic response body for one documented endpoint."""

    status: int
    body: bytes


if TYPE_CHECKING:
    from dsc_datalake.data_lake import DataLake
    from dsc_datalake.storage.azure_blob_storage import AzureBlobStorage


type FixtureResponses = dict[str, KalshiResponse | tuple[KalshiResponse, ...]]


class _Fixtures:
    """In-memory scripted response lookup, never an HTTP client."""

    def __init__(self, responses: FixtureResponses):
        if type(responses) is not dict:
            raise TypeError("Supply synthetic responses as a plain dict, not a transport")
        self._responses: dict[str, KalshiResponse | deque[KalshiResponse]] = {}
        self.calls: list[tuple[str, dict[str, int | str]]] = []
        self._lock = Lock()
        for path, sample in responses.items():
            if (
                type(path) is not str
                or not path.startswith("/")
                or path.startswith("//")
                or "?" in path
            ):
                raise ValueError("Fixture keys must be relative API paths")
            records = sample if type(sample) is tuple else (sample,)
            if not records or any(
                type(record) is not KalshiResponse
                or type(record.status) is not int
                or not 100 <= record.status <= 599
                or type(record.body) is not bytes
                or len(record.body) > _MAX_RESPONSE_BYTES
                for record in records
            ):
                raise TypeError("Use explicit bounded KalshiResponse fixtures")
            self._responses[path] = deque(records) if type(sample) is tuple else records[0]

    def get(self, path: str, params: Mapping[str, int | str]) -> KalshiResponse:
        with self._lock:
            self.calls.append((path, dict(params)))
            response = self._responses.get(path)
            if not response:
                raise SourceError(f"No synthetic Kalshi response scripted for {path}")
            return response.popleft() if isinstance(response, deque) else response


@contextmanager
def kalshi_fixture_lake(
    responses: FixtureResponses, *, clock: Callable[[], datetime] | None = None
) -> Iterator[DataLake]:
    """Exercise the adapter with invented responses in an isolated disposable local lake.

    This factory cannot accept an HTTP transport or a storage destination. No API-use
    authorization is inferred from a fixture or conferred by the package.
    """
    from dsc_datalake.data_lake import DataLake
    from dsc_datalake.settings import Settings

    fixtures = _Fixtures(responses)
    with TemporaryDirectory(prefix="dsc-kalshi-fixtures-") as root:
        lake = DataLake(root=root, settings=Settings(), clock=clock, add_built_in_datasets=False)
        source = _KalshiSource(api=fixtures, clock=lake._clock)
        _register(lake, source)
        yield lake


@dataclass(frozen=True)
class KalshiAzureApproval:
    """Attest to existing written API/internal-research storage rights for one Azure selector.

    This value is not a license; review the permission externally before providing it.
    Only public read/capture, internal storage and internal replay are supported here.
    No credentials or complete permission documents may be used as the reference.
    """

    account: str
    container: str
    prefix: str
    approval_reference: str
    approved_by: str
    approved_on: date

    def __post_init__(self) -> None:
        if not isinstance(self.account, str) or not re.fullmatch(r"[a-z0-9]{3,24}", self.account):
            raise ValueError("Kalshi approval requires an Azure Storage account name")
        if not isinstance(self.container, str) or not re.fullmatch(
            r"(?!.*--)[a-z0-9][a-z0-9-]{1,61}[a-z0-9]", self.container
        ):
            raise ValueError("Kalshi approval requires an Azure container name")
        parts = self.prefix.split("/") if isinstance(self.prefix, str) else []
        if (
            not parts
            or parts[-1] != KALSHI_RESTRICTED_PREFIX
            or any(p in (".", "..") or not re.fullmatch(r"[a-zA-Z0-9_.-]+", p) for p in parts)
        ):
            raise ValueError("Kalshi approval requires the exact dedicated restricted prefix")
        if (
            type(self.approved_on) is not date
            or not isinstance(self.approved_by, str)
            or not self.approved_by.strip()
            or len(self.approved_by) > 100
            or not isinstance(self.approval_reference, str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{2,79}", self.approval_reference)
        ):
            raise ValueError(
                "Kalshi approval requires a reviewer, date and nonsecret approval reference"
            )


def _check_azure(storage: AzureBlobStorage, approval: KalshiAzureApproval) -> None:
    from azure.core.pipeline.policies import RedirectPolicy
    from azure.core.pipeline.transport import RequestsTransport
    from azure.storage.blob import ContainerClient, ExponentialRetry, LinearRetry

    from dsc_datalake.storage.azure_blob_storage import AzureBlobStorage

    if type(storage) is not AzureBlobStorage or type(approval) is not KalshiAzureApproval:
        raise ValueError("Kalshi requires an approved AzureBlobStorage selector")
    client = storage.container
    if type(client) is not ContainerClient:
        raise ValueError("Kalshi requires a real Azure ContainerClient")
    address = urlsplit(client.url)
    if (
        address.scheme != "https"
        or address.netloc != f"{approval.account}.blob.core.windows.net"
        or address.path.rstrip("/") != f"/{approval.container}"
        or address.fragment
        or client.account_name != approval.account
        or client.container_name != approval.container
        or storage.prefix != approval.prefix
    ):
        raise ValueError(
            "Actual Azure endpoint, container or restricted prefix does not match Kalshi approval"
        )
    # ContainerClient.url is only the primary URI; Azure retry/redirect policies can
    # otherwise write or read through a different hostname without changing that URI.
    canonical = f"{approval.account}.blob.core.windows.net"
    policies = [
        getattr(runner, "_policy", runner)
        for runner in getattr(client._pipeline, "_impl_policies", ())
    ]
    redirects = [p for p in policies if type(p) is RedirectPolicy]
    retries = [p for p in policies if type(p) in (ExponentialRetry, LinearRetry)]
    if (
        client.primary_hostname != canonical
        or client.secondary_hostname != f"{approval.account}-secondary.blob.core.windows.net"
        or client.location_mode != "primary"
        or len(redirects) != 1
        or redirects[0].allow is not False
        or len(retries) != 1
        or retries[0].retry_to_secondary is not False
        or type(client._pipeline._transport) is not RequestsTransport
        or client._pipeline._transport.connection_config.verify is not True
    ):
        raise ValueError(
            "Kalshi Azure client requires verified HTTPS with redirects and secondary retries disabled"
        )


def kalshi_azure_lake(storage: AzureBlobStorage, *, approval: KalshiAzureApproval) -> DataLake:
    """Bind the read-only Kalshi adapter to a dedicated approved Azure research prefix only.

    No API requests occur at construction. Default DataLake, environment configuration
    and the CLI never enable Kalshi. This factory accepts no transport or endpoint override.
    """
    from dsc_datalake.data_lake import DataLake
    from dsc_datalake.settings import Settings

    _check_azure(storage, approval)
    lake = DataLake(storage=storage, settings=Settings(), add_built_in_datasets=False)
    if approval.approved_on > lake._clock().astimezone(UTC).date():
        raise ValueError("Kalshi approval cannot be future dated")

    def check_binding() -> None:
        if (
            lake.storage is not storage
            or lake._cache.storage is not storage
            or lake._cache.revisions.storage is not storage
        ):
            raise ValueError("Kalshi lake storage changed after approval binding")
        _check_azure(storage, approval)

    source = _KalshiSource(api=_PublicGet(check_binding), clock=lake._clock, approval=approval)
    _register(lake, source)
    return lake


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_API_PATH = re.compile(
    r"/(?:historical/cutoff|markets/[A-Z0-9][A-Z0-9._-]*|historical/markets/[A-Z0-9][A-Z0-9._-]*(?:/candlesticks)?|events/[A-Z0-9][A-Z0-9._-]*|series/[A-Z0-9][A-Z0-9._-]*/markets/[A-Z0-9][A-Z0-9._-]*/candlesticks)",
    re.ASCII,
)


class _PublicGet:
    """Only fixed-origin public GET; no account headers, redirects or retry on denial."""

    def __init__(self, binding: Callable[[], None]):
        self._binding = binding
        self._lock = Lock()
        self._next_at = 0.0

    def check_binding(self) -> None:
        self._binding()

    def get(self, path: str, params: Mapping[str, int | str]) -> KalshiResponse:
        self.check_binding()
        if not _API_PATH.fullmatch(path):
            raise SourceError("Kalshi source refused an unapproved endpoint")
        if path.endswith("/candlesticks"):
            plain = {"start_ts", "end_ts", "period_interval"}
            start, end = params.get("start_ts"), params.get("end_ts")
            live = path.startswith("/series/")
            if (
                set(params) != (plain | {"include_latest_before_start"} if live else plain)
                or type(start) is not int
                or type(end) is not int
                or start < 0
                or start % 86400 != 60
                or end - start != 86340
                or params.get("period_interval") != 1
                or (live and params.get("include_latest_before_start") != "false")
            ):
                raise SourceError("Kalshi request must be one day of native one-minute candles")
        elif params:
            raise SourceError("Kalshi metadata requests cannot include extra parameters")
        url = KALSHI_API + path + ("?" + urlencode(params) if params else "")
        req = Request(
            url,
            method="GET",
            headers={"Accept": "application/json", "User-Agent": "dsc-datalake/0.3"},
        )
        with self._lock:
            wait = self._next_at - monotonic()
            if wait > 0:
                sleep(wait)
            self._next_at = monotonic() + 0.5
        try:
            with build_opener(_NoRedirect()).open(req, timeout=20) as response:
                declared = response.headers.get("Content-Length")
                if declared is not None and (
                    not declared.isascii()
                    or not declared.isdecimal()
                    or len(declared) > 10
                    or int(declared) > _MAX_RESPONSE_BYTES
                ):
                    raise SourceError("Kalshi returned an invalid response length")
                body = response.read(_MAX_RESPONSE_BYTES + 1)
                if (
                    response.status != 200
                    or response.headers.get_content_type() != "application/json"
                    or len(body) > _MAX_RESPONSE_BYTES
                    or (declared is not None and int(declared) != len(body))
                ):
                    raise SourceError(
                        "Kalshi returned non-JSON or an incomplete or oversized response"
                    )
                return KalshiResponse(response.status, body)
        except HTTPError as error:
            with error:
                if error.code == 404:
                    return KalshiResponse(404, error.read(_MAX_RESPONSE_BYTES + 1))
                # Especially never retry or switch routes on 401, 403 or 429.
                raise SourceError(f"Kalshi public GET failed (HTTP {error.code})") from None
        except (URLError, HTTPException, OSError) as error:
            raise SourceError("Kalshi public GET did not complete") from error


class _NotFound(SourceError):
    pass


class _RouteUncertain(SourceError):
    pass


def _unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON object member")
        result[key] = value
    return result


def _reject_constant(_: str) -> Any:
    raise ValueError("non-finite JSON token")


def kalshi_window(start: str | date, end: str | date, now: datetime) -> tuple[date, date]:
    def parse(value: str | date) -> date:
        if type(value) is date:
            return value
        if isinstance(value, str):
            result = date.fromisoformat(value)
            if value == result.isoformat():
                return result
        raise ValueError("Use UTC dates in YYYY-MM-DD format")

    a, b = parse(start), parse(end)
    if not 0 <= (b - a).days < MAX_QUERY_DAYS or a.year < 1970 or b == date.max:
        raise ValueError(f"Use an ordered window of up to {MAX_QUERY_DAYS} UTC days")
    boundary = datetime.combine(b + timedelta(days=1), time.min, UTC)
    if boundary + KALSHI_DAY_LAG > now:
        raise ValueError("A UTC day is accepted no earlier than 00:05 UTC the next day")
    return a, b


def _object(value: Any, field: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise SourceError(f"Kalshi {field} must be an object")
    return value


def _text(value: Any, field: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise SourceError(f"Kalshi {field} must be a string")
    return value or None


def _instant(value: Any, field: str) -> datetime | None:
    label = _text(value, field)
    if label is None:
        return None
    try:
        ts = datetime.fromisoformat(label)
        if ts.tzinfo is None:
            raise ValueError("not timezone-aware")
        return ts.astimezone(UTC)
    except (OverflowError, ValueError) as error:
        raise SourceError(f"Invalid Kalshi {field} timestamp") from error


def _id(kind, ticker):
    try:
        return kalshi_id(kind, ticker)
    except ValueError as error:
        raise SourceError(f"Invalid Kalshi {kind} ticker from provider") from error


def _fixed(value: Any, scale: int, field: str) -> Decimal | None:
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > 30 or not _FIXED.fullmatch(value):
        raise SourceError(f"Kalshi {field} must be a nonnegative fixed-point string")
    try:
        n = Decimal(value)
        if (
            max(-n.as_tuple().exponent, 0) > scale
            or (scale == 4 and n > 1)
            or (scale == 2 and n >= 10**22)
        ):
            raise ValueError("out of range")
        return n
    except (DecimalException, ValueError) as error:
        raise SourceError(f"Invalid Kalshi {field} precision or range") from error


def _prices(raw: dict, field: str, *, live: bool) -> dict[str, Decimal | None]:
    obj = _object(raw[field], field) if raw.get(field) is not None else {}
    suffix = "_dollars" if live else ""
    fields = (*OHLC, "mean", "previous", "min", "max") if field == "price" else OHLC
    values = {tag: _fixed(obj.get(tag + suffix), 4, f"{field}.{tag}") for tag in fields}
    if any(obj.get(tag if live else tag + "_dollars") is not None for tag in fields):
        raise SourceError("Kalshi candle price fields do not match the selected route schema")
    o, h, lo, c = (values[tag] for tag in OHLC)
    if (
        h is not None
        and lo is not None
        and h < lo
        or any(
            v is not None and ((lo is not None and v < lo) or (h is not None and v > h))
            for v in (o, c)
        )
    ):
        raise SourceError(f"Kalshi {field} OHLC is inconsistent")
    return {f"{field}_{tag}_usd": value for tag, value in values.items()}


def _candles(response: dict, *, ticker: str, market_id: str, day: date, route: str) -> list[dict]:
    one_minute = timedelta(minutes=1)
    midnight = datetime.combine(day, time.min, UTC)
    low = int((midnight + one_minute).timestamp())
    high = int((midnight + timedelta(days=1)).timestamp())
    raw = response.get("candlesticks")
    if (
        response.get("ticker") != ticker
        or not isinstance(raw, list)
        or len(raw) > 1440
        or response.get("cursor")
        or response.get("has_more")
    ):
        raise SourceError("Kalshi candle ticker, shape or completion mismatch")
    live = route == "live"
    v_field = "volume_fp" if live else "volume"
    oi_field = "open_interest_fp" if live else "open_interest"
    seen = {}
    for value in raw:
        item = _object(value, "candle")
        end = item.get("end_period_ts")
        if type(end) is not int or not low <= end <= high or end % 60 != 0:
            raise SourceError("Kalshi candle end is outside the UTC minute window")
        if not {v_field, oi_field, "price", "yes_bid", "yes_ask"} <= item.keys():
            raise SourceError("Kalshi candle fields do not match the selected route schema")
        row = {
            "market_id": market_id,
            "date": day,
            "end_at": datetime.fromtimestamp(end, UTC),
            "volume_contracts": _fixed(item[v_field], 2, v_field),
            "open_interest_contracts": _fixed(item[oi_field], 2, oi_field),
        }
        for col in ("price", "yes_bid", "yes_ask"):
            row.update(_prices(item, col, live=live))
        # The provider may include previous-trade context for quote-only minutes; never turn it into OHLC.
        if end in seen and seen[end] != row:
            raise SourceError("Conflicting duplicate Kalshi minute")
        seen[end] = row
    return [seen[key] for key in sorted(seen)]


class _Capture:
    def __init__(self, api: _Fixtures | _PublicGet, clock: Callable[[], datetime]):
        self._api = api
        self._clock = clock
        self.responses: list[dict] = []

    def get(self, path: str, **params: int | str) -> tuple[dict, datetime]:
        reply = self._api.get(path, params)
        if len(reply.body) > _MAX_RESPONSE_BYTES:
            raise SourceError("Kalshi response exceeded the size budget")
        observed = self._clock().astimezone(UTC)
        if reply.status not in (200, 404):
            raise SourceError(f"Kalshi public GET failed (HTTP {reply.status})")
        self.responses.append(
            {
                "path": path,
                "query": params,
                "status": reply.status,
                "received_at": observed.isoformat(),
                "body_base64": base64.b64encode(reply.body).decode("ascii"),
            }
        )
        if reply.status == 404:
            raise _NotFound("Kalshi resource not found")
        try:
            payload = json.loads(
                reply.body,
                object_pairs_hook=_unique_json_object,
                parse_constant=_reject_constant,
            )
        except (UnicodeError, ValueError) as error:
            raise SourceError("Kalshi response is not valid JSON") from error
        return _object(payload, "response"), observed

    def locate(self, ticker: str) -> tuple[str, dict, datetime, datetime, datetime, str]:
        route = "live"
        cut, cut_observed = self.get("/historical/cutoff")
        cutoff = _instant(cut.get("market_settled_ts"), "market_settled_ts")
        if cutoff is None:
            raise SourceError("Kalshi cutoff missing market_settled_ts")
        try:
            live_payload, observed = self.get(f"/markets/{ticker}")
            market = self._market(live_payload, ticker)
            settled = _instant(market.get("settlement_ts"), "settlement_ts")
            if settled is not None and settled < cutoff:
                route = "archive"
        except _NotFound:
            route = "archive"
        if route == "archive":
            archived, observed = self.get(f"/historical/markets/{ticker}")
            market = self._market(archived, ticker)
            settled = _instant(market.get("settlement_ts"), "settlement_ts")
            if settled is None:
                raise SourceError("Kalshi historical market has no verified settlement time")
            if settled >= cutoff:
                raise _RouteUncertain("Kalshi historical market conflicts with the observed cutoff")
        elif settled is None and (
            market.get("status") in ("finalized", "settled", "determined") or market.get("result")
        ):
            raise SourceError("Kalshi settlement time is unknown for a resolved market")
        event_ticker = market.get("event_ticker")
        _id("event", event_ticker)
        response, event_observed = self.get(f"/events/{event_ticker}")
        event = _object(response.get("event"), "event")
        if event.get("event_ticker") != event_ticker:
            raise SourceError("Kalshi event response does not match the market's event ticker")
        series_ticker = event.get("series_ticker")
        _id("series", series_ticker)
        return route, market, max(observed, event_observed), cutoff, cut_observed, series_ticker

    @staticmethod
    def _market(payload: dict, ticker: str) -> dict:
        market = _object(payload.get("market"), "market")
        if market.get("ticker") != ticker or market.get("market_type") != "binary":
            raise SourceError("Kalshi market ticker mismatch or unsupported market type")
        return market


def _register(lake: DataLake, source: _KalshiSource) -> None:
    from dsc_datalake.datasets.kalshi import kalshi_market_observations, kalshi_minute_candles

    for member in (kalshi_minute_candles, kalshi_market_observations):
        lake.add_dataset(member, source)


class _KalshiSource(Source):
    parser_version = "kalshi-minute-1"

    def __init__(
        self, *, api: _Fixtures | _PublicGet, clock: Callable[[], datetime], approval=None
    ):
        self._get = api
        self._clock = clock
        self._approval = approval
        self.name = "kalshi_fixture" if type(api) is _Fixtures else "kalshi"

    def check_binding(self) -> None:
        if type(self._get) is _PublicGet:
            self._get.check_binding()

    def settings(self) -> dict[str, Any]:
        # Only semantic settings participate in current cache identity. Approval renewals
        # alter the audit envelope of future captures, not the meaning of existing data.
        return {
            "mode": "approved_azure_only" if self._approval else "synthetic_fixture_only",
            "api_contract": KALSHI_API,
            "period_minutes": 1,
        }

    def _capture_envelope(self, capture: _Capture) -> bytes:
        contents = {"format": 1, "mode": self.settings()["mode"], "responses": capture.responses}
        approval = self._approval
        if approval is not None:
            contents["approval"] = {
                "reference": approval.approval_reference,
                "reviewed_by": approval.approved_by,
                "reviewed_on": approval.approved_on.isoformat(),
                "storage_account": approval.account,
                "storage_container": approval.container,
                "storage_prefix": approval.prefix,
            }
        return json.dumps(contents, separators=(",", ":")).encode()

    def fetch(self, request: FetchRequest) -> FetchResult:
        group = {KALSHI_MINUTE_CANDLES, KALSHI_MARKET_OBSERVATIONS}
        if set(request.datasets) != group or request.start is None or request.end is None:
            raise SourceError("Kalshi fetch requires its entire dated candle/observation group")
        try:
            first, last = kalshi_window(request.start, request.end, self._clock())
        except ValueError as error:
            raise SourceError(str(error)) from error
        market_id = request.key.get("market_id", "")
        ticker = market_id.removeprefix("kalshi:market:")
        if _id("market", ticker) != market_id:
            raise SourceError("Kalshi expects its canonical market identity")

        self.check_binding()
        capture = _Capture(self._get, self._clock)
        candle_rows: list[dict] = []
        observations: list[dict] = []
        for offset in range((last - first).days + 1):
            day = first + timedelta(days=offset)
            midnight = datetime.combine(day, time.min, UTC)
            # Re-read cutoff, identity and route once on a 404 or contradictory archive routing.
            for attempt in range(2):
                try:
                    route, market, observed, cutoff, cut_observed, series = capture.locate(ticker)
                    path = (
                        f"/series/{series}/markets/{ticker}/candlesticks"
                        if route == "live"
                        else f"/historical/markets/{ticker}/candlesticks"
                    )
                    params: dict[str, int | str] = {
                        "start_ts": int((midnight + timedelta(minutes=1)).timestamp()),
                        "end_ts": int((midnight + timedelta(days=1)).timestamp()),
                        "period_interval": 1,
                    }
                    if route == "live":
                        params["include_latest_before_start"] = "false"
                    response, _ = capture.get(path, **params)
                    break
                except (_NotFound, _RouteUncertain) as error:
                    if attempt:
                        raise SourceError(
                            "Kalshi window unresolved after one route rediscovery"
                        ) from error
            rows = _candles(response, ticker=ticker, market_id=market_id, day=day, route=route)
            candle_rows.extend(rows)
            observations.append(
                {
                    "market_id": market_id,
                    "date": day,
                    "market_ticker": ticker,
                    "event_id": _id("event", market.get("event_ticker")),
                    "series_id": _id("series", series),
                    "observed_at": observed,
                    "open_at": _instant(market.get("open_time"), "open_time"),
                    "close_at": _instant(market.get("close_time"), "close_time"),
                    "settled_at": _instant(market.get("settlement_ts"), "settlement_ts"),
                    "status": _text(market.get("status"), "status"),
                    "result": _text(market.get("result"), "result"),
                    "settlement_value_usd": _fixed(
                        market.get("settlement_value_dollars"), 4, "settlement_value_dollars"
                    ),
                    "route": route,
                    "market_settled_cutoff_at": cutoff,
                    "cutoff_observed_at": cut_observed,
                    "provider_bar_count": len(rows),
                    "window_status": "provider_rows" if rows else "provider_empty",
                }
            )
        return FetchResult(
            {
                KALSHI_MINUTE_CANDLES: pd.DataFrame(candle_rows, columns=CANDLE_SCHEMA.names),
                KALSHI_MARKET_OBSERVATIONS: pd.DataFrame(
                    observations, columns=OBSERVATION_SCHEMA.names
                ),
            },
            raw_payload=self._capture_envelope(capture),
            raw_media_type="application/json",
            source_uri=KALSHI_API,
            completeness_evidence="Structurally accepted provider response per requested UTC day; not proof of coverage of every minute",
        )
