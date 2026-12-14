"""NSE trading/clearing holiday masters, combined with reviewed circular evidence.

The holiday master is NSE's official, revised list of declared holidays per calendar year
(2011 onward). It cannot show weekend sessions, Muhurat timings or hour changes, and it has
listed a Saturday live session as a "holiday" (02-Mar-2024) and omitted a Muhurat weekday
(01-Nov-2024). `nse_calendar_evidence` supplies those facts from dated circulars; anything
neither source covers is "unknown", never closed.
"""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import UTC, date, datetime, timedelta
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zoneinfo import ZoneInfo

import pandas as pd

from dsc_datalake.datasets.exchange_calendar import (
    EXCHANGE_CALENDAR,
    INDIA_TIMEZONE,
    exchange_calendar,
)
from dsc_datalake.sources import nse_calendar_evidence as evidence
from dsc_datalake.sources.source import (
    FetchRequest,
    FetchResult,
    Source,
    SourceError,
    TemporarySourceError,
    retry_with_backoff,
)

HOLIDAY_MASTER = "https://www.nseindia.in/api/holiday-master"
KINDS = ("trading", "clearing")
INDIA = ZoneInfo(INDIA_TIMEZONE)
SESSION_WORDS = ("live trading", "trading session", "muhurat", "laxmi", "*")
"""Holiday-master descriptions that announce a session rather than a closure."""


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def master_url(kind: str, year: int) -> str:
    return f"{HOLIDAY_MASTER}?type={kind}&year={year}"


def parse_holiday_master(raw: bytes, *, kind: str, year: int) -> dict[str, dict[date, str]]:
    """Return {segment: {date: description}} for CM and FO.

    An empty document means NSE has no list for that year. That is unavailable coverage for
    trading (raise), and unknown settlement evidence for clearing (return {}).
    """
    try:
        document = json.loads(raw.decode("utf-8"))
        if not isinstance(document, dict):
            raise ValueError
        if not document:
            if kind == "trading":
                raise SourceError(
                    f"NSE holiday master has no {year} trading calendar; coverage unavailable"
                )
            return {}
        result: dict[str, dict[date, str]] = {}
        for segment in evidence.SEGMENTS:
            rows = document.get(segment)
            if not isinstance(rows, list):
                raise ValueError
            if kind == "trading" and not rows:
                raise SourceError(
                    f"NSE holiday master has no {year} {segment} trading calendar; "
                    "coverage unavailable"
                )
            if kind == "clearing" and not rows:
                continue  # Missing evidence, not proof of a year with no settlement holidays.
            days: dict[date, str] = {}
            for row in rows:
                day = datetime.strptime(row["tradingDate"].strip(), "%d-%b-%Y").date()
                description = str(row["description"]).strip()
                if day.year != year or day in days or not description:
                    raise ValueError
                days[day] = description
            result[segment] = days
        return result
    except (UnicodeError, ValueError, KeyError, TypeError, AttributeError):
        raise SourceError(
            f"Invalid NSE {kind} holiday master for {year}; no calendar coverage published"
        ) from None


def _moment(day: date | None) -> pd.Timestamp | None:
    """A circular dated `day` is treated as known from the start of the next India day."""
    if day is None:
        return None
    return pd.Timestamp(
        datetime.combine(day + timedelta(days=1), datetime.min.time(), INDIA)
    ).tz_convert(UTC)


def _at(day: date, clock_time) -> pd.Timestamp:
    return pd.Timestamp(datetime.combine(day, clock_time, INDIA))


def _refs(circulars) -> str:
    return "; ".join(c.ref for c in circulars)


def session_row(
    day: date,
    segment: str,
    trading: dict[str, dict[date, str]],
    clearing: dict[str, dict[date, str]],
    lineage: dict[str, dict],
) -> dict:
    """Combine one year's holiday masters with reviewed evidence for one segment and day."""
    year = day.year
    listed = trading[segment].get(day)
    weekend = day.weekday() >= 5
    in_window = evidence.reviewed(day)
    special = _SPECIAL.get((day, segment)) if in_window else None
    notice = _NOTICES.get((day, segment)) if not in_window else None
    late = _LATE.get((day, segment)) if in_window else None
    annual = _ANNUAL.get((year, segment)) if in_window else None
    opening = _OPENINGS.get((day, segment)) if in_window else None
    master = f"NSE holiday master (trading, {year})"
    row = {
        "exchange": "NSE",
        "segment": segment,
        "session_date": pd.Timestamp(day),
        "timezone": INDIA_TIMEZONE,
        "holiday_name": listed,
        "status_evidence": master,
        "status_evidence_url": lineage["trading"]["url"],
        "status_evidence_sha256": lineage["trading"]["sha256"],
        "status_available_at": None,
        "hours_basis": None,
        "hours_note": None,
        "hours_evidence": None,
        "hours_available_at": None,
        "breaks": None,
        "exceptions_reviewed": in_window,
        **dict.fromkeys(["open_local", "close_local", "open_utc", "close_utc"], pd.NaT),
    }

    def from_circular(circular, status_basis):
        row["status_basis"] = status_basis
        row["status_evidence"] = circular.ref
        row["status_evidence_url"] = circular.url
        row["status_evidence_sha256"] = circular.sha256

    def set_hours(open_, close, basis, refs, published, note=None, breaks=None):
        row["open_local"], row["close_local"] = _at(day, open_), _at(day, close)
        row["open_utc"] = row["open_local"].tz_convert(UTC)
        row["close_utc"] = row["close_local"].tz_convert(UTC)
        row.update(hours_basis=basis, hours_evidence=refs, hours_note=note, breaks=breaks)
        row["hours_available_at"] = _moment(published)

    if special is not None:
        row.update(trading_status="open", session_type=special.kind)
        if listed is not None and ("live trading" in listed.lower() or "session" in listed.lower()):
            row["holiday_name"] = None  # The master has listed live sessions as holidays.
        from_circular(special.announced, "special_circular")
        row["status_available_at"] = _moment(special.announced.published)
        set_hours(
            special.open,
            special.close,
            "special_circular",
            special.timings.ref,
            special.timings.published,
            special.name,
            special.breaks,
        )
    elif notice is not None and notice.kind != "extended_session":
        row.update(trading_status="unknown", session_type="unknown")
        from_circular(notice.circular, "exception_notice_unreviewed")
    elif listed is not None:
        if any(word in listed.lower() for word in SESSION_WORDS):
            row.update(trading_status="unknown", session_type="unknown")
            row["status_basis"] = "holiday_master_unreviewed_session"
        else:
            row.update(trading_status="closed", session_type="trading_holiday")
            row["status_basis"] = "holiday_master"
            if late is not None:
                row["status_evidence"] = f"{late.evidence.ref}; {master}"
                row["status_available_at"] = _moment(late.evidence.published)
            elif annual is not None and day in annual.days:
                row["status_evidence"] = f"{annual.circular.ref}; {master}"
                row["status_available_at"] = _moment(annual.circular.published)
    elif weekend:
        if in_window:
            row.update(trading_status="closed", session_type="weekend", status_basis="weekend_rule")
            if annual is not None:
                row["status_available_at"] = _moment(annual.circular.published)
        else:
            row.update(trading_status="unknown", session_type="unknown")
            row["status_basis"] = "weekend_unreviewed"
    elif annual is not None and day in annual.days and opening is None:
        # The annual list closed this day but today's master does not, and no circular says why.
        row.update(trading_status="unknown", session_type="unknown")
        row["status_basis"] = "conflicting_evidence"
    else:
        row.update(trading_status="open", session_type="regular", status_basis="holiday_master")
        if opening is not None:
            row["status_evidence"] = f"{opening.evidence.ref}; {master}"
            row["status_available_at"] = _moment(opening.evidence.published)
        elif annual is not None:
            row["status_available_at"] = _moment(annual.circular.published)
        rule = evidence.hours_rule(segment, day)
        if notice is not None:
            row.update(
                hours_basis="exception_notice_unreviewed", hours_evidence=notice.circular.ref
            )
        elif rule is not None:
            set_hours(
                rule.open,
                rule.close,
                "standard_rule" if in_window else "standard_rule_unreviewed",
                _refs(rule.evidence),
                max(c.published for c in rule.evidence),
                rule.note,
            )
            extra = _INSTRUMENT.get((day, segment)) if in_window else None
            if extra is not None:
                row["hours_note"] = extra.note
                row["hours_evidence"] = f"{row['hours_evidence']}; {extra.evidence.ref}"

    settled = clearing.get(segment)
    if settled is not None and day in settled:
        row["settlement_holiday"], row["settlement_holiday_name"] = True, settled[day]
    elif weekend:
        row["settlement_holiday"], row["settlement_holiday_name"] = True, "Weekend"
    else:
        row["settlement_holiday"] = False if settled is not None else None
        row["settlement_holiday_name"] = None

    # The whole row is knowable once both its status and any hours it carries were published.
    status_at, hours_at = row["status_available_at"], row["hours_available_at"]
    if pd.isna(row["open_utc"]):
        row["available_at"] = status_at
    else:
        row["available_at"] = None if status_at is None else max(status_at, hours_at)
    return row


_SPECIAL = {(s.day, s.segment): s for s in evidence.SPECIAL_SESSIONS}
_LATE = {(h.day, h.segment): h for h in evidence.LATE_HOLIDAYS}
_ANNUAL = {(a.year, a.segment): a for a in evidence.ANNUAL_LISTS}
_NOTICES = {(n.day, s): n for n in evidence.UNREVIEWED_NOTICES for s in n.segments}
_OPENINGS = {(o.day, o.segment): o for o in evidence.LATE_OPENINGS}
_INSTRUMENT = {(i.day, i.segment): i for i in evidence.INSTRUMENT_SESSIONS}


class NseExchangeCalendarSource(Source):
    """Fill `exchange_calendar` for NSE CM and FO from public holiday masters, per year."""

    name = "nse_exchange_calendar"

    def __init__(
        self, *, attempts: int = 3, first_retry_wait_seconds: float = 2, timeout: float = 30
    ):
        if attempts < 1 or timeout <= 0 or first_retry_wait_seconds < 0:
            raise ValueError("Invalid NSE request limits")
        self.attempts = attempts
        self.first_retry_wait_seconds = first_retry_wait_seconds
        self.timeout = timeout

    def settings(self) -> dict:
        return {
            "parser_version": 2,
            "segments": list(evidence.SEGMENTS),
            "evidence_version": evidence.EVIDENCE_VERSION,
            "exceptions_reviewed": [
                evidence.EXCEPTIONS_REVIEWED_FROM.isoformat(),
                evidence.EXCEPTIONS_REVIEWED_THROUGH.isoformat(),
            ],
        }

    def accepts_settings(self, stored: dict) -> bool:
        """Today's settings, or the same ones from before `parser_version` existed (0.3.0)."""
        current = self.settings()
        before_versions = {k: v for k, v in current.items() if k != "parser_version"}
        return stored == current or (current["parser_version"] == 2 and stored == before_versions)

    def accepts_older_rows(self, rows: pd.DataFrame) -> bool:
        """Parser 2 only changed how an empty CM or FO list is read. The older parser took one
        as "no holidays", so a year and segment without any holiday can't be trusted."""
        if rows.empty:
            return True
        groups = [rows["session_date"].dt.year, rows["segment"]]
        trading = rows["holiday_name"].notna()
        clearing = rows["settlement_holiday"].fillna(False).astype(bool) & rows[
            "settlement_holiday_name"
        ].ne("Weekend")
        unproven = rows["settlement_holiday"].isna()
        return bool(
            trading.groupby(groups).any().all()
            and (clearing | unproven).groupby(groups).any().all()
        )

    def _download(self, url: str) -> bytes:
        def once():
            try:
                request = Request(
                    url,
                    headers={
                        "User-Agent": "dsc-datalake/0.1 research",
                        "Accept": "application/json",
                    },
                )
                with build_opener(_NoRedirect()).open(request, timeout=self.timeout) as response:
                    return response.read()
            except HTTPError as error:
                if error.code == 429 or 500 <= error.code < 600:
                    raise TemporarySourceError(f"NSE HTTP {error.code}") from None
                raise SourceError(
                    f"NSE HTTP {error.code}; no calendar coverage published"
                ) from None
            except (URLError, OSError, HTTPException):
                raise TemporarySourceError("NSE holiday-master download failed") from None

        return retry_with_backoff(
            once,
            attempts=self.attempts,
            first_wait_seconds=self.first_retry_wait_seconds,
            description="NSE holiday master",
        )

    def fetch(self, request: FetchRequest) -> FetchResult:
        if request.datasets != (EXCHANGE_CALENDAR,) or request.key:
            raise ValueError("NseExchangeCalendarSource fills the whole exchange_calendar by date")
        files, rows = {}, []
        for year in range(request.start.year, request.end.year + 1):
            parsed, lineage = {}, {}
            for kind in KINDS:
                url = master_url(kind, year)
                raw = self._download(url)
                parsed[kind] = parse_holiday_master(raw, kind=kind, year=year)
                lineage[kind] = {"url": url, "sha256": hashlib.sha256(raw).hexdigest()}
                files[f"{kind}-{year}"] = {
                    **lineage[kind],
                    "body_base64": base64.b64encode(raw).decode("ascii"),
                }
            first = max(request.start, date(year, 1, 1))
            last = min(request.end, date(year, 12, 31))
            for offset in range((last - first).days + 1):
                day = first + timedelta(days=offset)
                for segment in evidence.SEGMENTS:
                    rows.append(
                        session_row(day, segment, parsed["trading"], parsed["clearing"], lineage)
                    )
        frame = pd.DataFrame(rows, columns=exchange_calendar.columns.names)
        return FetchResult(
            {EXCHANGE_CALENDAR: frame},
            raw_payload=json.dumps(
                {"files": files, "evidence_version": evidence.EVIDENCE_VERSION}
            ).encode(),
            raw_media_type="application/vnd.dsc.nse-holiday-master+json",
            source_uri=HOLIDAY_MASTER,
            completeness_evidence=(
                "NSE trading and clearing holiday masters for each requested year, combined with "
                f"circulars reviewed {evidence.EXCEPTIONS_REVIEWED_FROM} to "
                f"{evidence.EXCEPTIONS_REVIEWED_THROUGH}"
            ),
            published_at=None,
        )
