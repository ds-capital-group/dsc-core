"""Today's NSE corporate-action records and related announcements for one symbol.

`/api/corporates-corporateActions` returns a symbol's whole history (back to about 2005) and
announced future ex-dates in one call, under the symbol's *current* name. It answers `[]`
alike for an unknown symbol, a renamed-away symbol (TATAMOTORS after it became TMPV) and a
symbol with no actions, so an empty answer is accepted only when the security master shows
the symbol listed today. `caBroadcastDate` is always null, and the record's `isin` and
`faceVal` are not event-time values (HDFCBANK's 2023 records carry its pre-2011 ISIN with
today's face value), so neither is used for timing or identity.

`/api/corporate-announcements` supplies exchange dissemination times. Only action-related
categories are kept as rows; the whole response is archived in the receipt.
"""

from __future__ import annotations

import base64
import hashlib
import json
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from urllib.parse import quote
from zoneinfo import ZoneInfo

import pandas as pd

from dsc_datalake.datasets.corporate_actions import (
    CORPORATE_ACTION_NOTICES,
    CORPORATE_ACTION_OBSERVATION_LOG,
    CORPORATE_ACTION_OBSERVATIONS,
    GROUP,
    NOTICE_KEYWORDS,
    canonical_json,
    corporate_action_notices,
    corporate_action_observations,
    nse_date,
    nse_time,
    sha256_text,
)
from dsc_datalake.sources.nse_http import NseHttp
from dsc_datalake.sources.source import (
    FetchRequest,
    FetchResult,
    Source,
    SourceError,
    UnknownKeyError,
)

# Direct official API origin; keep redirects disabled in NseHttp. NSE retired
# betanseapi.nseindia.com in late 2026 (it no longer resolves); www.nseindia.in serves the same
# API, as it does the holiday master.
API = "https://www.nseindia.in/api"
ACTIONS_URL = API + "/corporates-corporateActions"
ANNOUNCEMENTS_URL = API + "/corporate-announcements"
INDIA = ZoneInfo("Asia/Kolkata")
NOTICE_LOOKBACK = timedelta(days=120)
"""Announcements are requested from this long before the earliest action date."""
REQUIRED = {"symbol", "series", "subject", "exDate", "recDate", "bcStartDate", "bcEndDate"}

Listing = Callable[[str], list[dict] | None]
"""Ticker -> today's security-master rows for it ([] if not listed), or None if unavailable."""


def actions_url(ticker: str, today: date) -> str:
    end = today + timedelta(days=366)
    return (
        f"{ACTIONS_URL}?index=equities&symbol={quote(ticker, safe='')}"
        f"&from_date=01-01-1990&to_date={end:%d-%m-%Y}"
    )


def announcements_url(ticker: str, start: date, end: date) -> str:
    return (
        f"{ANNOUNCEMENTS_URL}?index=equities&symbol={quote(ticker, safe='')}"
        f"&from_date={start:%d-%m-%Y}&to_date={end:%d-%m-%Y}"
    )


def _json_list(raw: bytes, what: str) -> list[dict]:
    try:
        document = json.loads(raw.decode("utf-8"))
    except (UnicodeError, ValueError):
        raise SourceError(f"NSE {what} response is not JSON; no coverage published") from None
    if not isinstance(document, list) or not all(isinstance(r, dict) for r in document):
        raise SourceError(f"NSE {what} response is not a list of records; no coverage published")
    return document


def parse_actions(
    raw: bytes, *, symbol: str, observed_at: datetime, url: str, listing: list[dict] | None
) -> pd.DataFrame:
    """Typed observation rows; exact duplicate records collapse into one with a count."""
    ticker = symbol.split(":", 1)[1]
    records = _json_list(raw, "corporate-action")
    if any(not REQUIRED <= set(r) for r in records):
        raise SourceError("NSE corporate-action records lack required fields; rejected")
    if any(str(r["symbol"]).strip().upper() != ticker for r in records):
        raise SourceError(f"NSE returned records for a symbol other than {ticker}; rejected")
    counts: dict[str, int] = {}
    unique: dict[str, dict] = {}
    for record in records:
        text = canonical_json(record)
        sha = sha256_text(text)
        counts[sha] = counts.get(sha, 0) + 1
        unique[sha] = record
    response_sha = hashlib.sha256(raw).hexdigest()
    day = observed_at.astimezone(INDIA).date()
    rows = []
    for sha, record in unique.items():
        series = str(record["series"]).strip() or None
        served = [r for r in (listing or []) if r["series"] == series]
        identity = served[0] if len(served) == 1 else {}
        isin = str(record.get("isin") or "").strip()
        rows.append(
            {
                "symbol": symbol,
                "observation_date": pd.Timestamp(day),
                "record_sha256": sha,
                "reported_symbol": str(record["symbol"]).strip(),
                "series": series,
                "reported_isin": isin if isin and isin != "-" else None,
                "company_name": record.get("comp"),
                "face_value": None
                if record.get("faceVal") in (None, "-")
                else str(record["faceVal"]),
                "subject": " ".join(str(record["subject"]).split()),
                "ex_date": nse_date(record["exDate"]),
                "record_date": nse_date(record["recDate"]),
                "book_closure_start": nse_date(record["bcStartDate"]),
                "book_closure_end": nse_date(record["bcEndDate"]),
                "no_delivery_start": nse_date(record.get("ndStartDate")),
                "no_delivery_end": nse_date(record.get("ndEndDate")),
                "broadcast_raw": record.get("caBroadcastDate"),
                "duplicate_count": counts[sha],
                "served_isin": identity.get("isin"),
                "served_instrument_id": identity.get("instrument_id"),
                "served_listing_id": identity.get("listing_id"),
                "observed_at": pd.Timestamp(observed_at).tz_convert(UTC),
                "source_url": url,
                "response_sha256": response_sha,
                "raw_record": canonical_json(record),
            }
        )
    frame = pd.DataFrame(rows, columns=corporate_action_observations.columns.names)
    for column in ("ex_date", "record_date", "book_closure_start", "book_closure_end"):
        frame[column] = pd.to_datetime(frame[column])
    for column in ("no_delivery_start", "no_delivery_end"):
        frame[column] = pd.to_datetime(frame[column])
    return frame


def parse_notices(raw: bytes, *, symbol: str, observed_at: datetime, url: str) -> pd.DataFrame:
    """Action-related announcements, with UTC times and how exact each time is."""
    records = _json_list(raw, "announcement")
    response_sha = hashlib.sha256(raw).hexdigest()
    day = observed_at.astimezone(INDIA).date()
    rows = []
    seen = set()
    for record in records:
        if "desc" not in record or "an_dt" not in record:
            raise SourceError("NSE announcement records lack required fields; rejected")
        category = " ".join(str(record["desc"]).split())
        if not any(word in category.lower() for word in NOTICE_KEYWORDS):
            continue
        text = canonical_json(record)
        sha = sha256_text(text)
        if sha in seen:
            continue
        seen.add(sha)
        disseminated, basis = nse_time(record.get("exchdisstime"))
        if disseminated is not None and basis == "exact":
            moment, basis = disseminated, "exchange_dissemination"
        else:
            moment, basis = nse_time(record.get("an_dt"))
            basis = "exchange_announcement_time" if basis == "exact" else basis
        rows.append(
            {
                "symbol": symbol,
                "observation_date": pd.Timestamp(day),
                "notice_sha256": sha,
                "seq_id": None if record.get("seq_id") is None else str(record["seq_id"]),
                "category": category,
                "text": " ".join(str(record.get("attchmntText") or "").split()),
                "attachment_url": record.get("attchmntFile") or None,
                "announced_raw": record.get("an_dt"),
                "disseminated_raw": record.get("exchdisstime"),
                "announced_at": moment,
                "time_basis": basis,
                "reported_isin": record.get("sm_isin") or None,
                "company_name": record.get("sm_name") or None,
                "observed_at": pd.Timestamp(observed_at).tz_convert(UTC),
                "source_url": url,
                "response_sha256": response_sha,
                "raw_notice": text,
            }
        )
    frame = pd.DataFrame(rows, columns=corporate_action_notices.columns.names)
    frame["announced_at"] = pd.to_datetime(frame["announced_at"], utc=True)
    return frame


class NseCorporateActionSource(Source):
    """Observe today's NSE corporate-action records and notices for one symbol."""

    name = "nse_corporate_actions"

    def __init__(
        self,
        *,
        listing: Listing,
        clock: Callable[[], datetime] | None = None,
        http: NseHttp | None = None,
    ):
        self.listing = listing
        self.clock = clock or (lambda: datetime.now(UTC))
        self.http = http or NseHttp()

    def settings(self) -> dict:
        return {
            "provider": "nse",
            "query_axis": "symbol_full_history_observation",
            "notice_lookback_days": NOTICE_LOOKBACK.days,
        }

    def _now(self) -> datetime:
        moment = self.clock()
        if moment.tzinfo is None or moment.utcoffset() is None:
            raise ValueError("The NSE source clock must return a timezone-aware datetime")
        return moment.astimezone(UTC)

    def fetch(self, request: FetchRequest) -> FetchResult:
        if set(request.datasets) != set(GROUP):
            raise ValueError(
                "NseCorporateActionSource fills observations, notices and log together"
            )
        today = self._now().astimezone(INDIA).date()
        if request.start != today or request.end != today:
            raise SourceError(
                "NSE serves only today's corporate-action view; a past observation day cannot "
                "be fetched or backfilled. Read stored observations instead."
            )
        symbol = request.key["symbol"]
        ticker = symbol.split(":", 1)[1]
        url = actions_url(ticker, today)
        raw_actions = self.http.get(url, accept="application/json", what="corporate actions")
        records = _json_list(raw_actions, "corporate-action")
        listing = self.listing(ticker)
        if not records:
            if listing is None:
                raise SourceError(
                    f"NSE returned no actions for {ticker} and the security master is "
                    "unavailable to prove it is listed; no coverage published"
                )
            if not listing:
                raise UnknownKeyError(
                    f"{ticker} is not in today's NSE equity list and NSE returned no actions. "
                    "NSE serves history under the current symbol only (a renamed stock's "
                    "actions live under its new symbol); no coverage published"
                )
        files = {
            "actions": {
                "url": url,
                "sha256": hashlib.sha256(raw_actions).hexdigest(),
                "body_base64": base64.b64encode(raw_actions).decode("ascii"),
            }
        }
        observed_at = self._now()
        actions = parse_actions(
            raw_actions, symbol=symbol, observed_at=observed_at, url=url, listing=listing
        )
        notices = corporate_action_notices.empty_frame().drop(columns=["fetched_at"])
        if not actions.empty:
            dates = pd.concat(
                [actions[c] for c in ("ex_date", "record_date", "book_closure_start")]
            ).dropna()
            first = (dates.min().date() if not dates.empty else today) - NOTICE_LOOKBACK
            notice_url = announcements_url(ticker, max(first, date(2000, 1, 1)), today)
            raw_notices = self.http.get(notice_url, accept="application/json", what="announcements")
            files["announcements"] = {
                "url": notice_url,
                "sha256": hashlib.sha256(raw_notices).hexdigest(),
                "body_base64": base64.b64encode(raw_notices).decode("ascii"),
            }
            notices = parse_notices(
                raw_notices, symbol=symbol, observed_at=observed_at, url=notice_url
            )
        if observed_at.astimezone(INDIA).date() != today:
            raise SourceError("Observation day changed while downloading NSE evidence; retry")
        evidence = (
            f"NSE corporate-action records for {ticker} observed {observed_at.isoformat()}"
            if records
            else f"NSE returned no records and {ticker} is in today's NSE equity list"
        )
        # The observation log's unique timestamp guards the whole fetched-together bundle.
        # Include the hash even if every announcement was filtered out of the parsed table.
        log_evidence = evidence
        if "announcements" in files:
            log_evidence += f"; announcement response SHA-256 {files['announcements']['sha256']}"
        log = pd.DataFrame(
            [
                {
                    "symbol": symbol,
                    "observation_date": pd.Timestamp(today),
                    "observed_at": pd.Timestamp(observed_at).tz_convert(UTC),
                    "record_count": len(records),
                    "notice_count": len(notices),
                    "source_url": url,
                    "response_sha256": files["actions"]["sha256"],
                    "completeness_evidence": log_evidence,
                }
            ]
        )
        return FetchResult(
            {
                CORPORATE_ACTION_OBSERVATIONS: actions,
                CORPORATE_ACTION_NOTICES: notices,
                CORPORATE_ACTION_OBSERVATION_LOG: log,
            },
            raw_payload=json.dumps(
                {"files": files, "observed_at": observed_at.isoformat()}
            ).encode(),
            raw_media_type="application/vnd.dsc.nse-corporate-actions+json",
            source_uri=ACTIONS_URL,
            completeness_evidence=evidence,
            published_at=None,
        )
