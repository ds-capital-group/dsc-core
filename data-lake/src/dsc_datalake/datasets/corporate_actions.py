"""An auditable corporate-action ledger built from dated NSE observations.

Three stored datasets, fetched together, hold raw evidence per symbol and observation day:

- `corporate_action_observations`: NSE's corporate-action records for one symbol, exactly as
  served on that day (subject text, ex/record/book-closure dates, reported ISIN).
- `corporate_action_notices`: the same symbol's record-date and action-related announcements,
  with NSE's dissemination timestamps and attachment links.
- `corporate_action_observation_log`: one row per observation, even when NSE listed nothing.
  Without it an empty answer leaves no row, so it could neither withdraw earlier actions nor
  prove that the symbol was observed.

The ledger is derived on read by `build_ledger`, stamped with `PARSER_VERSION`. Storing raw
records instead of parsed terms matters: NSE serves only today's view, so a past observation
can never be fetched again, and a parser fix must not need data that no longer exists.

Each action keeps its own revisions (corrections) and withdrawal time. These are event facts
inside the current dataset revision, separate from the lake's current-plus-previous revisions.
Unknown fields stay null. Rights, demergers, mergers and other capital events stay unresolved
unless the caller supplies reviewed terms; nothing here invents a factor for them.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta

import pandas as pd
import pyarrow as pa

from dsc_datalake.checks import Problem
from dsc_datalake.dataset import CacheMode, Dataset
from dsc_datalake.datasets.indian_stocks import INDIA_TIMEZONE, clean_symbol

CORPORATE_ACTION_OBSERVATIONS = "corporate_action_observations"
CORPORATE_ACTION_NOTICES = "corporate_action_notices"
CORPORATE_ACTION_OBSERVATION_LOG = "corporate_action_observation_log"
GROUP = [CORPORATE_ACTION_OBSERVATIONS, CORPORATE_ACTION_NOTICES, CORPORATE_ACTION_OBSERVATION_LOG]
PARSER_VERSION = "nse-subject-1"
"""Version of the subject parser and ledger rules. Changing either changes derived rows only."""

NAMESPACE = uuid.UUID("0b8d0c52-5a7e-4c0b-9b3c-6d1f3f1e2a30")
HEX64 = r"[0-9a-f]{64}"

DERIVATIVES_NOTE = (
    "Equity factors are never applied to NSE futures or options. F&O contract adjustments "
    "are announced in separate NSE F&O circulars, which this ledger does not ingest."
)

NOTICE_KEYWORDS = (
    "record date",
    "book closure",
    "dividend",
    "bonus",
    "rights",
    "split",
    "sub-division",
    "demerger",
    "scheme",
    "amalgamation",
    "merger",
    "buyback",
    "buy back",
    "capital reduction",
    "delist",
    "consolidat",
)
"""Announcement categories (lowercase substrings) kept as rows; the full feed stays in receipts."""

AVAILABILITY_CATEGORIES = {
    "record date": "record_date_notice",
    "book closure": "book_closure_notice",
}
"""Notices whose dissemination time can bound when an action was public."""

FAMILY_WORDS = {
    "cash_dividend": ("dividend",),
    "bonus": ("bonus",),
    "split": ("split", "sub-division", "subdivision", "sub division"),
    "consolidation": ("consolidat",),
    "rights": ("rights",),
    "demerger": ("demerger", "arrangement", "scheme"),
    "merger": ("amalgamation", "merger", "arrangement", "scheme"),
    "capital_reduction": ("reduction",),
    "buyback": ("buyback", "buy back", "buy-back"),
    "delisting": ("delist",),
}

SHARE_EVENTS = ("split", "bonus", "consolidation")
CAPITAL_EVENTS = ("rights", "demerger", "merger", "capital_reduction", "delisting")


def _timestamp_column(name: str) -> pa.Field:
    return pa.field(name, pa.timestamp("us", tz="UTC"))


corporate_action_observations_columns = pa.schema(
    [
        ("symbol", pa.string()),
        ("observation_date", pa.date32()),
        ("record_sha256", pa.string()),
        ("reported_symbol", pa.string()),
        ("series", pa.string()),
        ("reported_isin", pa.string()),
        ("company_name", pa.string()),
        ("face_value", pa.string()),
        ("subject", pa.string()),
        ("ex_date", pa.date32()),
        ("record_date", pa.date32()),
        ("book_closure_start", pa.date32()),
        ("book_closure_end", pa.date32()),
        ("no_delivery_start", pa.date32()),
        ("no_delivery_end", pa.date32()),
        ("broadcast_raw", pa.string()),
        ("duplicate_count", pa.int64()),
        ("served_isin", pa.string()),
        ("served_instrument_id", pa.string()),
        ("served_listing_id", pa.string()),
        _timestamp_column("observed_at"),
        ("source_url", pa.string()),
        ("response_sha256", pa.string()),
        ("raw_record", pa.string()),
    ]
)

corporate_action_notices_columns = pa.schema(
    [
        ("symbol", pa.string()),
        ("observation_date", pa.date32()),
        ("notice_sha256", pa.string()),
        ("seq_id", pa.string()),
        ("category", pa.string()),
        ("text", pa.string()),
        ("attachment_url", pa.string()),
        ("announced_raw", pa.string()),
        ("disseminated_raw", pa.string()),
        _timestamp_column("announced_at"),
        ("time_basis", pa.string()),
        ("reported_isin", pa.string()),
        ("company_name", pa.string()),
        _timestamp_column("observed_at"),
        ("source_url", pa.string()),
        ("response_sha256", pa.string()),
        ("raw_notice", pa.string()),
    ]
)


corporate_action_observation_log_columns = pa.schema(
    [
        ("symbol", pa.string()),
        ("observation_date", pa.date32()),
        _timestamp_column("observed_at"),
        ("record_count", pa.int64()),
        ("notice_count", pa.int64()),
        ("source_url", pa.string()),
        ("response_sha256", pa.string()),
        ("completeness_evidence", pa.string()),
    ]
)


def clean_nse_key(key: dict[str, str]) -> dict[str, str]:
    """Only NSE equity symbols: the NSE corporate-action feed does not cover BSE listings."""
    symbol = clean_symbol(key["symbol"])
    if not symbol.startswith("NSE:"):
        raise ValueError(
            f"{symbol} is not an NSE symbol; the NSE corporate-action feed is NSE-only"
        )
    return {"symbol": symbol}


def _bad_text(frame: pd.DataFrame, column: str) -> pd.Series:
    return frame[column].astype("string").str.strip().eq("").fillna(True)


def check_observations(frame: pd.DataFrame) -> list[Problem]:
    """Reject rows without lineage, a parseable subject or a positive duplicate count."""
    if frame.empty:
        return []
    bad = frame["observed_at"].isna() | ~(frame["duplicate_count"] >= 1)
    for column in ("subject", "source_url", "raw_record"):
        bad |= _bad_text(frame, column)
    for column in ("record_sha256", "response_sha256"):
        bad |= ~frame[column].astype("string").str.fullmatch(HEX64).fillna(False)
    return [Problem("invalid corporate-action evidence", True, frame[bad])] if bad.any() else []


def check_notices(frame: pd.DataFrame) -> list[Problem]:
    """Reject notices without a category, hash or time basis."""
    if frame.empty:
        return []
    bad = frame["observed_at"].isna()
    for column in ("category", "time_basis", "raw_notice"):
        bad |= _bad_text(frame, column)
    for column in ("notice_sha256", "response_sha256"):
        bad |= ~frame[column].astype("string").str.fullmatch(HEX64).fillna(False)
    bad |= frame["announced_at"].isna() & (frame["time_basis"] != "unknown")
    return [Problem("invalid announcement evidence", True, frame[bad])] if bad.any() else []


def check_observation_log(frame: pd.DataFrame) -> list[Problem]:
    """Exactly one row per observation, with a time, counts and the response hash."""
    if frame.empty:
        return []
    bad = (
        frame["observed_at"].isna() | ~(frame["record_count"] >= 0) | ~(frame["notice_count"] >= 0)
    )
    bad |= ~frame["response_sha256"].astype("string").str.fullmatch(HEX64).fillna(False)
    bad |= _bad_text(frame, "source_url")
    return [Problem("invalid observation log", True, frame[bad])] if bad.any() else []


corporate_action_observations = Dataset(
    name=CORPORATE_ACTION_OBSERVATIONS,
    description=(
        "NSE corporate-action records for one symbol as served on each observation day. "
        "Raw evidence for the corporate-action ledger; read it with get_corporate_action_ledger."
    ),
    columns=corporate_action_observations_columns,
    key_columns=["symbol"],
    unique_columns=["symbol", "observation_date", "record_sha256"],
    cache_mode=CacheMode.DATE_RANGE,
    date_column="observation_date",
    market_timezone=INDIA_TIMEZONE,
    # An observation of today's published records; it says nothing about price-bar completeness.
    day_complete_at=time(0),
    fetched_with=[CORPORATE_ACTION_NOTICES, CORPORATE_ACTION_OBSERVATION_LOG],
    clean_key=clean_nse_key,
    checks=[check_observations],
)

corporate_action_notices = Dataset(
    name=CORPORATE_ACTION_NOTICES,
    description=(
        "NSE announcements related to corporate actions (record date, book closure, dividend, "
        "bonus, rights, scheme...) for one symbol, observed with the action records."
    ),
    columns=corporate_action_notices_columns,
    key_columns=["symbol"],
    unique_columns=["symbol", "observation_date", "notice_sha256"],
    cache_mode=CacheMode.DATE_RANGE,
    date_column="observation_date",
    market_timezone=INDIA_TIMEZONE,
    day_complete_at=time(0),
    fetched_with=[CORPORATE_ACTION_OBSERVATIONS, CORPORATE_ACTION_OBSERVATION_LOG],
    clean_key=clean_nse_key,
    checks=[check_notices],
)

corporate_action_observation_log = Dataset(
    name=CORPORATE_ACTION_OBSERVATION_LOG,
    description=(
        "One row per NSE corporate-action observation of a symbol, including observations "
        "where NSE listed nothing; records when the symbol was observed and what came back."
    ),
    columns=corporate_action_observation_log_columns,
    key_columns=["symbol"],
    unique_columns=["symbol", "observation_date"],
    cache_mode=CacheMode.DATE_RANGE,
    date_column="observation_date",
    market_timezone=INDIA_TIMEZONE,
    day_complete_at=time(0),
    fetched_with=[CORPORATE_ACTION_OBSERVATIONS, CORPORATE_ACTION_NOTICES],
    clean_key=clean_nse_key,
    checks=[check_observation_log],
)


# ----- Parsing NSE subjects -----


@dataclass(frozen=True)
class Component:
    """One security-level entitlement read from an action's subject text."""

    entitlement_type: str
    status: str
    """supported, unresolved, not_adjusted or unrecognized."""
    reason: str | None = None
    dividend_kind: str | None = None
    """ordinary or special (cash dividends only)."""
    dividend_label: str | None = None
    """interim, final or special as written, or None."""
    cash_amount: float | None = None
    currency: str | None = None
    old_shares: float | None = None
    new_shares: float | None = None
    terms: str | None = None


_AMOUNT = r"(?P<currency>rs|re|inr)\.?\s*(?P<amount>\d+(?:\.\d+)?)"
_DIVIDEND = re.compile(
    r"(?P<label>special\s+interim|special|spl\.?|interim|int\.?|final|fin\.?)?\s*"
    r"div(?:idends?)?\b[\s.:/-]*(?:of\s+)?(?:" + _AMOUNT + r"|(?P<percent>\d+(?:\.\d+)?)\s*%)?",
    re.IGNORECASE,
)
_BONUS = re.compile(r"bonus(?:\s+issue)?\s*[-:]?\s*(\d+)\s*:\s*(\d+)", re.IGNORECASE)
_FACE_VALUE = re.compile(
    r"from\s*(?:rs|re|inr)\.?\s*(\d+(?:\.\d+)?)\D*?to\s*(?:rs|re|inr)\.?\s*(\d+(?:\.\d+)?)",
    re.IGNORECASE,
)
_RIGHTS = re.compile(r"rights?\D{0,6}?(\d+)\s*:\s*(\d+)", re.IGNORECASE)
_PREMIUM = re.compile(r"premium\s*(?:rs|re|inr)\.?\s*(\d+(?:\.\d+)?)", re.IGNORECASE)
_MEETING = re.compile(
    r"\b(agm|egm|annual\s+general\s+meeting|extra\s*-?ordinary\s+general\s+meeting|postal\s+ballot)",
    re.IGNORECASE,
)


def _clean_label(label: str | None) -> str | None:
    if not label:
        return None
    text = label.lower().rstrip(".").split()
    if text[0] in ("special", "spl"):
        return "special"
    return {"int": "interim", "interim": "interim", "final": "final", "fin": "final"}[text[0]]


def parse_subject(subject: str) -> list[Component]:
    """Read the entitlements an NSE corporate-action subject describes.

    Bonus "a:b" means a new shares for every b held, as NSE writes it ("Bonus 10:1" is ten
    new shares per share). A face-value split from Rs 10 to Rs 2 turns 1 share into 5.
    Percent dividends are unresolved: the record's face value is not an event-time fact.
    """
    text = " ".join(str(subject).split())
    lower = text.lower()
    components: list[Component] = []

    for match in _DIVIDEND.finditer(text):
        label = _clean_label(match["label"])
        kind = "special" if label == "special" else "ordinary"
        if match["amount"] is not None:
            components.append(
                Component(
                    "cash_dividend",
                    "supported",
                    dividend_kind=kind,
                    dividend_label=label,
                    cash_amount=float(match["amount"]),
                    currency="INR",
                    terms=match.group(0).strip(),
                )
            )
        else:
            reason = "percent_of_face_value" if match["percent"] else "amount_not_stated"
            components.append(
                Component(
                    "cash_dividend",
                    "unresolved",
                    reason,
                    dividend_kind=kind,
                    dividend_label=label,
                    terms=match.group(0).strip(),
                )
            )

    if "bonus" in lower:
        match = _BONUS.search(text)
        if match and int(match[1]) > 0 and int(match[2]) > 0:
            new, held = int(match[1]), int(match[2])
            components.append(
                Component(
                    "bonus",
                    "supported",
                    old_shares=float(held),
                    new_shares=float(held + new),
                    terms=f"{new} new share(s) for every {held} held",
                )
            )
        else:
            components.append(Component("bonus", "unresolved", "ratio_not_stated", terms=text))

    is_split = "split" in lower or "sub-division" in lower or "subdivision" in lower
    is_consolidation = "consolidat" in lower
    if is_split or is_consolidation:
        match = _FACE_VALUE.search(text)
        old_fv, new_fv = (float(match[1]), float(match[2])) if match else (0.0, 0.0)
        if old_fv > 0 and new_fv > 0 and old_fv != new_fv:
            kind = "split" if old_fv > new_fv else "consolidation"
            components.append(
                Component(
                    kind,
                    "supported",
                    old_shares=1.0 if kind == "split" else new_fv / old_fv,
                    new_shares=old_fv / new_fv if kind == "split" else 1.0,
                    terms=f"face value Rs {old_fv:g} to Rs {new_fv:g}",
                )
            )
        else:
            kind = "consolidation" if is_consolidation else "split"
            components.append(Component(kind, "unresolved", "face_values_not_stated", terms=text))

    if re.search(r"\brights?\b", lower):
        ratio, premium = _RIGHTS.search(text), _PREMIUM.search(text)
        terms = []
        if ratio:
            terms.append(f"{ratio[1]} new for every {ratio[2]} held")
        if premium:
            terms.append(f"premium Rs {premium[1]}")
        components.append(
            Component(
                "rights",
                "unresolved",
                "needs_reviewed_terms",
                terms="; ".join(terms) or text,
            )
        )

    for kind, words in (
        ("demerger", ("demerg",)),
        ("merger", ("amalgamation", "merger", "arrangement")),
        ("capital_reduction", ("capital reduction", "reduction of capital")),
        ("delisting", ("delist",)),
    ):
        if kind == "merger" and any(c.entitlement_type == "demerger" for c in components):
            continue
        if any(word in lower for word in words):
            components.append(Component(kind, "unresolved", "needs_reviewed_terms", terms=text))

    if re.search(r"buy\s*-?\s*back", lower):
        components.append(Component("buyback", "not_adjusted", "optional_tender", terms=text))
    if not components and _MEETING.search(text):
        components.append(Component("meeting", "not_adjusted", "informational", terms=text))
    if not components:
        components.append(Component("other", "unrecognized", "unrecognized_subject", terms=text))
    return components


def action_family(components: list[Component]) -> str:
    return "+".join(sorted({c.entitlement_type for c in components}))


# ----- Dates mentioned in announcement text -----

_MONTHS = {
    name: number
    for number, names in enumerate(
        [
            ("jan", "january"),
            ("feb", "february"),
            ("mar", "march"),
            ("apr", "april"),
            ("may",),
            ("jun", "june"),
            ("jul", "july"),
            ("aug", "august"),
            ("sep", "sept", "september"),
            ("oct", "october"),
            ("nov", "november"),
            ("dec", "december"),
        ],
        start=1,
    )
    for name in names
}
_MONTH = r"(?P<month>[A-Za-z]{3,9})"
_DATE_PATTERNS = [
    re.compile(r"\b(?P<day>\d{1,2})-" + _MONTH + r"-(?P<year>\d{4})\b"),
    re.compile(r"\b" + _MONTH + r"\.?\s+(?P<day>\d{1,2})(?:st|nd|rd|th)?,?\s+(?P<year>\d{4})\b"),
    re.compile(r"\b(?P<day>\d{1,2})(?:st|nd|rd|th)?\s+" + _MONTH + r"\.?,?\s+(?P<year>\d{4})\b"),
    re.compile(r"\b(?P<day>\d{1,2})[/.-](?P<number>\d{1,2})[/.-](?P<year>\d{4})\b"),
]


def mentioned_dates(text: str) -> set[date]:
    """Dates written in an announcement, in the formats NSE notices use (day before month)."""
    found = set()
    for pattern in _DATE_PATTERNS:
        for match in pattern.finditer(text or ""):
            parts = match.groupdict()
            month = (
                int(parts["number"]) if parts.get("number") else _MONTHS.get(parts["month"].lower())
            )
            try:
                found.add(date(int(parts["year"]), month, int(parts["day"])))
            except (TypeError, ValueError):
                continue
    return found


# ----- Times -----


def nse_time(raw: str | None) -> tuple[pd.Timestamp | None, str]:
    """An NSE "dd-Mon-yyyy HH:MM:SS" India time in UTC, and how precise it is.

    Midnight exactly means only the date was recorded (older notices); such a notice counts
    from the start of the next India day, the same rule the calendar uses for circulars.
    """
    if raw is None or str(raw).strip() in ("", "-"):
        return None, "unknown"
    try:
        local = datetime.strptime(str(raw).strip(), "%d-%b-%Y %H:%M:%S")
    except ValueError:
        return None, "unknown"
    if local.time() == time(0):
        start = datetime.combine(local.date() + timedelta(days=1), time(0))
        return pd.Timestamp(start, tz=INDIA_TIMEZONE).tz_convert(UTC), "announcement_date_only"
    return pd.Timestamp(local, tz=INDIA_TIMEZONE).tz_convert(UTC), "exact"


def nse_date(raw: str | None) -> date | None:
    if raw is None or str(raw).strip() in ("", "-"):
        return None
    try:
        return datetime.strptime(str(raw).strip(), "%d-%b-%Y").date()
    except ValueError:
        return None


def canonical_json(record: dict) -> str:
    return json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ----- Reviewed terms -----


@dataclass(frozen=True)
class ReviewedTerms:
    """Explicit, reviewed terms that let an otherwise unresolved action produce a factor.

    Supply `price_factor` directly (for example a demerger's discovered-price ratio), or a
    rights ratio and issue price, from which the theoretical ex-rights price is computed
    against the raw reference close. Cite the document you reviewed; a URL alone is not review.
    """

    symbol: str
    ex_date: date
    entitlement_type: str
    evidence_ref: str
    evidence_url: str
    evidence_sha256: str
    price_factor: float | None = None
    rights_new: int | None = None
    rights_held: int | None = None
    issue_price: float | None = None
    shares_change: bool = False
    """True when holders' share count changes (rights); False for a spin-off of value only."""

    def __post_init__(self) -> None:
        if self.entitlement_type not in CAPITAL_EVENTS:
            raise ValueError(f"Reviewed terms are only for {CAPITAL_EVENTS}")
        if not re.fullmatch(HEX64, self.evidence_sha256 or ""):
            raise ValueError("Reviewed terms need the SHA-256 of the reviewed document")
        if not str(self.evidence_ref).strip() or not str(self.evidence_url).strip():
            raise ValueError("Reviewed terms need an evidence reference and URL")
        explicit = self.price_factor is not None
        rights = None not in (self.rights_new, self.rights_held, self.issue_price)
        if explicit == rights:
            raise ValueError("Give either price_factor or rights_new/rights_held/issue_price")
        if explicit and not 0 < self.price_factor <= 1:
            raise ValueError("A reviewed price_factor must be in (0, 1]")
        if rights and not (self.rights_new > 0 and self.rights_held > 0 and self.issue_price > 0):
            raise ValueError("Rights terms must be positive")


# ----- The ledger -----

ACTION_COLUMNS = [
    "action_id",
    "revision",
    "record_status",
    "processing_status",
    "action_type",
    "symbol",
    "series",
    "reported_isin",
    "issuer_id",
    "issuer_name_reported",
    "served_isin",
    "served_instrument_id",
    "served_listing_id",
    "original_description",
    "provider",
    "provider_record_id",
    "source_record_sha256",
    "ex_date",
    "record_date",
    "book_closure_start",
    "book_closure_end",
    "payment_date",
    "effective_date",
    "announced_at",
    "timestamp_confidence",
    "announcement_category",
    "announcement_seq_id",
    "announcement_url",
    "announcement_sha256",
    "first_seen_at",
    "last_seen_at",
    "superseded_at",
    "withdrawn_at",
    "available_at",
    "availability_basis",
    "source_url",
    "response_sha256",
    "parser_version",
    "lineage",
    "derivatives_note",
]

ENTITLEMENT_COLUMNS = [
    "entitlement_id",
    "action_id",
    "revision",
    "component",
    "entitlement_type",
    "status",
    "status_reason",
    "dividend_kind",
    "dividend_label",
    "symbol",
    "series",
    "instrument_id",
    "listing_id",
    "isin",
    "identity_basis",
    "ex_date",
    "record_date",
    "payment_date",
    "cash_amount",
    "currency",
    "old_shares",
    "new_shares",
    "share_ratio",
    "terms",
    "available_at",
    "record_status",
    "withdrawn_at",
]


@dataclass(frozen=True)
class CorporateActionLedger:
    """Issuer-level actions and the security-level entitlements they create.

    `actions` has one row per action revision (the latest one per action unless history was
    asked for). `entitlements` has one row per component of each returned revision, e.g. a
    final and a special dividend in one record are two entitlements of one action.
    """

    actions: pd.DataFrame
    entitlements: pd.DataFrame


def empty_ledger() -> CorporateActionLedger:
    return CorporateActionLedger(
        pd.DataFrame(columns=ACTION_COLUMNS), pd.DataFrame(columns=ENTITLEMENT_COLUMNS)
    )


def _anchor(row) -> date | None:
    for column in ("ex_date", "record_date", "book_closure_start"):
        value = row[column]
        if value is not None and not pd.isna(value):
            return pd.Timestamp(value).date()
    return None


def action_id(symbol: str, series: str, anchor: date | None, family: str, extra: str = "") -> str:
    """Deterministic ID from provider, listing symbol, series, effective date and action family."""
    text = f"nse|{symbol}|{series}|{anchor.isoformat() if anchor else 'undated'}|{family}|{extra}"
    return "act_" + uuid.uuid5(NAMESPACE, text).hex


def entitlement_id(action: str, component: int, kind: str) -> str:
    return "ent_" + uuid.uuid5(NAMESPACE, f"{action}|{component}|{kind}").hex


def _date_or_none(value):
    return None if value is None or pd.isna(value) else pd.Timestamp(value).normalize()


def _match_notice(row, family: str, notices: pd.DataFrame, shared_dates: dict) -> dict | None:
    """The earliest record-date/book-closure notice naming this action's record date."""
    if notices.empty:
        return None
    targets = {
        d
        for d in (_date_or_none(row["record_date"]), _date_or_none(row["book_closure_start"]))
        if d is not None
    }
    if not targets:
        return None
    words = [w for kind in family.split("+") for w in FAMILY_WORDS.get(kind, ())]
    best = None
    for notice in notices.itertuples():
        basis = AVAILABILITY_CATEGORIES.get(str(notice.category).strip().lower())
        if basis is None or pd.isna(notice.announced_at):
            continue
        named = {pd.Timestamp(d) for d in mentioned_dates(notice.text)} & targets
        if not named:
            continue
        text = str(notice.text).lower()
        unique = all(shared_dates.get(d, 0) <= 1 for d in named)
        if not any(word in text for word in words) and not unique:
            continue
        if best is None or notice.announced_at < best["announced_at"]:
            best = {
                "announced_at": notice.announced_at,
                "timestamp_confidence": (
                    "exchange_dissemination"
                    if notice.time_basis == "exchange_dissemination"
                    else notice.time_basis
                ),
                "announcement_category": notice.category,
                "announcement_seq_id": notice.seq_id,
                "announcement_url": notice.attachment_url,
                "announcement_sha256": notice.notice_sha256,
                "availability_basis": basis,
            }
    return best


def build_ledger(
    observations: pd.DataFrame,
    notices: pd.DataFrame,
    observation_log: pd.DataFrame | None = None,
    *,
    known_at: str | datetime | None = None,
    include_history: bool = False,
) -> CorporateActionLedger:
    """Turn dated raw observations into actions with revisions, and their entitlements.

    An action is one listing symbol, series, effective date (ex-date, else record date, else
    book-closure start) and action family. A new revision starts whenever the records for
    that action change between observations; an observation without them withdraws it from
    then on. Two different records for one action in one observation make it ambiguous.
    Observation times come from `observation_log` (one row per observation, including those
    where NSE listed nothing); without it, only observations that returned records count.

    `available_at` is the earliest proven moment the terms were public: the matched
    record-date/book-closure notice for a first revision whose subject is not marked
    "revised", otherwise when this lake first observed the revision. `known_at` keeps only
    what was available by then, and the revision that was current at that moment.
    """
    if observations.empty:
        return empty_ledger()
    moment = None
    if known_at is not None:
        moment = pd.Timestamp(known_at)
        if moment.tzinfo is None:
            raise ValueError("known_at must be timezone-aware")
        moment = moment.tz_convert(UTC)

    rows = observations.copy()
    parsed = {
        sha: parse_subject(subject)
        for sha, subject in zip(rows.record_sha256, rows.subject, strict=True)
    }
    rows["family"] = rows["record_sha256"].map(lambda sha: action_family(parsed[sha]))
    rows["anchor"] = [_anchor(row) for _, row in rows.iterrows()]
    rows["action_id"] = [
        action_id(
            row.symbol,
            row.series or "",
            row.anchor,
            row.family,
            "" if row.anchor is not None else row.record_sha256,
        )
        for row in rows.itertuples()
    ]
    notices = notices.drop_duplicates("notice_sha256") if not notices.empty else notices

    times = rows[["symbol", "observed_at"]]
    if observation_log is not None and not observation_log.empty:
        times = pd.concat([times, observation_log[["symbol", "observed_at"]]], ignore_index=True)
    observed = {symbol: sorted(t.unique()) for symbol, t in times.groupby("symbol")["observed_at"]}

    actions, entitlements = [], []
    for (symbol, aid), group in rows.groupby(["symbol", "action_id"], sort=False):
        symbol_rows = rows[rows["symbol"] == symbol]
        symbol_times = observed[symbol]
        shared = {}
        latest = symbol_rows[symbol_rows["observed_at"] == symbol_rows["observed_at"].max()]
        for _, other in latest.drop_duplicates("action_id").iterrows():
            for value in (other["record_date"], other["book_closure_start"]):
                if _date_or_none(value) is not None:
                    shared[_date_or_none(value)] = shared.get(_date_or_none(value), 0) + 1
        symbol_notices = notices[notices["symbol"] == symbol] if not notices.empty else notices

        revisions = []  # (content, first_seen, last_seen, rows)
        withdrawn_at = None
        for when in symbol_times:
            present = group[group["observed_at"] == when]
            if present.empty:
                if revisions and withdrawn_at is None:
                    withdrawn_at = when
                continue
            content = tuple(sorted(present["record_sha256"]))
            if revisions and withdrawn_at is None and revisions[-1]["content"] == content:
                revisions[-1]["last_seen"] = when
                continue
            if revisions:
                revisions[-1]["superseded"] = withdrawn_at or when
            withdrawn_at = None
            revisions.append(
                {"content": content, "first_seen": when, "last_seen": when, "rows": present}
            )
        for number, revision in enumerate(revisions, start=1):
            revision["number"] = number
            revision.setdefault("superseded", None)

        built = [
            _revision_rows(
                aid, revision, symbol_notices, shared, parsed, withdrawn_at, len(revisions)
            )
            for revision in revisions
        ]
        if moment is not None:
            # Later revisions and a later withdrawal were not yet known at `moment`.
            built = [b for b in built if b[0]["available_at"] <= moment]
            for action, _ in built:
                if action["superseded_at"] is not None and action["superseded_at"] > moment:
                    action["superseded_at"] = None
                if action["withdrawn_at"] is not None and action["withdrawn_at"] > moment:
                    action["withdrawn_at"] = None
                    action["record_status"] = action["_live_status"]
        chosen = built if include_history else built[-1:]
        for action, rights in chosen:
            if action["superseded_at"] is not None:
                action["record_status"] = "superseded"
            for entitlement in rights:
                entitlement["record_status"] = action["record_status"]
                entitlement["withdrawn_at"] = action["withdrawn_at"]
            actions.append(action)
            entitlements.extend(rights)

    action_frame = pd.DataFrame(actions)
    if action_frame.empty:
        return empty_ledger()
    action_frame = action_frame.drop(columns=["_live_status"])[ACTION_COLUMNS]
    action_frame = action_frame.sort_values(
        ["symbol", "ex_date", "action_id", "revision"], ignore_index=True
    )
    entitlement_frame = pd.DataFrame(entitlements, columns=ENTITLEMENT_COLUMNS)
    entitlement_frame = entitlement_frame.sort_values(
        ["symbol", "ex_date", "action_id", "revision", "component"], ignore_index=True
    )
    return CorporateActionLedger(action_frame, entitlement_frame)


def _revision_rows(aid, revision, notices, shared, parsed, withdrawn_at, total):
    present = revision["rows"]
    first = present.iloc[0]
    ambiguous = len(revision["content"]) > 1
    components = [(sha, component) for sha in revision["content"] for component in parsed[sha]]
    subjects = sorted(set(present["subject"]))
    cancelled = any(re.search(r"\bcancel", s, re.IGNORECASE) for s in subjects)
    revised = any("revised" in s.lower() for s in subjects)
    is_last = revision["number"] == total
    live = "ambiguous" if ambiguous else ("cancelled" if cancelled else "active")
    status = "withdrawn" if is_last and withdrawn_at is not None else live
    anchor = _anchor(first)

    match = _match_notice(first, first["family"], notices, shared)
    announced = match["announced_at"] if match else None
    if match and revision["number"] == 1 and not revised and not ambiguous:
        available = min(announced, revision["first_seen"])
        basis = match["availability_basis"]
    else:
        available = revision["first_seen"]
        basis = "lake_first_seen" if revision["number"] == 1 else "lake_first_seen_correction"

    statuses = {c.status for _, c in components}
    if ambiguous or anchor is None or present["ex_date"].isna().all():
        processing = "unresolved"
    elif statuses == {"supported"}:
        processing = "supported"
    elif "supported" in statuses:
        processing = "partially_supported"
    elif statuses <= {"not_adjusted"}:
        processing = "not_adjusted"
    elif "unresolved" in statuses:
        processing = "unresolved"
    else:
        processing = "unrecognized"

    lineage = {
        "observation_dates": sorted(
            {pd.Timestamp(d).date().isoformat() for d in present["observation_date"]}
        ),
        "record_sha256": list(revision["content"]),
        "response_sha256": sorted(set(present["response_sha256"])),
        "first_seen_at": pd.Timestamp(revision["first_seen"]).isoformat(),
        "last_seen_at": pd.Timestamp(revision["last_seen"]).isoformat(),
    }
    action = {
        "action_id": aid,
        "revision": revision["number"],
        "record_status": status,
        "_live_status": live,
        "processing_status": processing,
        "action_type": first["family"],
        "symbol": first["symbol"],
        "series": first["series"],
        "reported_isin": first["reported_isin"],
        "issuer_id": None,
        "issuer_name_reported": first["company_name"],
        "served_isin": first["served_isin"],
        "served_instrument_id": first["served_instrument_id"],
        "served_listing_id": first["served_listing_id"],
        "original_description": " | ".join(subjects),
        "provider": "nse",
        "provider_record_id": None,
        "source_record_sha256": ",".join(revision["content"]),
        "ex_date": _date_or_none(first["ex_date"]),
        "record_date": _date_or_none(first["record_date"]),
        "book_closure_start": _date_or_none(first["book_closure_start"]),
        "book_closure_end": _date_or_none(first["book_closure_end"]),
        "payment_date": None,
        "effective_date": None,
        "announced_at": announced,
        "timestamp_confidence": match["timestamp_confidence"] if match else "lake_first_seen",
        "announcement_category": match["announcement_category"] if match else None,
        "announcement_seq_id": match["announcement_seq_id"] if match else None,
        "announcement_url": match["announcement_url"] if match else None,
        "announcement_sha256": match["announcement_sha256"] if match else None,
        "first_seen_at": revision["first_seen"],
        "last_seen_at": revision["last_seen"],
        "superseded_at": revision["superseded"],
        "withdrawn_at": withdrawn_at if is_last else None,
        "available_at": available,
        "availability_basis": basis,
        "source_url": first["source_url"],
        "response_sha256": first["response_sha256"],
        "parser_version": PARSER_VERSION,
        "lineage": json.dumps(lineage, sort_keys=True),
        "derivatives_note": DERIVATIVES_NOTE,
    }
    rights = []
    for index, (sha, component) in enumerate(components):
        state, reason = component.status, component.reason
        if ambiguous and state == "supported":
            state, reason = "unresolved", "conflicting_records"
        elif state == "supported" and pd.isna(first["ex_date"]):
            state, reason = "unresolved", "missing_ex_date"
        ratio = (
            component.new_shares / component.old_shares
            if component.old_shares and component.new_shares
            else None
        )
        rights.append(
            {
                "entitlement_id": entitlement_id(aid, index, component.entitlement_type),
                "action_id": aid,
                "revision": revision["number"],
                "component": index,
                "entitlement_type": component.entitlement_type,
                "status": state,
                "status_reason": reason,
                "dividend_kind": component.dividend_kind,
                "dividend_label": component.dividend_label,
                "symbol": first["symbol"],
                "series": first["series"],
                "instrument_id": None,
                "listing_id": None,
                "isin": None,
                "identity_basis": "unverified",
                "ex_date": _date_or_none(first["ex_date"]),
                "record_date": _date_or_none(first["record_date"]),
                "payment_date": None,
                "cash_amount": component.cash_amount,
                "currency": component.currency,
                "old_shares": component.old_shares,
                "new_shares": component.new_shares,
                "share_ratio": ratio,
                "terms": component.terms,
                "available_at": available,
                "record_status": status,
                "withdrawn_at": withdrawn_at if is_last else None,
                "_record_sha256": sha,
            }
        )
    for entitlement in rights:
        entitlement.pop("_record_sha256")
    return action, rights
