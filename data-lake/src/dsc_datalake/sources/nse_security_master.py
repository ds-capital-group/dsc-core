"""Public NSE equity-list observations, with raw symbol/name-change evidence.

The mutable current list cannot answer missing historical dates. It must never be
substituted for an old security master, inferred listing universe or old alias mapping.
"""

from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zoneinfo import ZoneInfo

import pandas as pd

from dsc_datalake.datasets.security_master import (
    SECURITY_MASTER,
    clean_isin,
    listing_id,
    security_id,
    security_master,
)
from dsc_datalake.datasets.symbol_lineage import (
    NSE_SYMBOL_CHANGES,
    SYMBOL_CHANGES_URL,
    parse_symbol_changes,
)
from dsc_datalake.sources.source import (
    FetchRequest,
    FetchResult,
    Source,
    SourceError,
    TemporarySourceError,
    retry_with_backoff,
)

NSE_FILES = {
    "equities": "https://nsearchives.nseindia.com/content/equities/EQUITY_L.csv",
    "symbol_changes": "https://nsearchives.nseindia.com/content/equities/symbolchange.csv",
    "name_changes": "https://nsearchives.nseindia.com/content/equities/namechange.csv",
}
REQUIRED = {
    "equities": {"SYMBOL", "NAME OF COMPANY", "SERIES", "DATE OF LISTING", "ISIN NUMBER"},
    "symbol_changes": {"NAME OF THE COMPANY", "OLD SYMBOL", "NEW SYMBOL", "EFFECTIVE DATE"},
    "name_changes": {
        "SYMBOL",
        "OLD NAME OF THE COMPANY",
        "NEW NAME OF THE COMPANY",
        "EFFECTIVE DATE",
    },
}
INDIA = ZoneInfo("Asia/Kolkata")


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def read_csv(raw: bytes, kind: str) -> pd.DataFrame:
    """Normalize header whitespace and reject missing fields, HTML and truncated rows."""
    try:
        reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig")), strict=True)
        headers = [h.strip() for h in reader.fieldnames or []]
        if len(headers) != len(set(headers)) or not REQUIRED[kind] <= set(headers):
            raise ValueError
        rows = []
        for row in reader:
            if None in row or any(v is None for v in row.values()):
                raise ValueError
            rows.append({k.strip(): v.strip() for k, v in row.items()})
        if not rows:
            raise ValueError
        return pd.DataFrame(rows)
    except (UnicodeError, csv.Error, ValueError):
        raise SourceError(
            f"Invalid or empty NSE {kind} CSV; no identity coverage published"
        ) from None


def parse_equities(raw: bytes, *, observed_at: datetime) -> pd.DataFrame:
    if observed_at.tzinfo is None or observed_at.utcoffset() is None:
        raise ValueError("observed_at must be timezone-aware")
    rows = read_csv(raw, "equities")
    try:
        isin = rows["ISIN NUMBER"].map(clean_isin)
        instruments = isin.map(security_id)
        observed_day = observed_at.astimezone(INDIA).date()
        listed = pd.to_datetime(rows["DATE OF LISTING"], format="%d-%b-%Y", errors="raise")
        frame = pd.DataFrame(
            {
                "observation_date": observed_day,
                "instrument_id": instruments,
                "listing_id": instruments.map(lambda identifier: listing_id(identifier, "NSE")),
                "issuer_id": None,
                "exchange": "NSE",
                "currency": "INR",
                "symbol": rows["SYMBOL"],
                "series": rows["SERIES"],
                "isin": isin,
                "company_name": rows["NAME OF COMPANY"],
                "listing_date": listed,
                "delisting_date": pd.NaT,
                "valid_from": observed_day,
                "valid_to": observed_day + timedelta(days=1),
                "available_at": pd.Timestamp(observed_at).tz_convert("UTC"),
                "validity_basis": "observed_day",
                "evidence_url": NSE_FILES["equities"],
                "evidence_sha256": hashlib.sha256(raw).hexdigest(),
            }
        )
        return frame.loc[:, security_master.columns.names]
    except (ValueError, TypeError):
        raise SourceError("Invalid NSE equity identity values; no coverage published") from None


class NseSecurityMasterSource(Source):
    """Fetch current NSE mainboard equity evidence for today's observation date only."""

    name = "nse_security_master"

    def __init__(
        self,
        *,
        clock: Callable[[], datetime] | None = None,
        attempts: int = 3,
        first_retry_wait_seconds: float = 2,
        timeout: float = 30,
    ):
        self.clock = clock or (lambda: datetime.now(UTC))
        if attempts < 1 or timeout <= 0 or first_retry_wait_seconds < 0:
            raise ValueError("Invalid NSE request limits")
        self.attempts = attempts
        self.first_retry_wait_seconds = first_retry_wait_seconds
        self.timeout = timeout

    def settings(self) -> dict:
        return {
            "universe": "nse_mainboard_equities",
            "identity_basis": "isin",
            "historical_alias_inference": False,
        }

    def _download(self, url: str) -> bytes:
        def once():
            try:
                request = Request(url, headers={"User-Agent": "dsc-datalake/0.1 research"})
                with build_opener(_NoRedirect()).open(request, timeout=self.timeout) as response:
                    return response.read()
            except HTTPError as error:
                if error.code == 429 or 500 <= error.code < 600:
                    raise TemporarySourceError(f"NSE HTTP {error.code}") from None
                raise SourceError(
                    f"NSE HTTP {error.code}; no identity coverage published"
                ) from None
            except (URLError, OSError, HTTPException):
                raise TemporarySourceError("NSE security-file download failed") from None

        return retry_with_backoff(
            once,
            attempts=self.attempts,
            first_wait_seconds=self.first_retry_wait_seconds,
            description="NSE security evidence",
        )

    def _now(self) -> datetime:
        moment = self.clock()
        if not isinstance(moment, datetime) or moment.tzinfo is None or moment.utcoffset() is None:
            raise ValueError("The NSE source clock must return a timezone-aware datetime")
        return moment.astimezone(UTC)

    def fetch(self, request: FetchRequest) -> FetchResult:
        if request.datasets != (SECURITY_MASTER,) or request.key:
            raise ValueError(
                "NseSecurityMasterSource fills the whole security_master per observation date"
            )
        today = self._now().astimezone(INDIA).date()
        if request.start != today or request.end != today:
            raise SourceError(
                "NSE current security list cannot establish missing historical identity coverage. "
                "Use an already cached observation or a verified dated archive; never backfill today's list."
            )
        files = {}
        for kind, url in NSE_FILES.items():
            raw = self._download(url)
            parsed = read_csv(raw, kind)
            files[kind] = {
                "url": url,
                "sha256": hashlib.sha256(raw).hexdigest(),
                "body_base64": base64.b64encode(raw).decode("ascii"),
                "rows": len(parsed),
            }
        observed_at = self._now()
        if observed_at.astimezone(INDIA).date() != today:
            raise SourceError("Observation day changed while downloading NSE evidence; retry")
        raw_equities = base64.b64decode(files["equities"]["body_base64"])
        frame = parse_equities(raw_equities, observed_at=observed_at)
        return FetchResult(
            {SECURITY_MASTER: frame},
            raw_payload=json.dumps(
                {
                    "files": files,
                    "unresolved_evidence": ["symbol_changes", "name_changes"],
                    "observed_at": observed_at.isoformat(),
                }
            ).encode(),
            raw_media_type="application/vnd.dsc.nse-security-evidence+json",
            source_uri=NSE_FILES["equities"],
            completeness_evidence=None,
            published_at=None,
        )


class NseSymbolChangeSource(NseSecurityMasterSource):
    """Observe NSE's cumulative symbol-change list, for today's observation date only.

    The security master downloads the same file but keeps it only in its receipt, and receipts
    keep two payload versions, so they can't answer "which list did this pin follow". Adding a
    dataset to the security-master group would change its group and orphan stored observations,
    so this is its own small daily download.
    """

    name = "nse_symbol_changes"

    def settings(self) -> dict:
        return {"file": "symbolchange.csv", "identity_basis": "none_reported"}

    def fetch(self, request: FetchRequest) -> FetchResult:
        if request.datasets != (NSE_SYMBOL_CHANGES,) or request.key:
            raise ValueError("NseSymbolChangeSource fills the whole list per observation date")
        today = self._now().astimezone(INDIA).date()
        if request.start != today or request.end != today:
            raise SourceError(
                "NSE's current symbol-change list can't be observed for a past day; read a "
                "stored observation instead"
            )
        raw = self._download(SYMBOL_CHANGES_URL)
        rows = read_csv(raw, "symbol_changes")
        observed_at = self._now()
        if observed_at.astimezone(INDIA).date() != today:
            raise SourceError("Observation day changed while downloading NSE evidence; retry")
        try:
            frame = parse_symbol_changes(rows, raw=raw, observed_at=observed_at)
        except (ValueError, TypeError):
            raise SourceError("Invalid NSE symbol-change dates; no coverage published") from None
        return FetchResult(
            {NSE_SYMBOL_CHANGES: frame},
            raw_payload=raw,
            raw_media_type="text/csv",
            source_uri=SYMBOL_CHANGES_URL,
            completeness_evidence=f"NSE symbolchange.csv: {len(frame)} distinct renames",
            published_at=None,
        )
