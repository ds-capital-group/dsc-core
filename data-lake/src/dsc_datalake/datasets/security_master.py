"""Equity identity evidence, separate from prices and current ticker convenience keys."""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from datetime import date, datetime, time

import pandas as pd
import pyarrow as pa

from dsc_datalake.checks import Problem
from dsc_datalake.dataset import CacheMode, Dataset
from dsc_datalake.date_ranges import to_date

SECURITY_MASTER = "security_master"
# Fixed namespaces make IDs reproducible across machines; never derive issuer IDs from names.
NAMESPACE = uuid.UUID("fe60d975-b61d-4a40-9b59-faa6a27c8815")
ISIN = re.compile(r"^[A-Z]{2}[A-Z0-9]{9}[0-9]$")


class UnknownIdentityError(LookupError):
    """No evidence proves an identity for this identifier/date/knowledge selection."""


class AmbiguousIdentityError(LookupError):
    """Several identities or trading series match; refusing to choose one silently."""


def clean_isin(value: str) -> str:
    value = str(value).strip().upper()
    if not ISIN.fullmatch(value):
        raise ValueError(f"Invalid ISIN {value!r}")
    digits = "".join(str(ord(c) - 55) if c.isalpha() else c for c in value)
    total = 0
    for index, digit in enumerate(reversed(digits)):
        number = int(digit) * (2 if index % 2 else 1)
        total += number // 10 + number % 10
    if total % 10:
        raise ValueError(f"Invalid ISIN checksum for {value!r}")
    return value


def security_id(isin: str) -> str:
    """ISIN-scoped security identity; a changed ISIN needs explicit relationship evidence."""
    return "sec_" + uuid.uuid5(NAMESPACE, "isin:" + clean_isin(isin)).hex


def listing_id(instrument_id: str, exchange: str) -> str:
    return "lst_" + uuid.uuid5(NAMESPACE, f"listing:{exchange.strip().upper()}:{instrument_id}").hex


@dataclass(frozen=True)
class SecurityIdentity:
    instrument_id: str
    listing_id: str
    issuer_id: str | None
    exchange: str
    symbol: str
    series: str
    isin: str
    company_name: str
    currency: str
    validity_basis: str
    evidence_url: str
    evidence_sha256: str


def check_security_master(frame: pd.DataFrame) -> list[Problem]:
    """Check identity consistency without inventing issuer or delisting relationships."""
    if frame.empty:
        return []
    required = [
        "instrument_id",
        "listing_id",
        "exchange",
        "currency",
        "symbol",
        "series",
        "isin",
        "company_name",
        "valid_from",
        "valid_to",
        "available_at",
        "validity_basis",
        "evidence_url",
        "evidence_sha256",
    ]
    bad = frame[required].isna().any(axis=1)
    for column in [c for c in required if c not in ("valid_from", "valid_to", "available_at")]:
        bad |= frame[column].astype("string").str.strip().eq("").fillna(True)
    for index, row in frame.iterrows():
        try:
            expected = security_id(row["isin"])
            bad.loc[index] |= row["instrument_id"] != expected
            bad.loc[index] |= row["listing_id"] != listing_id(expected, row["exchange"])
        except (ValueError, TypeError):
            bad.loc[index] = True
    bad |= frame["valid_from"] >= frame["valid_to"]
    bad |= ~frame["validity_basis"].isin(["observed_day", "verified_interval"])
    bad |= ~frame["evidence_sha256"].astype("string").str.fullmatch(r"[0-9a-f]{64}").fillna(False)
    known_delisting = frame["delisting_date"].notna()
    bad |= known_delisting & (frame["delisting_date"] < frame["listing_date"])
    observed = frame["validity_basis"] == "observed_day"
    bad |= observed & (
        frame["valid_from"].ne(frame["observation_date"])
        | frame["valid_to"].ne(frame["observation_date"] + pd.Timedelta(days=1))
    )
    duplicate_alias = frame.duplicated(
        ["observation_date", "exchange", "symbol", "series"], keep=False
    )
    bad |= duplicate_alias
    return (
        [Problem("invalid or ambiguous equity identity evidence", True, frame[bad])]
        if bad.any()
        else []
    )


security_master = Dataset(
    name=SECURITY_MASTER,
    description="Dated equity identity evidence; current NSE lists do not prove historical aliases.",
    columns=pa.schema(
        [
            ("observation_date", pa.date32()),
            ("instrument_id", pa.string()),
            ("listing_id", pa.string()),
            ("issuer_id", pa.string()),
            ("exchange", pa.string()),
            ("currency", pa.string()),
            ("symbol", pa.string()),
            ("series", pa.string()),
            ("isin", pa.string()),
            ("company_name", pa.string()),
            ("listing_date", pa.date32()),
            ("delisting_date", pa.date32()),
            ("valid_from", pa.date32()),
            ("valid_to", pa.date32()),
            ("available_at", pa.timestamp("us", tz="UTC")),
            ("validity_basis", pa.string()),
            ("evidence_url", pa.string()),
            ("evidence_sha256", pa.string()),
        ]
    ),
    key_columns=[],
    unique_columns=["observation_date", "exchange", "symbol", "series", "isin"],
    cache_mode=CacheMode.DATE_RANGE,
    date_column="observation_date",
    # Reference observations can be fetched during the day; this does not finalize price bars.
    day_complete_at=time(0),
    checks=[check_security_master],
)


def resolve_security(
    frame: pd.DataFrame,
    identifier: str,
    on: str | date,
    *,
    exchange: str = "NSE",
    series: str | None = None,
    known_at: str | datetime | None = None,
) -> SecurityIdentity:
    """Resolve only supported alias intervals, optionally restricted by known evidence time.

    This accepts a master table with verified intervals as well as observed-day evidence.
    It never picks the newest ticker, guesses issuer IDs, or silently resolves ambiguity.
    """
    day = pd.Timestamp(to_date(on))
    identifier = str(identifier).strip().upper()
    exchange = exchange.strip().upper()
    if ":" in identifier:
        venue, identifier = identifier.split(":", 1)
        if venue != exchange:
            raise ValueError("Identifier prefix and exchange disagree")
    if not identifier or not exchange:
        raise ValueError("An identifier and exchange are required")
    if frame.empty:
        raise UnknownIdentityError(
            f"No identity evidence for {exchange}:{identifier} on {day.date()}"
        )
    rows = frame.loc[
        (frame["exchange"] == exchange)
        & ((frame["symbol"] == identifier) | (frame["isin"] == identifier))
        & (pd.to_datetime(frame["valid_from"]) <= day)
        & (day < pd.to_datetime(frame["valid_to"]))
    ]
    if series is not None:
        rows = rows.loc[rows["series"] == series.strip().upper()]
    if known_at is not None:
        moment = pd.Timestamp(known_at)
        if moment.tzinfo is None:
            raise ValueError("known_at must be timezone-aware")
        rows = rows.loc[pd.to_datetime(rows["available_at"], utc=True) <= moment]
    rows = rows.loc[
        (rows["listing_date"].isna() | (pd.to_datetime(rows["listing_date"]) <= day))
        & (rows["delisting_date"].isna() | (day < pd.to_datetime(rows["delisting_date"])))
    ]
    # Duplicate observations of an identical identity do not create a new identity. Differing
    # identities, series or evidence intervals are never resolved by sorting to the newest.
    identity_columns = list(SecurityIdentity.__dataclass_fields__)
    candidates = rows[identity_columns].drop_duplicates()
    if candidates.empty:
        raise UnknownIdentityError(
            f"No proven identity for {exchange}:{identifier} on {day.date()}"
        )
    if len(candidates) != 1:
        raise AmbiguousIdentityError(
            f"Ambiguous identity for {exchange}:{identifier} on {day.date()}; specify series or reconcile evidence"
        )
    values = candidates.iloc[0].to_dict()
    values["issuer_id"] = None if pd.isna(values["issuer_id"]) else values["issuer_id"]
    return SecurityIdentity(**values)
