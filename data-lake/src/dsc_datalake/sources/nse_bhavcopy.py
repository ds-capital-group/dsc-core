"""Official NSE CM bhavcopy files, one per session, in both NSE file formats.

Legacy `cmDDMONYYYYbhav.csv.zip` files cover sessions up to 5-Jul-2024 (checked back to
3-Jan-2000). Their ISIN and TOTALTRADES columns first appear on 22-Jun-2011; 21-Jun-2011 is
the last file without them. UDiFF `BhavCopy_NSE_CM_...` files start on 5-Jul-2024 and are
used from 8-Jul-2024, the first session without a legacy file. For 5-Jul-2024, the one
session in both formats, every field matched except one `LAST`: legacy wrote `0.0` where
UDiFF left it blank. Stored rows keep the value each file published.

A 404 is only "no session" when the exchange calendar says CM was closed that day. On an
open or unknown day it is a failure, so a missing archive can never be cached as no data.

Failures use `SourceError` subclasses so range queries can report what went wrong without
parsing messages: `SessionNotFinalError` (today or later, not yet publishable),
`ArchiveMissingError` (a 404 on a day not proven closed) and `InvalidArchiveError` (a file
that is not a valid bhavcopy for the session). HTTP, auth and rate-limit failures stay plain
`SourceError`/`TemporarySourceError` from `NseHttp`.
"""

from __future__ import annotations

import csv
import hashlib
import io
import zipfile
from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from dsc_datalake.datasets.nse_bhavcopy import NSE_CM_BHAVCOPY, nse_cm_bhavcopy
from dsc_datalake.sources.nse_http import NseHttp, complete_zip
from dsc_datalake.sources.source import FetchRequest, FetchResult, Source, SourceError

INDIA = ZoneInfo("Asia/Kolkata")
UDIFF_FROM = date(2024, 7, 8)
PUBLISHED_AFTER = time(18, 30)
PUBLICATION_LAG = timedelta(hours=3)

LEGACY = {
    "symbol": "SYMBOL",
    "series": "SERIES",
    "open": "OPEN",
    "high": "HIGH",
    "low": "LOW",
    "close": "CLOSE",
    "last": "LAST",
    "prev_close": "PREVCLOSE",
    "volume": "TOTTRDQTY",
    "turnover": "TOTTRDVAL",
    "trades": "TOTALTRADES",
    "isin": "ISIN",
    "trade_date": "TIMESTAMP",
}
UDIFF = {
    "symbol": "TckrSymb",
    "series": "SctySrs",
    "open": "OpnPric",
    "high": "HghPric",
    "low": "LwPric",
    "close": "ClsPric",
    "last": "LastPric",
    "prev_close": "PrvsClsgPric",
    "volume": "TtlTradgVol",
    "turnover": "TtlTrfVal",
    "trades": "TtlNbOfTxsExctd",
    "isin": "ISIN",
    "trade_date": "TradDt",
}
OPTIONAL = {"trades", "isin", "last", "turnover"}

CalendarRow = Callable[[date], tuple[str, datetime | None]]
"""Session date -> (CM trading_status, aware close time or None)."""


class SessionNotFinalError(SourceError):
    """The session is today or later and its file can't be final yet. Nothing is stored."""


class ArchiveMissingError(SourceError):
    """NSE has no file for a day the calendar doesn't show closed. Nothing is stored."""

    def __init__(self, message: str, *, calendar_status: str):
        super().__init__(message)
        self.calendar_status = calendar_status


class InvalidArchiveError(SourceError):
    """The downloaded file is not a valid bhavcopy for the session. Nothing is stored.

    `reason` names the check that failed; `payload` and `source_uri` let the cache keep the
    refused bytes under `_rejected/`.
    """

    def __init__(
        self,
        message: str,
        *,
        reason: str | None = None,
        payload: bytes | None = None,
        source_uri: str | None = None,
    ):
        super().__init__(message)
        self.reason = reason
        self.payload = payload
        self.source_uri = source_uri


def describe(error: Exception) -> str:
    """A parse error as a reason: its message, or its type when it has none."""
    return str(error) or type(error).__name__


def bhavcopy_url(day: date) -> tuple[str, str]:
    if day >= UDIFF_FROM:
        stamp = day.strftime("%Y%m%d")
        return (
            f"https://nsearchives.nseindia.com/content/cm/BhavCopy_NSE_CM_0_0_0_{stamp}_F_0000.csv.zip",
            "udiff",
        )
    month = day.strftime("%b").upper()
    return (
        "https://nsearchives.nseindia.com/content/historical/EQUITIES/"
        f"{day.year}/{month}/cm{day:%d}{month}{day.year}bhav.csv.zip",
        "legacy",
    )


def parse_bhavcopy(raw: bytes, *, day: date, file_format: str, url: str) -> pd.DataFrame:
    """Rows of one bhavcopy zip, typed for `nse_cm_bhavcopy`. Rejects other dates and bad files."""
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            names = [n for n in archive.namelist() if n.lower().endswith(".csv")]
            if len(names) != 1:
                raise ValueError(f"expected one CSV in the zip, found {len(names)}")
            text = archive.read(names[0]).decode("utf-8-sig")
        reader = csv.DictReader(io.StringIO(text))
        mapping = UDIFF if file_format == "udiff" else LEGACY
        columns = [h.strip() for h in reader.fieldnames or [] if h and h.strip()]
        headers = set(columns)
        required = {v for k, v in mapping.items() if k not in OPTIONAL}
        # A repeated header would let csv.DictReader silently keep the last column's values.
        if len(columns) != len(headers):
            raise ValueError("repeated header")
        if not required <= headers:
            raise ValueError(f"missing columns {sorted(required - headers)}")
        rows = []
        for record in reader:
            record = {k.strip(): (v or "").strip() for k, v in record.items() if k}
            if file_format == "udiff" and record.get("Sgmt") != "CM":
                continue
            rows.append({field: record.get(column, "") for field, column in mapping.items()})
        if not rows:
            raise ValueError("no CM rows")
        frame = pd.DataFrame(rows)
        dates = pd.to_datetime(frame.pop("trade_date"), format="mixed", dayfirst=False)
        if (dates.dt.date != day).any():
            raise InvalidArchiveError(
                f"NSE bhavcopy for {day} contains other dates; rejected",
                reason="contains other dates",
                payload=raw,
                source_uri=url,
            )
        for column in ("open", "high", "low", "close", "last", "prev_close", "turnover"):
            frame[column] = _finite(frame[column])
        for column in ("volume", "trades"):
            frame[column] = _finite(frame[column]).astype("Int64")
        frame["isin"] = frame["isin"].replace("", None)
    except SourceError:
        raise
    except (zipfile.BadZipFile, UnicodeError, csv.Error, ValueError, TypeError, KeyError) as error:
        reason = describe(error)
        raise InvalidArchiveError(
            f"Invalid NSE bhavcopy for {day}: {reason}; no coverage published",
            reason=reason,
            payload=raw,
            source_uri=url,
        ) from None
    frame.insert(0, "session", day.isoformat())
    frame.insert(1, "trade_date", pd.Timestamp(day))
    frame["file_format"] = file_format
    frame["evidence_url"] = url
    frame["evidence_sha256"] = hashlib.sha256(raw).hexdigest()
    return frame.loc[:, nse_cm_bhavcopy.columns.names]


def _finite(text: pd.Series) -> pd.Series:
    """Numbers from CSV text; blank is "not published". `inf` or `nan` text raises ValueError,
    because pandas would otherwise turn them into numbers that pass every comparison check."""
    values = pd.to_numeric(text.replace("", None), errors="raise").astype(float)
    if (np.isinf(values) | (values.isna() & text.ne(""))).any():
        raise ValueError("non-finite number")
    return values


class NseBhavcopySource(Source):
    """Fill `nse_cm_bhavcopy` for one session per key, only once its file can be final."""

    name = "nse_bhavcopy"

    def __init__(
        self,
        *,
        calendar: CalendarRow,
        clock: Callable[[], datetime] | None = None,
        http: NseHttp | None = None,
    ):
        self.calendar = calendar
        self.clock = clock or (lambda: datetime.now(UTC))
        self.http = http or NseHttp()

    def settings(self) -> dict:
        return {"segment": "CM", "udiff_from": UDIFF_FROM.isoformat()}

    def fetch(self, request: FetchRequest) -> FetchResult:
        if request.datasets != (NSE_CM_BHAVCOPY,) or set(request.key) != {"session"}:
            raise ValueError("NseBhavcopySource fills nse_cm_bhavcopy one session at a time")
        day = date.fromisoformat(request.key["session"])
        now = self.clock().astimezone(INDIA)
        if day > now.date():
            raise SessionNotFinalError(f"The {day} bhavcopy is not final yet; nothing stored")
        if day == now.date():
            status, close = self.calendar(day)
            # Without a known close, an unknown or hourless session (a late special session,
            # say) could still be running at 18:30. Wait for the India day to end instead.
            if (
                now.time() < PUBLISHED_AFTER
                or (close is not None and now < close + PUBLICATION_LAG)
                or (close is None and status != "closed")
            ):
                raise SessionNotFinalError(f"The {day} bhavcopy is not final yet; nothing stored")
        url, file_format = bhavcopy_url(day)
        raw = self.http.get(
            url,
            accept="application/zip",
            what=f"bhavcopy {day}",
            missing_ok=True,
            check=complete_zip,
        )
        if raw is None:
            status, _ = self.calendar(day)
            if status != "closed":
                raise ArchiveMissingError(
                    f"No NSE bhavcopy for {day}, and the calendar says {status!r}, not closed; "
                    "a missing file is not stored as a session without trades",
                    calendar_status=status,
                )
            frame = nse_cm_bhavcopy.empty_frame().drop(columns=["fetched_at"])
            return FetchResult(
                {NSE_CM_BHAVCOPY: frame},
                source_uri=url,
                completeness_evidence=f"NSE archive has no file and the CM calendar says closed on {day}",
            )
        frame = parse_bhavcopy(raw, day=day, file_format=file_format, url=url)
        return FetchResult(
            {NSE_CM_BHAVCOPY: frame},
            raw_payload=raw,
            raw_media_type="application/zip",
            source_uri=url,
            completeness_evidence=f"Official NSE CM {file_format} bhavcopy for {day}",
        )
