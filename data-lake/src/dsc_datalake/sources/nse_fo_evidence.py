"""Hand-reviewed, dated NSE F&O circular evidence for contract terms.

Every entry was read from the cited circular, whose SHA-256 was recorded at review time, and
quotes the sentence it relies on. The entries explain or cross-check what NSE's dated contract
files show; they never replace a file observation and never fill a term no file published.

This is a reviewed *sample*, not an audit of every F&O circular. Stock lot revisions (per-stock
annexure spreadsheets), most stock corporate-action adjustments, weekly option cycles and the
2026 closing-auction expiry cutoffs are not reviewed. A change in the files without a matching
entry is reported as `unexplained`, which means "not reviewed", not "wrong". Editing this module
changes interpretation: bump FO_EVIDENCE_VERSION so pins made under another version refuse to
read instead of silently re-interpreting.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from dsc_datalake.sources.nse_calendar_evidence import Circular

FO_EVIDENCE_VERSION = "2026-10-19.1"
REVIEWED_FROM = date(2024, 2, 5)
"""First contract-master file date sampled from NSE's archive; earlier sampled dates are 404."""
REVIEWED_THROUGH = date(2026, 10, 19)


def _c(number: int, published: str, sha256: str, extension: str = "pdf") -> Circular:
    return Circular(
        f"NSE/FAOP/{number}", date.fromisoformat(published), f"FAOP{number}.{extension}", sha256
    )


BANKNIFTY_WEDNESDAY = _c(
    60011, "2023-12-28", "b93ce326b285b7054e2e50a85dc8f733f1c895b1418661e06a4ba9b3074473a6"
)
INDEX_LOTS_APR_2024 = _c(
    61415, "2024-04-02", "463b464c998fa067248b6ee9f8be27824722ab9b3795870d4e5f1a27f4ce4a7c"
)
STOCK_LOTS_NOV_2024 = _c(
    64286, "2024-09-30", "3c15584c20997452a2c8c44370753fd19baaebf50c08d5229a639339d2d441dd", "zip"
)
WEEKLY_DISCONTINUED = _c(
    64506, "2024-10-10", "13b598421584961674cf54ddbd88df20cb3720495a414a596bc2698b2b412e72"
)
RELIANCE_BONUS = _c(
    64621, "2024-10-18", "1c2018faa88f9eca3ef9cb98b11553de2c477f061414a83824ca7b27c46e3810"
)
INDEX_CONTRACT_SIZE_NOV_2024 = _c(
    64625, "2024-10-18", "ee1169239eed9cc06519537c6af53751e031903fe709b2bf296283412dc028f8"
)
INDEX_CONTRACT_SIZE_CORRIGENDUM = _c(
    64672, "2024-10-22", "fa6bbc5017b3c4542b4515ba3923aa6516c45c897352729e3aca16c4361a97c9"
)
RELIANCE_BONUS_STRIKES = _c(
    64728, "2024-10-25", "ea5145d24a6befb2e3fbacbf117394c096158af001c051f9aad99cfefde66ff6"
)
RELIANCE_BONUS_CORRIGENDUM = _c(
    64741, "2024-10-28", "41b1f67f7fcfad0745960f5a260b97a2aca6d8f5e6e1614865b516fb7b1ca9f5"
)
INDEX_EXPIRY_JAN_2025 = _c(
    65336, "2024-11-29", "54371bb2fa00744fb4d6c12b0ab513769b00591da003ac763726febf65962b2a"
)
MONDAY_EXPIRY_PROPOSED = _c(
    66938, "2025-03-04", "fd8611c1b3e4eedff6f3c93e3106c62b0043e7247d1df5832f3b51aca59a74f4"
)
MONDAY_EXPIRY_DEFERRED = _c(
    67338, "2025-03-27", "a24d8822d15e16044c0d42efdbdda764a0608442dc4c82f995426fdeb450c14a"
)
INDEX_LOTS_APR_2025 = _c(
    67372, "2025-03-28", "d001ec91677b0904daaace74da3c68e98e8694759f5d98ea3661c6557906ba35"
)
TUESDAY_EXPIRY = _c(
    68685, "2025-06-23", "8f7992ca6d069447cd41559c6f2c2867effc8baf7524bf2bde03714a8a1e0722"
)
TUESDAY_EXPIRY_UPDATE = _c(
    68747, "2025-06-25", "e1b56024a511135ffd5c6c3c097881dd0ac2c37b15b5f61e94fe84e51cf66762"
)
INDEX_LOTS_OCT_2025 = _c(
    70616, "2025-10-03", "0718cf0cc7e6c74105dc946497369270fca807f59912586560c9552cad8050ef"
)

REVIEWED_CIRCULARS = (
    BANKNIFTY_WEDNESDAY,
    INDEX_LOTS_APR_2024,
    STOCK_LOTS_NOV_2024,
    WEEKLY_DISCONTINUED,
    RELIANCE_BONUS,
    INDEX_CONTRACT_SIZE_NOV_2024,
    INDEX_CONTRACT_SIZE_CORRIGENDUM,
    RELIANCE_BONUS_STRIKES,
    RELIANCE_BONUS_CORRIGENDUM,
    INDEX_EXPIRY_JAN_2025,
    MONDAY_EXPIRY_PROPOSED,
    MONDAY_EXPIRY_DEFERRED,
    INDEX_LOTS_APR_2025,
    TUESDAY_EXPIRY,
    TUESDAY_EXPIRY_UPDATE,
    INDEX_LOTS_OCT_2025,
)

# ----- Index underlyings -----


@dataclass(frozen=True)
class IndexUnderlying:
    symbol: str
    """NSE's F&O symbol for the index, as published in FUTIDX/OPTIDX rows."""
    name: str
    evidence: Circular


INDEX_UNDERLYINGS = {
    symbol: IndexUnderlying(symbol, name, INDEX_CONTRACT_SIZE_NOV_2024)
    for symbol, name in [
        ("NIFTY", "Nifty 50"),
        ("BANKNIFTY", "Nifty Bank"),
        ("FINNIFTY", "Nifty Financial Services"),
        ("MIDCPNIFTY", "Nifty Midcap Select"),
        ("NIFTYNXT50", "Nifty Next 50"),
    ]
}
"""Index symbols and names as tabulated in NSE/FAOP/64625. Other FUTIDX/OPTIDX symbols still get
an ID from the same namespace but are labelled `unreviewed_index_symbol`."""

# ----- Contract value per quoted price unit -----

VALUE_PER_PRICE_UNIT = {
    "index": (
        (
            INDEX_LOTS_APR_2024,
            "For the purpose of the computation of contract value, the average closing price of "
            "the underlying index has been taken (lot size x index price)",
        ),
        (
            INDEX_CONTRACT_SIZE_NOV_2024,
            "an index derivative contract shall have a value not less than Rs. 15 lakhs ... the "
            "contract value ... is within Rs. 15 lakhs to Rs. 20 lakhs (lot size x index price)",
        ),
    ),
    "stock": (
        (
            STOCK_LOTS_NOV_2024,
            "derivative contract size ... computed from the average closing price of the "
            "underlying (lot size x share price)",
        ),
    ),
}
"""INR 1 per 1.00 of quoted price per underlying unit: contract value = price x market lot. NSE's
contract files leave their multiplier field blank, so the market lot is the only quantity and is
never multiplied by a second factor. Applied only to file observations in the reviewed window."""

# ----- Lot-size revisions -----


@dataclass(frozen=True)
class LotRevision:
    """A dated change of market lot for one index, and which contracts carry which lot.

    From session `new_contracts_from` on, a contract expiring on or after `expiries_from` has
    `new_lot` if it started (contract-file start date) on or after `new_contracts_from`, or once
    the session is after `existing_from_eod`; otherwise `old_lot`. A contract expiring earlier
    keeps `old_lot`, unless `any_expiry` says new contracts get `new_lot` whatever their expiry.
    """

    underlying: str
    old_lot: int
    new_lot: int
    expiries_from: date
    new_contracts_from: date
    existing_from_eod: date | None
    any_expiry: bool
    circular: Circular
    excerpt: str

    def expected_lot(self, expiry: date, start: date | None, session: date) -> int | None:
        """The lot this revision implies, or None before it applies or when it can't tell."""
        if session < self.new_contracts_from:
            return None
        if expiry < self.expiries_from and not self.any_expiry:
            return self.old_lot
        if (
            expiry >= self.expiries_from
            and self.existing_from_eod is not None
            and session > self.existing_from_eod
        ):
            return self.new_lot
        if start is None:
            return None
        return self.new_lot if start >= self.new_contracts_from else self.old_lot


_APR_2024 = (
    "All contracts i.e. weekly, monthly, quarterly, and half yearly expires available for trading "
    "from trade date of April 26, 2024, onwards will be with the revised market lot size."
)
_NOV_2024 = (
    "effective for all new index derivatives contracts ... introduced from November 20, 2024 ... "
    "existing weekly and monthly expiry contracts will continue with the existing lot size till "
    "its respective expiry date. ... quarterly and half yearly ... transitioned to the new lot "
    "size on December 24, 2024, end of the day for BANKNIFTY and December 26, 2024, end of the "
    "day for NIFTY."
)
_APR_2025 = (
    "no revision in market lot of existing monthly expiries, expiring on April 24, 2025, May 29, "
    "2025, and June 26, 2025 ... All quarterly contracts available for trading from trade date of "
    "April 25, 2025, onwards will be with the revised market lot size."
)
_OCT_2025 = (
    "effect from October28, 2025 (EOD). The existing lot size will be applicable for weekly and "
    "monthly contracts till December 30,2025 expiry date. Lot size of existing quarterly and half "
    "yearly contracts will be revised on 30-Dec-2025 EOD."
)

LOT_REVISIONS = (
    LotRevision(
        "NIFTY", 50, 25, date(2024, 4, 26), date(2024, 4, 26), date(2024, 4, 25), False,
        INDEX_LOTS_APR_2024, _APR_2024,
    ),
    LotRevision(
        "FINNIFTY", 40, 25, date(2024, 7, 24), date(2024, 4, 26), None, False, INDEX_LOTS_APR_2024,
        "There is no revision in market lot of weekly contracts with expiry date up to July 23, "
        "2024. The first monthly expiry contract to have revised market lot will be July 2024",
    ),
    LotRevision(
        "MIDCPNIFTY", 75, 50, date(2024, 7, 23), date(2024, 4, 26), None, False,
        INDEX_LOTS_APR_2024,
        "There is no revision in market lot of weekly contracts with expiry date up to July 22, "
        "2024. The first monthly expiry contract to have revised market lot will be July 2024",
    ),
    # New contracts from 20-Nov-2024 take the new lot whatever their expiry (the first revised
    # NIFTY weekly expired 2-Jan-2025). The January 2025 monthlies, re-dated to 30-Jan-2025 by
    # NSE/FAOP/65336, are existing contracts and kept the old lot.
    *(
        LotRevision(
            symbol, old, new, date(2025, 1, 31), date(2024, 11, 20), eod, True,
            INDEX_CONTRACT_SIZE_NOV_2024, _NOV_2024,
        )
        for symbol, old, new, eod in [
            ("NIFTY", 25, 75, date(2024, 12, 26)),
            ("BANKNIFTY", 15, 30, date(2024, 12, 24)),
            ("FINNIFTY", 25, 65, None),
            ("MIDCPNIFTY", 50, 120, None),
            ("NIFTYNXT50", 10, 25, None),
        ]
    ),
    LotRevision(
        "BANKNIFTY", 30, 35, date(2025, 7, 1), date(2025, 4, 25), date(2025, 4, 24), False,
        INDEX_LOTS_APR_2025, _APR_2025,
    ),
    LotRevision(
        "MIDCPNIFTY", 120, 140, date(2025, 7, 1), date(2025, 4, 25), date(2025, 4, 24), False,
        INDEX_LOTS_APR_2025, _APR_2025,
    ),
    *(
        LotRevision(
            symbol, old, new, date(2025, 12, 31), date(2025, 10, 29), date(2025, 12, 30), False,
            INDEX_LOTS_OCT_2025, _OCT_2025,
        )
        for symbol, old, new in [
            ("NIFTY", 75, 65),
            ("BANKNIFTY", 35, 30),
            ("FINNIFTY", 65, 60),
            ("MIDCPNIFTY", 140, 120),
        ]
    ),
)  # fmt: skip

# ----- Corporate-action contract adjustments -----


@dataclass(frozen=True)
class ContractAdjustment:
    """NSE's F&O adjustment for a corporate action: every contract on the symbol, from one session.

    Strikes are divided by `strike_divisor` (then rounded to the tick by NSE) and the lot becomes
    `new_lot`; contract tokens are kept. Only NSE's published terms are used, never a factor
    derived from the underlying's adjusted price.
    """

    underlying: str
    action: str
    effective_session: date
    strike_divisor: int
    old_lot: int
    new_lot: int
    circulars: tuple[Circular, ...]
    excerpt: str


CONTRACT_ADJUSTMENTS = (
    ContractAdjustment(
        "RELIANCE",
        "bonus 1:1",
        date(2024, 10, 28),
        2,
        250,
        500,
        (RELIANCE_BONUS, RELIANCE_BONUS_STRIKES, RELIANCE_BONUS_CORRIGENDUM),
        "Ratio 1:1; Ex-date & effective date October 28, 2024; Adjustment factor 2; Adjusted "
        "revised market lot 500; Revised option strike prices Annexure-1 (e.g. 2200.00 -> 1100.00)",
    ),
)

# ----- Expiry-day revisions of existing contracts -----


@dataclass(frozen=True)
class ExpiryRevision:
    """Existing contracts re-dated at one end of day; the next session trades the new expiry."""

    underlyings: tuple[str, ...]
    """Symbols, or ("*stock",) for every stock contract."""
    eod: date
    new_weekday: int
    expiries_after: date | None
    """Only contracts whose old expiry is after this date are re-dated."""
    circular: Circular
    status: str
    """"in_force" or "deferred" (never applied)."""
    excerpt: str


EXPIRY_REVISIONS = (
    ExpiryRevision(
        ("BANKNIFTY",),
        date(2024, 2, 29),
        2,
        date(2024, 2, 29),
        BANKNIFTY_WEDNESDAY,
        "in_force",
        "Expiry day of all existing contracts available for trading on March 01, 2024 will be "
        "preponed from February 29, 2024 end of the day",
    ),
    ExpiryRevision(
        ("BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "NIFTYNXT50"),
        date(2025, 1, 1),
        3,
        date(2025, 1, 1),
        INDEX_EXPIRY_JAN_2025,
        "in_force",
        "Expiry day for all existing contracts will be revised to New Expiry Day on January 01, "
        "2025 (EOD)",
    ),
    ExpiryRevision(
        ("NIFTY", "BANKNIFTY"),
        date(2025, 7, 31),
        1,
        date(2025, 8, 31),
        TUESDAY_EXPIRY_UPDATE,
        "in_force",
        "Expiry day of existing long dated option contracts in NIFTY & BANKNIFTY (i.e. September "
        "2025 expiry and onwards) shall be modified ... on July 31, 2025 EOD",
    ),
    ExpiryRevision(
        ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "NIFTYNXT50", "*stock"),
        date(2025, 8, 28),
        1,
        date(2025, 8, 31),
        TUESDAY_EXPIRY,
        "in_force",
        "Expiry day for all existing contracts will be revised to New Expiry Day on August 28, "
        "2025 (EOD)",
    ),
    ExpiryRevision(
        ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "NIFTYNXT50", "*stock"),
        date(2025, 4, 3),
        0,
        None,
        MONDAY_EXPIRY_PROPOSED,
        "deferred",
        "implementation of this circular is deferred until further notice (NSE/FAOP/67338)",
    ),
)

# ----- Monthly futures expiry-day rules -----


@dataclass(frozen=True)
class ExpiryDayRule:
    """Monthly futures expire on the last `weekday` of the expiry month, before holiday moves.

    The rule reaches futures expiring in or after `months_from` as observed on sessions after
    `observed_after_eod`. The latest matching entry wins; a deferred circular is never an entry.
    """

    scope: str
    """An index symbol, or "*stock" for every stock future."""
    weekday: int
    months_from: date | None
    observed_after_eod: date | None
    circular: Circular
    excerpt: str


_THURSDAY_2025 = "Current Expiry Day ... Last Thursday of expiry month (NSE/FAOP/68685, June 2025)"
EXPIRY_DAY_RULES = (
    ExpiryDayRule("NIFTY", 3, None, None, TUESDAY_EXPIRY, _THURSDAY_2025),
    ExpiryDayRule(
        "NIFTY", 1, date(2025, 9, 1), date(2025, 6, 26), TUESDAY_EXPIRY_UPDATE,
        "Newly generated contracts with expiry falling on/after September 01, 2025 shall be "
        "introduced with revised expiry day (i.e. Tuesday) effective from June 26, 2025 EOD",
    ),
    ExpiryDayRule(
        "BANKNIFTY", 3, None, None, BANKNIFTY_WEDNESDAY,
        "Change of BANKNIFTY Monthly and Quarterly Contract cycle expiry day from existing THURSDAY",
    ),
    ExpiryDayRule(
        "BANKNIFTY", 2, date(2024, 3, 1), date(2024, 2, 29), BANKNIFTY_WEDNESDAY,
        "to WEDNESDAY effective from trade date March 01, 2024",
    ),
    ExpiryDayRule(
        "BANKNIFTY", 3, date(2025, 1, 1), date(2025, 1, 1), INDEX_EXPIRY_JAN_2025,
        "BANKNIFTY monthly & quarterly contracts: Last Wednesday -> Last Thursday of expiry month",
    ),
    ExpiryDayRule(
        "BANKNIFTY", 1, date(2025, 9, 1), date(2025, 6, 26), TUESDAY_EXPIRY_UPDATE,
        "Newly generated contracts with expiry falling on/after September 01, 2025 ... Tuesday",
    ),
    ExpiryDayRule("*stock", 3, None, None, TUESDAY_EXPIRY, _THURSDAY_2025),
    ExpiryDayRule(
        "*stock", 1, date(2025, 9, 1), date(2025, 6, 26), TUESDAY_EXPIRY_UPDATE,
        "Stocks All Monthly contracts: Last Thursday -> Last Tuesday of expiry month",
    ),
)  # fmt: skip


def expiry_day_rule(
    underlying: str, underlying_kind: str, expiry: date, session: date
) -> ExpiryDayRule | None:
    """The reviewed monthly-futures rule for a contract observed on `session`, or None."""
    scope = "*stock" if underlying_kind == "stock" else underlying
    month = expiry.replace(day=1)
    rules = [
        r
        for r in EXPIRY_DAY_RULES
        if r.scope == scope
        and (r.months_from is None or month >= r.months_from)
        and (r.observed_after_eod is None or session > r.observed_after_eod)
    ]
    if not rules:
        return None
    return max(rules, key=lambda r: (r.observed_after_eod or date.min, r.months_from or date.min))


def in_scope(revision: ExpiryRevision, underlying: str, underlying_kind: str) -> bool:
    return underlying in revision.underlyings or (
        underlying_kind == "stock" and "*stock" in revision.underlyings
    )
