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

Every distinct NSE record is an assertion. Assertions are linked into actions (revisions and
withdrawals) before anything is merged, and approved facts from the reviewed-evidence manifest
can corroborate, contradict or add actions. `provider` names who asserted an action;
`verification_status` says what reviewed evidence makes of it. These are event facts inside
the current dataset revision, separate from the lake's current-plus-previous revisions.
Unknown fields stay null. Rights, demergers, mergers and other capital events stay unresolved
without reviewed price terms; nothing here invents a factor for them.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta

import pandas as pd
import pyarrow as pa

from dsc_datalake.checks import Problem
from dsc_datalake.dataset import CacheMode, Dataset
from dsc_datalake.datasets.indian_stocks import INDIA_TIMEZONE, clean_symbol
from dsc_datalake.temporal import UNKNOWN, known_by, to_utc

CORPORATE_ACTION_OBSERVATIONS = "corporate_action_observations"
CORPORATE_ACTION_NOTICES = "corporate_action_notices"
CORPORATE_ACTION_OBSERVATION_LOG = "corporate_action_observation_log"
GROUP = [CORPORATE_ACTION_OBSERVATIONS, CORPORATE_ACTION_NOTICES, CORPORATE_ACTION_OBSERVATION_LOG]
PARSER_VERSION = "nse-subject-5"
"""Version of the subject parser and ledger rules. Changing either changes derived rows only.
2: assertion-first linking, reviewed facts, source availability separate from lake times.
3: "Splt"/"Frm", dividend misspellings, bonus debentures and preference shares, cut-off meeting
records, and debt trade lines (bond series) never adjusting equity."""

NAMESPACE = uuid.UUID("0b8d0c52-5a7e-4c0b-9b3c-6d1f3f1e2a30")
HEX64 = r"[0-9a-f]{64}"

DERIVATIVES_NOTE = (
    "Equity factors are never applied to NSE futures or options. F&O contract adjustments "
    "are announced in separate NSE F&O circulars, which this ledger does not ingest."
)

DIVIDEND_MISSPELLINGS = ("divdend", "dividned")
"""Spellings NSE has published (CAMS 17-Feb-2021, NESTLEIND 29-Oct-2020). A closed list, so
"division" or "divestment" can never read as a dividend."""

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
    "cash_dividend": ("dividend", *DIVIDEND_MISSPELLINGS),
    "bonus": ("bonus",),
    "non_equity_bonus": ("bonus", "debenture", "preference"),
    "split": ("split", "splt", "sub-division", "subdivision", "sub division"),
    "consolidation": ("consolidat",),
    "rights": ("rights",),
    "demerger": ("demerger", "arrangement", "scheme"),
    "merger": ("amalgamation", "merger", "arrangement", "scheme"),
    "capital_reduction": ("reduction",),
    "buyback": ("buyback", "buy back", "buy-back"),
    "delisting": ("delist",),
}

SHARE_EVENTS = ("split", "bonus", "consolidation")
CAPITAL_EVENTS = (
    "rights",
    "demerger",
    "merger",
    "capital_reduction",
    "delisting",
    "non_equity_bonus",
)
"""`non_equity_bonus` is a bonus of debentures or preference shares (BRITANNIA 2019, TVSMOTOR
2025): value leaves the share like a demerger, so it needs reviewed terms in every convention.
"""
NON_EQUITY_SERIES = re.compile(r"[HN][0-9A-Z]")
"""NSE bond and debenture trade lines (IDFCFIRSTB's bonds are H1 to HE). Their records sit under
the equity symbol but never adjust equity prices; any other series is treated as before."""
DEBT_ISIN_TYPES = ("07", "08")
"""ISIN security-type digits (positions 8-9) of bonds and debentures."""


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
    unique_columns=["symbol", "observation_date", "observed_at", "record_sha256"],
    cache_mode=CacheMode.DATE_RANGE,
    date_column="observation_date",
    market_timezone=INDIA_TIMEZONE,
    # An observation of today's published records; it says nothing about price-bar completeness.
    day_complete_at=time(0),
    append_observations=True,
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
    unique_columns=["symbol", "observation_date", "observed_at", "notice_sha256"],
    cache_mode=CacheMode.DATE_RANGE,
    date_column="observation_date",
    market_timezone=INDIA_TIMEZONE,
    day_complete_at=time(0),
    append_observations=True,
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
    unique_columns=["symbol", "observation_date", "observed_at"],
    cache_mode=CacheMode.DATE_RANGE,
    date_column="observation_date",
    market_timezone=INDIA_TIMEZONE,
    day_complete_at=time(0),
    append_observations=True,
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
    r"(?:div(?:idends?)?|" + "|".join(DIVIDEND_MISSPELLINGS) + r")\b[\s.:/-]*(?:of\s+)?"
    r"(?:" + _AMOUNT + r"|(?P<percent>\d+(?:\.\d+)?)\s*%)?",
    re.IGNORECASE,
)
_BONUS = re.compile(r"bonus(?:\s+issue)?\s*[-:]?\s*(\d+)\s*:\s*(\d+)", re.IGNORECASE)
_NON_EQUITY_BONUS = re.compile(r"\b(debentures?|ncrps|ncds?|preference|redeemable)\b", re.I)
_SPLIT = re.compile(r"split|\bsplt\b|sub-?\s?division", re.IGNORECASE)
_FACE_VALUE = re.compile(
    r"(?:from|frm)\s*(?:rs|re|inr)\.?\s*(\d+(?:\.\d+)?)\D*?to\s*(?:rs|re|inr)\.?\s*"
    r"(\d+(?:\.\d+)?)",
    re.IGNORECASE,
)
_RIGHTS = re.compile(r"rights?\D{0,6}?(\d+)\s*:\s*(\d+)", re.IGNORECASE)
_PREMIUM = re.compile(r"premium\s*(?:rs|re|inr)\.?\s*(\d+(?:\.\d+)?)", re.IGNORECASE)
_MEETING = re.compile(
    # "meetin": NSE cut HFCL's 15-Sep-2017 subject to "Annual General Meetin".
    r"\b(agm|egm|annual\s+general\s+meeting?|extra\s*-?ordinary\s+general\s+meeting?|"
    r"postal\s+ballot)",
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

    if "bonus" in lower and _NON_EQUITY_BONUS.search(text):
        # Checked before the ratio: "Bonus Preference Shares 21:1" must never halve past prices.
        components.append(
            Component("non_equity_bonus", "unresolved", "needs_reviewed_terms", terms=text)
        )
    elif "bonus" in lower:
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

    is_split = bool(_SPLIT.search(text))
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

PRICE_METHODS = ("exchange_price_discovery", "exchange_published_adjustment", "terp")
"""How a capital event's market-price continuity factor was obtained. `terp` (theoretical
ex-rights price) needs primary evidence that this methodology applies to the event."""
REFUSED_PRICE_METHODS = ("issuer_cost_apportionment",)
"""An issuer's cost split is a tax allocation, not a market price: see TaxBasisAllocation."""


@dataclass(frozen=True)
class EvidenceRef:
    """One reviewed document: a reference, its URL and the SHA-256 of its bytes."""

    ref: str
    url: str
    sha256: str

    def __post_init__(self) -> None:
        if not re.fullmatch(HEX64, self.sha256 or ""):
            raise ValueError("An evidence reference needs the document's SHA-256")
        if not str(self.ref).strip() or not str(self.url).strip():
            raise ValueError("An evidence reference needs a reference and a URL")

    def describe(self) -> str:
        return f"{self.ref} ({self.url}, sha256 {self.sha256})"


@dataclass(frozen=True)
class PriceAdjustmentTerms:
    """The market-price continuity factor of one capital event, and how it was obtained.

    Give `price_factor` (from exchange price discovery or an exchange-published adjustment,
    e.g. an NSE F&O corporate-action circular) or rights terms (`method="terp"`). Both need
    `methodology` evidence that the method applies, besides the event `evidence`. On a rights
    issue the parent share's volume factor is 1.0: the count of existing shares doesn't change
    on the ex-date; new shares arrive later, through the entitlement events.
    """

    symbol: str
    ex_date: date
    entitlement_type: str
    method: str
    evidence: tuple[EvidenceRef, ...]
    methodology: tuple[EvidenceRef, ...]
    price_factor: float | None = None
    rights_new: int | None = None
    rights_held: int | None = None
    issue_price: float | None = None
    fact_id: str | None = None
    source_available_at: pd.Timestamp | None = None

    def __post_init__(self) -> None:
        if self.entitlement_type not in CAPITAL_EVENTS:
            raise ValueError(f"Price adjustment terms are only for {CAPITAL_EVENTS}")
        if self.method in REFUSED_PRICE_METHODS:
            raise ValueError(
                f"{self.method} is a tax allocation, not a price method; use TaxBasisAllocation"
            )
        if self.method not in PRICE_METHODS:
            raise ValueError(f"method must be one of {PRICE_METHODS}")
        if not self.evidence or not self.methodology:
            raise ValueError("Price adjustment terms need event evidence and methodology evidence")
        explicit = self.price_factor is not None
        rights = None not in (self.rights_new, self.rights_held, self.issue_price)
        if explicit == rights:
            raise ValueError("Give either price_factor or rights_new/rights_held/issue_price")
        if rights and self.method != "terp":
            raise ValueError("Rights terms use method 'terp'")
        if explicit and not 0 < self.price_factor <= 1:
            raise ValueError("A price_factor must be in (0, 1]")
        if rights and not (self.rights_new > 0 and self.rights_held > 0 and self.issue_price > 0):
            raise ValueError("Rights terms must be positive")
        if self.source_available_at is not None:
            object.__setattr__(self, "source_available_at", to_utc(self.source_available_at))

    def describe(self) -> str:
        cited = "; ".join(e.describe() for e in self.evidence)
        method = "; ".join(e.describe() for e in self.methodology)
        return f"{self.method}: {cited} | methodology: {method}"


HOLDER_EVENTS = (
    "rights_entitlement_receipt",
    "rights_entitlement_transfer",
    "subscription",
    "allotment",
    "call",
    "forfeiture",
    "lapse",
    "conversion",
    "demerger_allotment",
)
RATIO_EVENTS = ("rights_entitlement_receipt", "demerger_allotment")
PAYMENT_EVENTS = ("subscription", "call")


@dataclass(frozen=True)
class HolderEvent:
    """One dated holder event, naming the instrument it concerns.

    `new`/`held` is the ratio per parent share (receipt of rights entitlements, demerger
    allotment); `amount` is rupees payable per unit (subscription, each call); `converts_to`
    is the ISIN a conversion produces (e.g. partly paid to fully paid).
    """

    kind: str
    on: date
    instrument_isin: str
    new: int | None = None
    held: int | None = None
    amount: float | None = None
    converts_to: str | None = None

    def __post_init__(self) -> None:
        if self.kind not in HOLDER_EVENTS:
            raise ValueError(f"Holder event kind must be one of {HOLDER_EVENTS}")
        object.__setattr__(self, "on", pd.Timestamp(self.on).date())
        if not str(self.instrument_isin or "").strip():
            raise ValueError(f"A {self.kind} event needs the instrument's ISIN")
        if self.kind in RATIO_EVENTS and not ((self.new or 0) > 0 and (self.held or 0) > 0):
            raise ValueError(f"A {self.kind} event needs positive new and held")
        if self.kind in PAYMENT_EVENTS and not (self.amount or 0) > 0:
            raise ValueError(f"A {self.kind} event needs the positive amount payable per unit")
        if self.kind == "conversion" and not self.converts_to:
            raise ValueError("A conversion event needs the ISIN it converts to")


@dataclass(frozen=True)
class PortfolioEntitlementTerms:
    """Dated holder events of one rights issue or demerger, each naming its instrument.

    Prices never use these; `holding_entitlements` does. `isin` is the parent share. Events
    are in date order, on or after the ex-date. A rights issue has exactly one
    rights_entitlement_receipt; a demerger has at least one demerger_allotment and no rights
    events. Cite the documents the events come from.
    """

    symbol: str
    isin: str
    ex_date: date
    entitlement_type: str
    events: tuple[HolderEvent, ...]
    evidence: tuple[EvidenceRef, ...] = ()
    fact_id: str | None = None

    def __post_init__(self) -> None:
        if self.entitlement_type not in ("rights", "demerger"):
            raise ValueError("Portfolio entitlement terms are for rights issues and demergers")
        if not self.evidence:
            raise ValueError("Portfolio entitlement terms need the evidence they come from")
        events = tuple(e if isinstance(e, HolderEvent) else HolderEvent(**e) for e in self.events)
        object.__setattr__(self, "events", events)
        object.__setattr__(self, "ex_date", pd.Timestamp(self.ex_date).date())
        days = [e.on for e in events]
        if days != sorted(days) or (days and days[0] < self.ex_date):
            raise ValueError("Holder events must be in date order, on or after the ex-date")
        kinds = [e.kind for e in events]
        if self.entitlement_type == "rights" and kinds.count("rights_entitlement_receipt") != 1:
            raise ValueError("A rights issue needs exactly one rights_entitlement_receipt")
        if self.entitlement_type == "demerger" and (
            "demerger_allotment" not in kinds or set(kinds) - {"demerger_allotment"}
        ):
            raise ValueError("A demerger takes demerger_allotment events only")

    def first(self, kind: str) -> HolderEvent | None:
        return next((e for e in self.events if e.kind == kind), None)


@dataclass(frozen=True)
class TaxBasisAllocation:
    """An issuer's cost-of-acquisition split (e.g. a demerger). Informational only: never a
    price factor or a share count."""

    symbol: str
    ex_date: date
    allocations: Mapping[str, float]
    fact_id: str | None = None


@dataclass(frozen=True)
class ReviewedTerms:
    """Caller-reviewed terms that let an otherwise unresolved action produce a factor.

    Superseded by `PriceAdjustmentTerms`, which also records the method and its methodology
    evidence; kept so existing callers keep working. Supply `price_factor` directly, or a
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

VERIFICATION_STATUSES = ("unverified", "verified", "conflicting", "contradicted", "known_gap")
"""How reviewed evidence bears on an action. `provider` says who asserted it; this says whether
an approved manifest fact agrees (`verified`), agrees on the event but not its terms
(`conflicting`, never adjusted), says the provider's record is wrong (`contradicted`, inactive)
or states an approved uncertainty (`known_gap`, blocks)."""

KNOWN_AT_STATUSES = (
    "known",
    "source_availability_unknown",
    "later_revision_time_unknown",
    "withdrawal_time_unknown",
)
"""Under known_at: whether the returned revision is provably the one public at that moment."""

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
    "assertion_id",
    "link_basis",
    "verification_status",
    "fact_ids",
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
    "source_available_at",
    "source_availability_basis",
    "known_at_status",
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
    "window_to",
    "record_date",
    "payment_date",
    "cash_amount",
    "currency",
    "old_shares",
    "new_shares",
    "share_ratio",
    "terms",
    "provider",
    "assertion_id",
    "verification_status",
    "fact_ids",
    "source_available_at",
    "known_at_status",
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
    `evidence_digest` names the reviewed-evidence manifest that was applied, if any.
    """

    actions: pd.DataFrame
    entitlements: pd.DataFrame
    evidence_digest: str | None = None


def empty_ledger(evidence_digest: str | None = None) -> CorporateActionLedger:
    return CorporateActionLedger(
        pd.DataFrame(columns=ACTION_COLUMNS),
        pd.DataFrame(columns=ENTITLEMENT_COLUMNS),
        evidence_digest,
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


def assertion_id(record_sha256: str) -> str:
    return f"ast_{record_sha256}"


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
            }
    return best


def build_ledger(
    observations: pd.DataFrame,
    notices: pd.DataFrame,
    observation_log: pd.DataFrame | None = None,
    *,
    known_at: str | datetime | None = None,
    include_history: bool = False,
    facts: Iterable = (),
    evidence_digest: str | None = None,
) -> CorporateActionLedger:
    """Turn dated raw observations and reviewed facts into actions and their entitlements.

    Three stages, so that no record is merged or dropped before its identity is decided:
    `build_assertions` (one assertion per distinct NSE record), `link_assertions` (which
    assertions are revisions of one action) and `canonicalize` (current revisions, reviewed
    facts and point-in-time selection). Observation times come from `observation_log` (one
    row per observation, including those where NSE listed nothing); without it, only
    observations that returned records count.

    `facts` are approved `action` facts (and known gaps) from the evidence manifest. A fact
    that names NSE assertions in `corroborates` or `contradicts` acts on them; any other fact
    is an action of its own, so actions NSE never served can still be in the ledger.

    `source_available_at` is when a corroborating fact's documents published the terms.
    A matched record-date/book-closure notice gives `announced_at`. The lake's first
    observation (`first_seen_at`) proves the observed terms were public by then. `known_at`
    returns the revision provably public at that moment and labels what can't be proven.
    """
    moment = to_utc(known_at) if known_at is not None else None
    facts = list(facts)
    if observations.empty and not facts:
        return empty_ledger(evidence_digest)
    chains, parsed, shared = [], {}, {}
    if not observations.empty:
        assertions, parsed = build_assertions(observations)
        times = assertions[["symbol", "observed_at"]]
        if observation_log is not None and not observation_log.empty:
            times = pd.concat(
                [times, observation_log[["symbol", "observed_at"]]], ignore_index=True
            )
        observed = {s: sorted(t.unique()) for s, t in times.groupby("symbol")["observed_at"]}
        chains = link_assertions(assertions, observed)
        for symbol, symbol_rows in assertions.groupby("symbol"):
            latest = symbol_rows[symbol_rows["observed_at"] == symbol_rows["observed_at"].max()]
            counts: dict = {}
            for _, other in latest.drop_duplicates("key_id").iterrows():
                for value in (other["record_date"], other["book_closure_start"]):
                    if _date_or_none(value) is not None:
                        counts[_date_or_none(value)] = counts.get(_date_or_none(value), 0) + 1
            shared[symbol] = counts
    if not notices.empty:
        notices = notices.drop_duplicates("notice_sha256")
    return canonicalize(
        chains,
        notices,
        parsed,
        shared,
        facts=facts,
        moment=moment,
        include_history=include_history,
        evidence_digest=evidence_digest,
    )


def build_assertions(observations: pd.DataFrame) -> tuple[pd.DataFrame, dict]:
    """One row per record per observation, with its assertion ID and candidate action key.

    The assertion ID is the record's content hash: two different records served together
    for the same symbol, date and family are two assertions, never one.
    """
    rows = observations.copy()
    parsed = {
        sha: parse_subject(subject)
        for sha, subject in zip(rows.record_sha256, rows.subject, strict=True)
    }
    rows["family"] = rows["record_sha256"].map(lambda sha: action_family(parsed[sha]))
    rows["anchor"] = [_anchor(row) for _, row in rows.iterrows()]
    rows["key_id"] = [
        action_id(
            row.symbol,
            row.series or "",
            row.anchor,
            row.family,
            "" if row.anchor is not None else row.record_sha256,
        )
        for row in rows.itertuples()
    ]
    rows["dividend_labels"] = rows["record_sha256"].map(lambda sha: dividend_labels(parsed[sha]))
    rows["assertion_id"] = rows["record_sha256"].map(assertion_id)
    return rows, parsed


def dividend_labels(components: list[Component]) -> tuple[str, ...] | None:
    """The kinds a cash-dividend record names (interim, final, special), or None.

    None unless every component is a cash dividend with a written kind, each kind once. Only
    then can two records on one ex-date be told apart as different dividends (DSC-73).
    """
    if not components or any(c.entitlement_type != "cash_dividend" for c in components):
        return None
    labels = [c.dividend_label for c in components]
    if None in labels or len(set(labels)) != len(labels):
        return None
    return tuple(sorted(labels))


def _separate_dividends(present: pd.DataFrame, shas: list[str]) -> bool:
    """Whether same-key records served together are different dividends, not rival versions.

    True when each record names its dividend kinds and no kind appears in two records, such as
    a final and a special dividend on one ex-date. A record with no kind, or two records naming
    the same kind, could be a duplicate or a correction, so they stay co-present.
    """
    seen: list[str] = []
    for sha in shas:
        labels = present.loc[present["record_sha256"] == sha, "dividend_labels"].iloc[0]
        if labels is None:
            return False
        seen.extend(labels)
    return len(seen) == len(set(seen))


def _new_revision(sha, when, present, together, basis) -> dict:
    return {
        "sha": sha,
        "first_seen": when,
        "last_seen": when,
        "rows": present[present["record_sha256"] == sha],
        "co_present_at": when if together else None,
        "link_basis": basis,
        "superseded": None,
        "withdrawn": None,
    }


def link_assertions(assertions: pd.DataFrame, observed: Mapping[str, list]) -> list[dict]:
    """Chains of assertions: one chain is one action as NSE served it over time.

    Within one candidate key (symbol, series, anchor date, family) a record seen again
    continues its chain. When exactly one chain lost its record and exactly one new record
    appeared in the same observation, the new record is that chain's correction
    (`same_key_replacement`); a lone record after a lone withdrawal revives it. Anything else
    starts a new chain. A chain that was ever served next to another record of the same key
    is marked `co_present`: it stays ambiguous unless reviewed evidence corroborates it.
    Records that each name different dividend kinds (a final and a special dividend on one
    ex-date) are separate dividends served together, not co-present rivals.
    """
    chains = []
    for (symbol, key), group in assertions.groupby(["symbol", "key_id"], sort=False):
        mine: list[dict] = []
        for when in observed[symbol]:
            present = group[group["observed_at"] == when]
            shas = sorted(set(present["record_sha256"]))
            together = len(shas) > 1 and not _separate_dividends(present, shas)
            live = [c for c in mine if c["withdrawn_at"] is None]
            continued = set()
            for chain in live:
                revision = chain["revisions"][-1]
                if revision["sha"] in shas:
                    revision["last_seen"] = when
                    if together and revision["co_present_at"] is None:
                        revision["co_present_at"] = when
                    continued.add(revision["sha"])
            new = [s for s in shas if s not in continued]
            lost = [c for c in live if c["revisions"][-1]["sha"] not in continued]
            if len(new) == 1 and len(lost) == 1:
                lost[0]["revisions"][-1]["superseded"] = when
                lost[0]["revisions"].append(
                    _new_revision(new[0], when, present, together, "same_key_replacement")
                )
                new, lost = [], []
            elif len(new) == 1 and not live:
                withdrawn = [c for c in mine if c["withdrawn_at"] is not None]
                if len(withdrawn) == 1:
                    chain = withdrawn[0]
                    chain["revisions"].append(
                        _new_revision(new[0], when, present, together, "reappeared")
                    )
                    chain["withdrawn_at"] = None
                    new = []
            for chain in lost:
                chain["withdrawn_at"] = when
                chain["revisions"][-1]["withdrawn"] = when
            for sha in new:
                mine.append(
                    {
                        "symbol": symbol,
                        "key_id": key,
                        "root": sha,
                        "withdrawn_at": None,
                        "revisions": [_new_revision(sha, when, present, together, "first")],
                    }
                )
        for position, chain in enumerate(mine):
            for number, revision in enumerate(chain["revisions"], start=1):
                revision["number"] = number
            if position == 0:
                chain["action_id"] = key
            else:
                first = chain["revisions"][0]["rows"].iloc[0]
                chain["action_id"] = action_id(
                    symbol, first["series"] or "", first["anchor"], first["family"], chain["root"]
                )
        chains.extend(mine)
    return chains


def fact_symbol(fact) -> str:
    symbol = str(fact.get("symbol")).strip().upper()
    return symbol if ":" in symbol else f"NSE:{symbol}"


def canonicalize(
    chains: list[dict],
    notices: pd.DataFrame,
    parsed: Mapping[str, list[Component]],
    shared: Mapping[str, dict],
    *,
    facts: Iterable = (),
    moment: pd.Timestamp | None = None,
    include_history: bool = False,
    evidence_digest: str | None = None,
) -> CorporateActionLedger:
    """Current revisions with reviewed facts applied, selected at `moment` when given."""
    links: dict[str, list] = {}
    observed_shas = {r["sha"] for c in chains for r in c["revisions"]}
    standalone = []
    for fact in facts:
        targets = [
            (str(t).removeprefix("ast_"), relation)
            for relation in ("corroborates", "contradicts")
            for t in fact.get(relation) or []
        ]
        found = [(sha, relation) for sha, relation in targets if sha in observed_shas]
        if fact.effect == "fact" and known_by(fact.source_available_at, moment) == "known":
            for sha, relation in found:
                links.setdefault(sha, []).append((fact, relation))
        if not any(relation == "corroborates" for _, relation in found):
            # A fact that only contradicts, or names no assertion, is the action itself. One
            # naming assertions this lake never observed can't be checked against them.
            missing = any(relation == "corroborates" for _, relation in targets)
            standalone.append((fact, missing))

    actions, entitlements = [], []
    for chain in chains:
        symbol = chain["symbol"]
        symbol_notices = notices[notices["symbol"] == symbol] if not notices.empty else notices
        built = [
            _revision_rows(
                chain, revision, symbol_notices, shared.get(symbol, {}), parsed, links, moment
            )
            for revision in chain["revisions"]
        ]
        if moment is not None:
            built = _select_at(built, moment)
            if not built:
                continue
        chosen = built if include_history else built[-1:]
        for action, rights in chosen:
            if action["superseded_at"] is not None:
                action["record_status"] = "superseded"
            for entitlement in rights:
                entitlement["record_status"] = action["record_status"]
                entitlement["withdrawn_at"] = action["withdrawn_at"]
                entitlement["known_at_status"] = action["known_at_status"]
            actions.append(action)
            entitlements.extend(rights)

    for fact, missing in standalone:
        status = known_by(fact.source_available_at, moment)
        if status == "not_known_at":
            continue
        action, rights = _fact_rows(fact, missing)
        action["known_at_status"] = status if moment is not None else None
        for entitlement in rights:
            entitlement["known_at_status"] = action["known_at_status"]
        actions.append(action)
        _flag_unlinked_overlap(rights, entitlements, actions)
        entitlements.extend(rights)

    if not actions:
        return empty_ledger(evidence_digest)
    action_frame = pd.DataFrame(actions)
    action_frame = action_frame[ACTION_COLUMNS]
    action_frame = action_frame.sort_values(
        ["symbol", "ex_date", "action_id", "revision"], ignore_index=True
    )
    entitlement_frame = pd.DataFrame(entitlements, columns=ENTITLEMENT_COLUMNS)
    entitlement_frame = entitlement_frame.sort_values(
        ["symbol", "ex_date", "action_id", "revision", "component"], ignore_index=True
    )
    return CorporateActionLedger(action_frame, entitlement_frame, evidence_digest)


def _select_at(built: list, moment: pd.Timestamp) -> list:
    """The revisions of one action as they stood at `moment`, labelled when unprovable.

    A revision is known when its public time is at or before `moment`, or when the lake saw
    it on NSE by then. A later revision (or a withdrawal) with no public time may have been
    public before `moment`, unless the earlier revision was still served at or after it.
    """
    states = []
    for action, _ in built:
        state = known_by(action["source_available_at"], moment, action["first_seen_at"])
        notice_time = action["_notice_available_at"]
        if (
            state == "source_availability_unknown"
            and notice_time is not None
            and notice_time > moment
        ):
            state = "not_known_at"
        states.append(state)
    known = [i for i, s in enumerate(states) if s == "known"]
    if not known:
        if all(s == "not_known_at" for s in states):
            return []
        index = states.index("source_availability_unknown")
        label = "source_availability_unknown"
    else:
        index = known[-1]
        label = "known"
        later_unknown = any(s == "source_availability_unknown" for s in states[index + 1 :])
        if later_unknown and built[index][0]["last_seen_at"] < moment:
            label = "later_revision_time_unknown"
    kept = built[: index + 1]
    action = kept[-1][0]
    if action["superseded_at"] is not None and action["superseded_at"] > moment:
        action["superseded_at"] = None
    if action["withdrawn_at"] is not None and action["withdrawn_at"] > moment:
        action["withdrawn_at"] = None
        action["record_status"] = action["_live_status"]
        if label == "known" and action["last_seen_at"] < moment:
            label = "withdrawal_time_unknown"
    for earlier, _ in kept:
        earlier["known_at_status"] = "known"
    action["known_at_status"] = label
    return kept


def _close(a, b) -> bool:
    return a is not None and b is not None and math.isclose(float(a), float(b), rel_tol=1e-9)


def _agrees(fact, ex_date, components: list[Component]) -> bool:
    """Whether a corroborating fact names the same event with the same terms."""
    family = fact.get("family")
    if ex_date is not None and pd.Timestamp(fact.get("ex_date")) != ex_date:
        return False
    mine = [c for c in components if c.entitlement_type == family]
    if not mine:
        return False
    if family == "cash_dividend":
        stated = [c.cash_amount for c in mine if c.cash_amount is not None]
        return not stated or any(_close(a, fact.get("cash_amount")) for a in stated)
    if family in SHARE_EVENTS:
        stated = [c.new_shares / c.old_shares for c in mine if c.old_shares and c.new_shares]
        expected = float(fact.get("new_shares")) / float(fact.get("old_shares"))
        return not stated or any(_close(r, expected) for r in stated)
    return True


def _with_fact_terms(component: Component, facts: list) -> tuple[Component, str | None]:
    """Fill an unresolved component's terms from an agreeing, approved fact."""
    if component.status != "unresolved":
        return component, None
    for fact in facts:
        if fact.get("family") != component.entitlement_type:
            continue
        if component.entitlement_type == "cash_dividend":
            amount = float(fact.get("cash_amount"))
            return (
                replace(
                    component, status="supported", reason=None, cash_amount=amount, currency="INR"
                ),
                fact.fact_id,
            )
        if component.entitlement_type in SHARE_EVENTS:
            old, new = float(fact.get("old_shares")), float(fact.get("new_shares"))
            return (
                replace(component, status="supported", reason=None, old_shares=old, new_shares=new),
                fact.fact_id,
            )
    return component, None


def _revision_rows(chain, revision, notices, shared, parsed, links, moment):
    present = revision["rows"]
    first = present.iloc[0]
    sha = revision["sha"]
    aid = chain["action_id"]
    components = list(parsed[sha])
    subject = str(first["subject"])
    cancelled = bool(re.search(r"\bcancel", subject, re.IGNORECASE))
    revised = "revised" in subject.lower()
    ex_date = _date_or_none(first["ex_date"])

    relations = links.get(sha, [])
    corroborating = [f for f, relation in relations if relation == "corroborates"]
    contradicting = [f for f, relation in relations if relation == "contradicts"]
    fact_ids = sorted({f.fact_id for f, _ in relations})
    verification, override = "unverified", None
    if contradicting:
        verification = "contradicted"
    elif corroborating:
        if all(_agrees(f, ex_date, components) for f in corroborating):
            verification = "verified"
            if ex_date is None:
                ex_date = pd.Timestamp(corroborating[0].get("ex_date"))
        else:
            verification, override = "conflicting", "reviewed_terms_disagree"
    co_present_at = revision["co_present_at"]
    ambiguous = (
        co_present_at is not None
        and (moment is None or co_present_at <= moment)
        and verification != "verified"
    )
    if verification == "contradicted":
        live = "contradicted"
    elif ambiguous:
        live = "ambiguous"
    else:
        live = "cancelled" if cancelled else "active"
    anchor = _anchor(first) or (ex_date.date() if ex_date is not None else None)

    match = _match_notice(first, first["family"], notices, shared)
    announced = match["announced_at"] if match else None
    notice_time = announced if revision["number"] == 1 and not revised and not ambiguous else None
    available, basis = None, UNKNOWN
    if verification == "verified":
        timed = [f for f in corroborating if f.source_available_at is not None]
        if timed:
            earliest = min(timed, key=lambda f: f.source_available_at)
            if available is None or earliest.source_available_at < available:
                available = earliest.source_available_at
                basis = f"reviewed_fact:{earliest.fact_id}"
    if available is not None and available <= revision["first_seen"]:
        local, local_basis = available, basis
    else:
        local = revision["first_seen"]
        local_basis = "lake_first_seen" if revision["number"] == 1 else "lake_first_seen_correction"

    filled = []
    for component in components:
        if verification == "verified":
            component, _ = _with_fact_terms(component, corroborating)
        filled.append(component)
    if debt_trade_line(first["series"], first["reported_isin"]):
        filled = [replace(c, status="not_adjusted", reason="not_equity_trade_line") for c in filled]
    statuses = {c.status for c in filled}
    if ambiguous or verification == "conflicting" or anchor is None or ex_date is None:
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
        "record_sha256": [sha],
        "response_sha256": sorted(set(present["response_sha256"])),
        "first_seen_at": pd.Timestamp(revision["first_seen"]).isoformat(),
        "last_seen_at": pd.Timestamp(revision["last_seen"]).isoformat(),
        "fact_ids": fact_ids,
    }
    action = {
        "action_id": aid,
        "revision": revision["number"],
        "record_status": "withdrawn" if revision["withdrawn"] is not None else live,
        "_live_status": live,
        "_notice_available_at": notice_time,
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
        "original_description": subject,
        "provider": "nse",
        "provider_record_id": None,
        "assertion_id": assertion_id(sha),
        "link_basis": revision["link_basis"],
        "verification_status": verification,
        "fact_ids": json.dumps(fact_ids),
        "source_record_sha256": sha,
        "ex_date": ex_date,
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
        "withdrawn_at": revision["withdrawn"],
        "source_available_at": available,
        "source_availability_basis": basis,
        "known_at_status": None,
        "available_at": local,
        "availability_basis": local_basis,
        "source_url": first["source_url"],
        "response_sha256": first["response_sha256"],
        "parser_version": PARSER_VERSION,
        "lineage": json.dumps(lineage, sort_keys=True),
        "derivatives_note": DERIVATIVES_NOTE,
    }
    rights = []
    for index, component in enumerate(filled):
        state, reason = component.status, component.reason
        if verification == "conflicting" and state in ("supported", "unresolved"):
            state, reason = "unresolved", override
        elif ambiguous and state == "supported":
            state, reason = "unresolved", "same_key_assertions"
        elif state == "supported" and ex_date is None:
            state, reason = "unresolved", "missing_ex_date"
        rights.append(
            _entitlement(
                aid,
                revision["number"],
                index,
                component,
                state,
                reason,
                symbol=first["symbol"],
                series=first["series"],
                ex_date=ex_date,
                record_date=_date_or_none(first["record_date"]),
                provider="nse",
                assertion=assertion_id(sha),
                verification=verification,
                fact_ids=fact_ids,
                available=available,
                local=local,
            )
        )
    return action, rights


def debt_trade_line(series, isin) -> bool:
    """True for a record of a bond or debenture trade line served under an equity symbol.

    A bond series (`NON_EQUITY_SERIES`) is enough. A debt ISIN type counts only off the equity
    series, because the record's ISIN is not an event-time fact (see the module notes).
    """
    series = series.strip().upper() if isinstance(series, str) else ""
    if NON_EQUITY_SERIES.fullmatch(series):
        return True
    isin = isin.strip().upper() if isinstance(isin, str) else ""
    return series not in ("EQ", "BE", "BZ") and len(isin) == 12 and isin[7:9] in DEBT_ISIN_TYPES


def _entitlement(aid, revision, index, component, state, reason, **values) -> dict:
    ratio = (
        component.new_shares / component.old_shares
        if component.old_shares and component.new_shares
        else None
    )
    return {
        "entitlement_id": entitlement_id(aid, index, component.entitlement_type),
        "action_id": aid,
        "revision": revision,
        "component": index,
        "entitlement_type": component.entitlement_type,
        "status": state,
        "status_reason": reason,
        "dividend_kind": component.dividend_kind,
        "dividend_label": component.dividend_label,
        "symbol": values["symbol"],
        "series": values["series"],
        "instrument_id": None,
        "listing_id": None,
        "isin": None,
        "identity_basis": "unverified",
        "ex_date": values["ex_date"],
        "window_to": values.get("window_to"),
        "record_date": values["record_date"],
        "payment_date": None,
        "cash_amount": component.cash_amount,
        "currency": component.currency,
        "old_shares": component.old_shares,
        "new_shares": component.new_shares,
        "share_ratio": ratio,
        "terms": component.terms,
        "provider": values["provider"],
        "assertion_id": values["assertion"],
        "verification_status": values["verification"],
        "fact_ids": json.dumps(values["fact_ids"]),
        "source_available_at": values["available"],
        "known_at_status": None,
        "available_at": values.get("local", values["available"]),
        "record_status": None,
        "withdrawn_at": None,
    }


def _fact_rows(fact, missing: bool = False) -> tuple[dict, list[dict]]:
    """An approved fact as an action of its own (the provider never served it to this lake).

    `missing`: the fact corroborates assertions this lake never observed, so it is
    `conflicting` and unresolved rather than trusted on its own.
    """
    gap = fact.effect == "known_gap"
    family = fact.get("family")
    symbol = fact_symbol(fact)
    ex_date = pd.Timestamp(fact.get("window_from") if gap else fact.get("ex_date"))
    window_to = pd.Timestamp(fact.get("window_to")) if gap else None
    aid = "act_" + uuid.uuid5(NAMESPACE, f"fact|{fact.fact_id}").hex
    if gap:
        component = Component(family, "unresolved", "known_gap", terms=fact.get("terms"))
    elif family == "cash_dividend":
        kind = fact.get("dividend_kind") or "ordinary"
        component = Component(
            family,
            "supported",
            dividend_kind=kind,
            dividend_label=fact.get("dividend_label"),
            cash_amount=float(fact.get("cash_amount")),
            currency="INR",
            terms=fact.get("terms"),
        )
    elif family in SHARE_EVENTS:
        component = Component(
            family,
            "supported",
            old_shares=float(fact.get("old_shares")),
            new_shares=float(fact.get("new_shares")),
            terms=fact.get("terms"),
        )
    else:
        component = Component(family, "unresolved", "needs_reviewed_terms", terms=fact.get("terms"))
    verification = "known_gap" if gap else "verified"
    if missing and not gap:
        verification = "conflicting"
        component = replace(
            component, status="unresolved", reason="corroborated_assertion_not_observed"
        )
    action = {column: None for column in ACTION_COLUMNS}
    action.update(
        action_id=aid,
        revision=1,
        record_status="active",
        _live_status="active",
        processing_status="supported" if component.status == "supported" else "unresolved",
        action_type=family,
        symbol=symbol,
        series=fact.get("series"),
        reported_isin=fact.get("isin"),
        original_description=fact.get("terms"),
        provider=fact.get("provider"),
        assertion_id=fact.fact_id,
        link_basis="manifest_fact",
        verification_status=verification,
        fact_ids=json.dumps([fact.fact_id]),
        ex_date=ex_date,
        record_date=_date_or_none(fact.get("record_date")),
        timestamp_confidence=fact.source_availability_basis,
        source_available_at=fact.source_available_at,
        source_availability_basis=fact.source_availability_basis,
        available_at=fact.source_available_at,
        availability_basis=fact.source_availability_basis,
        parser_version=PARSER_VERSION,
        lineage=json.dumps({"fact_id": fact.fact_id, "fact_digest": fact.digest}, sort_keys=True),
        derivatives_note=DERIVATIVES_NOTE,
    )
    right = _entitlement(
        aid,
        1,
        0,
        component,
        component.status,
        component.reason,
        symbol=symbol,
        series=fact.get("series"),
        ex_date=ex_date,
        window_to=window_to,
        record_date=_date_or_none(fact.get("record_date")),
        provider=fact.get("provider"),
        assertion=fact.fact_id,
        verification=verification,
        fact_ids=[fact.fact_id],
        available=fact.source_available_at,
    )
    right["record_status"] = "active"
    return action, [right]


def _flag_unlinked_overlap(rights: list[dict], entitlements: list[dict], actions: list) -> None:
    """A fact not linked to an NSE assertion of the same event must not count it twice.

    When the provider also served an active, unlinked record of the same type on the same
    ex-date, both sides stay unresolved until a reviewer links them with `corroborates`.
    """
    for right in rights:
        if right["status"] != "supported":
            continue
        clashes = [
            e
            for e in entitlements
            if e["symbol"] == right["symbol"]
            and e["entitlement_type"] == right["entitlement_type"]
            and e["ex_date"] == right["ex_date"]
            and e["record_status"] == "active"
            and e["provider"] == "nse"
            and e["verification_status"] == "unverified"
        ]
        if not clashes:
            continue
        right["status"], right["status_reason"] = "unresolved", "unlinked_overlap"
        for e in clashes:
            e["status"], e["status_reason"] = "unresolved", "unlinked_overlap"
            e["verification_status"] = "conflicting"
        flagged = {e["action_id"] for e in clashes} | {right["action_id"]}
        for action in actions:
            if action["action_id"] in flagged:
                action["processing_status"] = "unresolved"
                action["verification_status"] = "conflicting"
