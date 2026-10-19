"""Official NSE CM bhavcopy files, one per session, in both NSE file formats.

Legacy `cmDDMONYYYYbhav.csv.zip` files cover sessions up to 5-Jul-2024 (checked back to
3-Jan-2000; ISINs appear only in later years). UDiFF `BhavCopy_NSE_CM_...` files start on
5-Jul-2024 and are used from 8-Jul-2024, the first session without a legacy file.

A 404 is only "no session" when the exchange calendar says CM was closed that day. On an
open or unknown day it is a failure, so a missing archive can never be cached as no data.
"""

from __future__ import annotations

import csv
import hashlib
import io
import zipfile
from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pandas as pd

from dsc_datalake.datasets.nse_bhavcopy import NSE_CM_BHAVCOPY, nse_cm_bhavcopy
from dsc_datalake.sources.nse_http import NseHttp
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
                raise ValueError
            text = archive.read(names[0]).decode("utf-8-sig")
        reader = csv.DictReader(io.StringIO(text))
        mapping = UDIFF if file_format == "udiff" else LEGACY
        headers = {h.strip() for h in reader.fieldnames or [] if h}
        required = {v for k, v in mapping.items() if k not in OPTIONAL}
        if not required <= headers:
            raise ValueError
        rows = []
        for record in reader:
            record = {k.strip(): (v or "").strip() for k, v in record.items() if k}
            if file_format == "udiff" and record.get("Sgmt") != "CM":
                continue
            rows.append({field: record.get(column, "") for field, column in mapping.items()})
        if not rows:
            raise ValueError
        frame = pd.DataFrame(rows)
        dates = pd.to_datetime(frame.pop("trade_date"), format="mixed", dayfirst=False)
        if (dates.dt.date != day).any():
            raise SourceError(f"NSE bhavcopy for {day} contains other dates; rejected")
        for column in ("open", "high", "low", "close", "last", "prev_close", "turnover"):
            frame[column] = pd.to_numeric(frame[column].replace("", None), errors="raise")
        for column in ("volume", "trades"):
            frame[column] = pd.to_numeric(frame[column].replace("", None), errors="raise").astype(
                "Int64"
            )
        frame["isin"] = frame["isin"].replace("", None)
    except SourceError:
        raise
    except (zipfile.BadZipFile, UnicodeError, csv.Error, ValueError, TypeError, KeyError):
        raise SourceError(f"Invalid NSE bhavcopy for {day}; no coverage published") from None
    frame.insert(0, "session", day.isoformat())
    frame.insert(1, "trade_date", pd.Timestamp(day))
    frame["file_format"] = file_format
    frame["evidence_url"] = url
    frame["evidence_sha256"] = hashlib.sha256(raw).hexdigest()
    return frame.loc[:, nse_cm_bhavcopy.columns.names]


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
            raise SourceError(f"The {day} bhavcopy is not final yet; nothing stored")
        if day == now.date():
            _, close = self.calendar(day)
            if now.time() < PUBLISHED_AFTER or (
                close is not None and now < close + PUBLICATION_LAG
            ):
                raise SourceError(f"The {day} bhavcopy is not final yet; nothing stored")
        url, file_format = bhavcopy_url(day)
        raw = self.http.get(url, accept="application/zip", what=f"bhavcopy {day}", missing_ok=True)
        if raw is None:
            status, _ = self.calendar(day)
            if status != "closed":
                raise SourceError(
                    f"No NSE bhavcopy for {day}, and the calendar says {status!r}, not closed; "
                    "a missing file is not stored as a session without trades"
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
