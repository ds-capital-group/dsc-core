"""Hand-reviewed, dated NSE circular evidence for the exchange calendar.

NSE's holiday master lists declared holidays. Session hours, weekend and Muhurat sessions and
short-notice holidays are announced by circulars, which have no machine-readable feed. Every
entry here was read from the cited circular, whose SHA-256 was recorded at review time.

Exceptions (special sessions, changed hours, late or cancelled holidays) were reviewed for every
NSE circular whose subject matched session keywords between EXCEPTIONS_REVIEWED_FROM and
EXCEPTIONS_REVIEWED_THROUGH. 2019-2023 also had a wider second pass over every CM, F&O and
member-services subject. Before the window only the notices listed in UNREVIEWED_NOTICES are
known, without their timings, and weekends stay unknown. Extend the window only after
re-auditing the circular index, then bump EVIDENCE_VERSION. Who does that is an open ownership
decision (docs/catalogue.md#ownership-and-permitted-use).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, time

ARCHIVE = "https://nsearchives.nseindia.com/content/circulars/"
EVIDENCE_VERSION = "2026-12-16.1"
EXCEPTIONS_REVIEWED_FROM = date(2019, 1, 1)
EXCEPTIONS_REVIEWED_THROUGH = date(2026, 12, 16)
SEGMENTS = ("CM", "FO")
"""CM: equities (capital market). FO: equity index and stock futures and options."""


@dataclass(frozen=True)
class Circular:
    ref: str
    published: date
    """The circular's own date. Its publication time of day is not known."""
    file: str
    sha256: str | None
    """Hash of the archived file at review time; None when only the index entry was reviewed."""

    @property
    def url(self) -> str:
        return ARCHIVE + self.file


@dataclass(frozen=True)
class HoursRule:
    """Regular session hours for one segment from `effective_from` until the next rule."""

    segment: str
    effective_from: date
    open: time
    close: time
    evidence: tuple[Circular, ...]
    note: str | None = None


@dataclass(frozen=True)
class SpecialSession:
    """A session on a day the regular calendar would not open, or with its own timings."""

    day: date
    segment: str
    kind: str
    """"special" (weekend/exceptional live session) or "muhurat"."""
    name: str
    open: time
    close: time
    breaks: str | None
    announced: Circular
    """First circular establishing that the session would happen."""
    timings: Circular
    """Circular giving the final timings; may be later than `announced`."""


@dataclass(frozen=True)
class LateHoliday:
    """A trading holiday notified after that year's annual holiday list."""

    day: date
    segment: str
    name: str
    evidence: Circular


@dataclass(frozen=True)
class LateOpening:
    """A day the annual list closed that a later circular reopened for trading."""

    day: date
    segment: str
    evidence: Circular


@dataclass(frozen=True)
class InstrumentSession:
    """Extra hours for named instruments only; the segment's regular session is unchanged."""

    day: date
    segment: str
    note: str
    evidence: Circular


@dataclass(frozen=True)
class AnnualList:
    """The annual trading-holiday circular for one segment, with the dates it listed."""

    year: int
    segment: str
    circular: Circular
    days: frozenset[date]


@dataclass(frozen=True)
class ExceptionNotice:
    """A pre-window circular index entry whose timings were not reviewed."""

    day: date
    segments: tuple[str, ...]
    kind: str
    """"muhurat", "special_session" or "extended_session"."""
    circular: Circular


def _c(ref: str, published: str, file: str, sha256: str | None) -> Circular:
    return Circular(ref, date.fromisoformat(published), file, sha256)


# ----- Regular hours -----

CM_2009_HOURS = _c(
    "NSE/CMTR/13705",
    "2009-12-16",
    "cmtr13705.pdf",
    "4ff911b3b5190a76fb57eb2a3c94f1a8456d76c719b629a2a8fff557309d75ab",
)
CM_PRE_OPEN_2010 = _c(
    "NSE/CMTR/15981",
    "2010-10-12",
    "cmtr15981.zip",
    "5057dea29a11961eaebda7eafe6ca31e02801a7de66739e5551babd921d40ebd",
)
FO_2009_HOURS = _c(
    "NSE/FAOP/13704",
    "2009-12-16",
    "faop13704.pdf",
    "70818ee6fe919cb16d18621f1b62f0e88029f363f3bfb1baf3d7079ef74ce3bd",
)
FO_OPEN_2010 = _c(
    "NSE/FAOP/15999",
    "2010-10-13",
    "faop15999.pdf",
    "f97261e32a7e4bd40ba7f13898649799536a30a40821c669b4f9fa0544670341",
)
CM_CAS_MODALITIES = _c(
    "NSE/CMTR/74466",
    "2026-05-29",
    "CMTR74466.zip",
    "11bbe31123cfcb3e8fbd269cc0e2a9f2eed39ca198cb1ff6d41d6bf76b3e4b9d",
)
FO_CAS_HOURS = _c(
    "NSE/FAOP/74467",
    "2026-05-29",
    "FAOP74467.zip",
    "8dc986de0e91e0e9784dc0dd3740c09a4ddb1f5cb1ce97dc9940b17de587bbcc",
)
CAS_GO_LIVE = _c(
    "NSE/CMTR/75479",
    "2026-07-30",
    "CMTR75479.pdf",
    "17e415f619be6a132f86a4edbc127412f44e90f87e838151d86484e2204022c1",
)
CAS_REVIEW_2026 = _c(
    "NSE/CMTR/76963",
    "2026-10-16",
    "CMTR76963.zip",
    "efca3ac6aee4bfb755cb3a4c7fab7c9271ed614f5d04df93fcbbac6bf63840f8",
)

CM_CAS_REVIEW_LIVE = _c(
    "NSE/CMTR/77754",
    "2026-12-03",
    "CMTR77754.pdf",
    "16b68026f1561bcbab2fe69beb0a73a7f1150c3a1bdc6c438a75e75308b7a440",
)
FO_CAS_REVIEW_LIVE = _c(
    "NSE/FAOP/77753",
    "2026-12-03",
    "FAOP77753.pdf",
    "e8ab1df6f0abc90fc4a16f156563924a6e5b381dd01947ade29fa5a36edc9c97",
)

HOURS_RULES = (
    HoursRule(
        "CM", date(2010, 10, 18), time(9, 15), time(15, 30), (CM_PRE_OPEN_2010, CM_2009_HOURS)
    ),
    HoursRule(
        "CM",
        date(2026, 8, 3),
        time(9, 15),
        time(15, 35),
        (CM_CAS_MODALITIES, CAS_GO_LIVE),
        "Closing auction 15:15-15:35 for derivative-eligible stocks; continuous trading in "
        "other stocks ends 15:30",
    ),
    HoursRule(
        "CM",
        date(2026, 12, 7),
        time(9, 15),
        time(15, 40),
        (CAS_REVIEW_2026, CM_CAS_REVIEW_LIVE),
        "Closing auction 15:30-15:40 (random close) after continuous trading ends 15:30; live "
        "from 7 December per NSE/CMTR/77754. Operating guideline NSE/CMTR/77355 (zip) not opened",
    ),
    HoursRule("FO", date(2010, 10, 18), time(9, 15), time(15, 30), (FO_OPEN_2010, FO_2009_HOURS)),
    HoursRule("FO", date(2026, 8, 3), time(9, 15), time(15, 40), (FO_CAS_HOURS, CAS_GO_LIVE)),
    HoursRule(
        "FO",
        date(2026, 12, 7),
        time(9, 15),
        time(15, 45),
        (CAS_REVIEW_2026, FO_CAS_REVIEW_LIVE),
        "Live from 7 December per NSE/FAOP/77753; expiring index contracts stop at 15:30 on "
        "their expiry day. Operating guideline NSE/FAOP/77356 (zip) not opened",
    ),
)

# ----- Annual holiday lists (reviewed window) -----


def _days(*values: str) -> frozenset[date]:
    return frozenset(date.fromisoformat(value) for value in values)


_LIST_2024 = _days(
    "2024-01-26", "2024-03-08", "2024-03-25", "2024-03-29", "2024-04-11", "2024-04-17",
    "2024-05-01", "2024-06-17", "2024-07-17", "2024-08-15", "2024-10-02", "2024-11-01",
    "2024-11-15", "2024-12-25", "2024-04-14", "2024-04-21", "2024-09-07", "2024-10-12",
    "2024-11-02",
)  # fmt: skip
_LIST_2025 = _days(
    "2025-02-26", "2025-03-14", "2025-03-31", "2025-04-10", "2025-04-14", "2025-04-18",
    "2025-05-01", "2025-08-15", "2025-08-27", "2025-10-02", "2025-10-21", "2025-10-22",
    "2025-11-05", "2025-12-25", "2025-01-26", "2025-04-06", "2025-06-07", "2025-07-06",
)  # fmt: skip
_LIST_2026 = _days(
    "2026-01-26", "2026-03-03", "2026-03-26", "2026-03-31", "2026-04-03", "2026-04-14",
    "2026-05-01", "2026-05-28", "2026-06-26", "2026-09-14", "2026-10-02", "2026-10-20",
    "2026-11-10", "2026-11-24", "2026-12-25", "2026-02-15", "2026-03-21", "2026-08-15",
    "2026-11-08",
)  # fmt: skip

_LIST_2019 = _days(
    "2019-03-04", "2019-03-21", "2019-04-17", "2019-04-19", "2019-05-01", "2019-06-05",
    "2019-08-12", "2019-08-15", "2019-09-02", "2019-09-10", "2019-10-02", "2019-10-08",
    "2019-10-28", "2019-11-12", "2019-12-25", "2019-01-26", "2019-04-13", "2019-04-14",
    "2019-10-27",
)  # fmt: skip
_LIST_2020 = _days(
    "2020-02-21", "2020-03-10", "2020-04-02", "2020-04-06", "2020-04-10", "2020-04-14",
    "2020-05-01", "2020-05-25", "2020-10-02", "2020-11-16", "2020-11-30", "2020-12-25",
    "2020-01-26", "2020-08-01", "2020-08-15", "2020-08-22", "2020-08-30", "2020-10-25",
    "2020-11-14",
)  # fmt: skip
_LIST_2021 = _days(
    "2021-01-26", "2021-03-11", "2021-03-29", "2021-04-02", "2021-04-14", "2021-04-21",
    "2021-05-13", "2021-07-21", "2021-08-19", "2021-09-10", "2021-10-15", "2021-11-04",
    "2021-11-05", "2021-11-19", "2021-04-25", "2021-05-01", "2021-08-15", "2021-10-02",
    "2021-12-25",
)  # fmt: skip
_LIST_2022 = _days(
    "2022-01-26", "2022-03-01", "2022-03-18", "2022-04-14", "2022-04-15", "2022-05-03",
    "2022-08-09", "2022-08-15", "2022-08-31", "2022-10-05", "2022-10-24", "2022-10-26",
    "2022-11-08", "2022-04-10", "2022-05-01", "2022-07-10", "2022-10-02", "2022-12-25",
)  # fmt: skip
_LIST_2023 = _days(
    "2023-01-26", "2023-03-07", "2023-03-30", "2023-04-04", "2023-04-07", "2023-04-14",
    "2023-05-01", "2023-06-28", "2023-08-15", "2023-09-19", "2023-10-02", "2023-10-24",
    "2023-11-14", "2023-11-27", "2023-12-25", "2023-02-18", "2023-04-22", "2023-07-29",
    "2023-11-12",
)  # fmt: skip
_ANNUAL_2019_2023 = [
    (2019, _LIST_2019, "39612", "39613", "2018-12-07", "3fe8f7356085b75a14efec16e765216d09b99be6f00ff2305d813a864394ab88", "5ef09a535b2502fbefd6ddbac24c3ff6302f08361dc82b2806cb293391922aa3"),
    (2020, _LIST_2020, "42877", "42878", "2019-12-11", "635535e35ddc37e79b188d9f21409210cfdef00f44cde1cb980c4f64ed005eaf", "099ba0e5149c77ada93a97b3f1cf30f5b9e5cc06b56618cb0fe25ea84a9b3e83"),
    (2021, _LIST_2021, "46623", "46625", "2020-12-11", "3c922e234ad2cbe8320cc34507e281477e0ce273ba9ee39d73da2a49d5629add", "dbaa2c14d720bf4902dc1a286d6972ae245b261d75582ea5927b7fcd435b8ca1"),
    (2022, _LIST_2022, "50560", "50561", "2021-12-10", "731a4f0f3b3633e53ff344ffda23dab0277c4a6608f5a6da8874f931c9be4ead", "8f86da811cd7eb59a4c376e729d87ea55f0051834ce36f715c7f30d082fba8d7"),
    (2023, _LIST_2023, "54757", "54759", "2022-12-08", "035ea9a4178e322549b87c6d72f7fc74c7cec06e2d6074c01ac2a7e6a5a7b621", "a371ae8764cf270e563335a3240a75ecdcc4cecfbb17495788828e6c77024e2e"),
]  # fmt: skip

ANNUAL_LISTS = (
    *(
        AnnualList(
            year,
            segment,
            _c(f"NSE/{dept}/{number}", published, f"{dept}{number}.pdf", sha),
            days,
        )
        for year, days, cm, fo, published, cm_sha, fo_sha in _ANNUAL_2019_2023
        for segment, dept, number, sha in [("CM", "CMTR", cm, cm_sha), ("FO", "FAOP", fo, fo_sha)]
    ),
    AnnualList(
        2024,
        "CM",
        _c(
            "NSE/CMTR/59722",
            "2023-12-12",
            "CMTR59722.pdf",
            "7157229ba94c179d280dd0d732da56d0992c482e862fac72d9d3879626c77c8a",
        ),
        _LIST_2024,
    ),
    AnnualList(
        2024,
        "FO",
        _c(
            "NSE/FAOP/59723",
            "2023-12-12",
            "FAOP59723.pdf",
            "f05edc1dbb8943895f2e2675bb4ca0dfd17538ebb5ca2bb42fad8b6c4607f6e0",
        ),
        _LIST_2024,
    ),
    AnnualList(
        2025,
        "CM",
        _c(
            "NSE/CMTR/65587",
            "2024-12-13",
            "CMTR65587.pdf",
            "1e0f85615fbbcde9243dd6cafbbad4d9b581b8d2467fd9e27c0a4fe42a720c7d",
        ),
        _LIST_2025,
    ),
    AnnualList(
        2025,
        "FO",
        _c(
            "NSE/FAOP/65588",
            "2024-12-13",
            "FAOP65588.pdf",
            "e359379d4d7bc0296cea9b9bb1deda6d8460957cf49209208525da5a25ed7629",
        ),
        _LIST_2025,
    ),
    AnnualList(
        2026,
        "CM",
        _c(
            "NSE/CMTR/71775",
            "2025-12-12",
            "CMTR71775.pdf",
            "aa97e0afc0ce394097f2fc62631c68e3c2e4c7c23541ed35f21d9fc06b0dcacb",
        ),
        _LIST_2026,
    ),
    AnnualList(
        2026,
        "FO",
        _c(
            "NSE/FAOP/71777",
            "2025-12-12",
            "FAOP71777.pdf",
            "5a2079cd78b2e6b536ef0d28300e63b645721bed22cc82a91facf5945f3296ea",
        ),
        _LIST_2026,
    ),
)

# ----- Late holidays (reviewed window) -----

_LATE = [
    ("2019-04-29", "Parliamentary Elections", "CM", "NSE/CMTR/40536", "2019-03-26", "CMTR40536.pdf", "0ffd5d5c6f2e967947b0fafc45f285c2eff70abbde138b06e35d4ac8169ebc65"),
    ("2019-04-29", "Parliamentary Elections", "FO", "NSE/FAOP/40537", "2019-03-26", "FAOP40537.pdf", "280cb6d14799a9b969eae446d5d7582ca785fc7679551d19ce3da7b28c49d3bc"),
    ("2019-10-21", "Assembly Elections in Maharashtra", "CM", "NSE/MSD/42319", "2019-10-07", "MSD42319.pdf", "bc49d7698fefa2b9ed3a5fbb2477dd74e5ed04dc69cec3ff5e9aca074fcc1b8a"),
    ("2019-10-21", "Assembly Elections in Maharashtra", "FO", "NSE/MSD/42319", "2019-10-07", "MSD42319.pdf", "bc49d7698fefa2b9ed3a5fbb2477dd74e5ed04dc69cec3ff5e9aca074fcc1b8a"),
    ("2023-06-29", "Bakri Id (moved from 28-Jun)", "CM", "NSE/CMTR/57285", "2023-06-27", "CMTR57285.zip", "3fb71dc522449ca306e0e947f56cfba9e41016a54042689659bc85d35f38615d"),
    ("2023-06-29", "Bakri Id (moved from 28-Jun)", "FO", "NSE/FAOP/57286", "2023-06-27", "FAOP57286.zip", "e6fe044201a8de77dd9dbdcb9c11d2566d1982406edf786d80badc5498946ae4"),
    ("2024-01-22", "Special Holiday (Negotiable Instruments Act)", "CM", "NSE/CMTR/60338", "2024-01-19", "CMTR60338.zip", "c70a96e353be65fa1905057300ddd0cb8823fb8398bb3b9e13d95fbe166888b2"),
    ("2024-01-22", "Special Holiday (Negotiable Instruments Act)", "FO", "NSE/FAOP/60337", "2024-01-19", "FAOP60337.zip", "5ec3a1540f4d5a3b5796b95e68962efbea4e7e017cb4ff8c9b119f311c151c38"),
    ("2024-05-20", "General Parliamentary Elections", "CM", "NSE/CMTR/61518", "2024-04-08", "CMTR61518.pdf", "8f44e5dab885e081e9809aa41cbc6017309cf35281d29655a219d822e6f31a39"),
    ("2024-05-20", "General Parliamentary Elections", "FO", "NSE/FAOP/61517", "2024-04-08", "FAOP61517.pdf", "0dd363891d13f1186c518ce2a0dadc826b136ec7055eda55470715a3b5b3cfa3"),
    ("2024-11-20", "Assembly Elections in Maharashtra", "CM", "NSE/CMTR/64960", "2024-11-08", "CMTR64960.pdf", "342b404b2f6631e8d2b74bb203e53faeb5e8b02abc21eb31094ef0c53b168e31"),
    ("2024-11-20", "Assembly Elections in Maharashtra", "FO", "NSE/FAOP/64959", "2024-11-08", "FAOP64959.pdf", "8e473c97c858d346f9adc8a83138a0a6db5799a027cea85be33b3f716d6eeb43"),
    ("2026-01-15", "Municipal Corporation Election - Maharashtra", "CM", "NSE/CMTR/72260", "2026-01-12", "CMTR72260.pdf", "c5d32a838b46d5044717b830a4793479a51a40f8e4e19d3896c65682d15b6ebc"),
    ("2026-01-15", "Municipal Corporation Election - Maharashtra", "FO", "NSE/FAOP/72262", "2026-01-12", "FAOP72262.pdf", "f98ae37cf6a6f8c18b1064b0551599d084c4b4a27804842c487f0da43fea8f0f"),
]  # fmt: skip
LATE_HOLIDAYS = tuple(
    LateHoliday(date.fromisoformat(day), segment, name, _c(ref, published, file, sha))
    for day, name, segment, ref, published, file, sha in _LATE
)

LATE_OPENINGS = tuple(
    LateOpening(h.day.replace(day=28), h.segment, h.evidence)
    for h in LATE_HOLIDAYS
    if h.day == date(2023, 6, 29)
)
"""28-Jun-2023: the annual-list Bakri Id holiday moved to 29-Jun by the same circulars."""

_GOLD = "Regular session unchanged; extended session {} for Gold ETFs and Sovereign Gold Bonds only"
INSTRUMENT_SESSIONS = (
    InstrumentSession(
        date(2019, 5, 7),
        "CM",
        _GOLD.format("16:30-19:00"),
        _c(
            "NSE/CMTR/40865",
            "2019-04-30",
            "CMTR40865.pdf",
            "f79561487ab8a997957ac080f86de94bc77fa713d8b91c37384db2ed013af3ce",
        ),
    ),
    InstrumentSession(
        date(2019, 10, 25),
        "CM",
        _GOLD.format("17:00-19:00"),
        _c(
            "NSE/CMTR/42455",
            "2019-10-18",
            "CMTR42455.pdf",
            "5b3259ab7efdb860e90bc4b8590cdbe7d6b283b5f53067d33cd7358c2446a20f",
        ),
    ),
)

# ----- Special sessions (reviewed window) -----

_SAT_20_JAN_ANNOUNCED = _c(
    "NSE/MSD/59999",
    "2023-12-28",
    "MSD59999.pdf",
    "614b965d1152ed636052e983a01206117ff6af224365348fa00b7165a6baa243",
)
_SAT_20_JAN_FINAL = _c(
    "NSE/MSD/60340",
    "2024-01-19",
    "MSD60340.pdf",
    "6d165b8d132b7b430ae79032356ea331fab3d852192b74df4bc9e56722f54cdd",
)
_SAT_2_MAR = _c(
    "NSE/MSD/60677",
    "2024-02-14",
    "MSD60677.pdf",
    "04b67f39314bae95672d86497c28cbed6cea698ad6f029ba47ef74feb9f6da91",
)
_SAT_18_MAY = _c(
    "NSE/MSD/61893",
    "2024-05-07",
    "MSD61893.pdf",
    "2483f60d67c34231d6fd25024cf5767c031b234196a7a475535d434cd4e758c8",
)
_DR_DRILL = "Special live session with intraday switch to the disaster recovery site"
_BUDGET = "Live trading session for the Union Budget"
_MUHURAT = "Diwali Muhurat trading"


def _annual(year: int, segment: str) -> Circular:
    return next(a.circular for a in ANNUAL_LISTS if a.year == year and a.segment == segment)


_MUHURAT_2019_2023 = [
    # Every annual list in these years announced the Muhurat session; timings came later.
    ("2019-10-27", "NSE/CMTR/42483", "2019-10-23", "CMTR42483.pdf", "933768f41a67a216b04531374751afeb79af0f53b025685328b166dd6c33ef23", "NSE/FAOP/42404", "2019-10-15", "FAOP42404.pdf", "6d5699673089e169855c9cdb455c9ef217269f1c64eef98139806f37dfeb26de"),
    ("2020-11-14", "NSE/CMTR/46230", "2020-11-02", "CMTR46230.pdf", "dc545416272a0da2d7465e66b879f884fa6c49bdead5b9e0cc5ae15d1e5672be", "NSE/FAOP/46231", "2020-11-02", "FAOP46231.pdf", "98a121ec66c77c6394f97e7911722dbeebd70d5bc9f0ecfef653c0bf412148ff"),
    ("2021-11-04", "NSE/CMTR/50050", "2021-10-21", "CMTR50050.pdf", "5ac9d2034e5dc3bb22632fd1b0e46a2acfae49f71e1126897e7e13bcd52d6803", "NSE/FAOP/50049", "2021-10-21", "FAOP50049.pdf", "2c3d068518d3a8554336842bb9c94e738c56522fb9a01d257e578907f18f0881"),
    ("2022-10-24", "NSE/CMTR/54023", "2022-10-11", "CMTR54023.pdf", "01e579eac8e2dd4a870a9ebc9f08d60bc26fae28d0d35cf58891bf2a2964e0c7", "NSE/FAOP/54024", "2022-10-11", "FAOP54024.pdf", "b5d0714192bd14e0f2f1c9186b01fb6363ac54c033aad8f7e18d945a26ff01ae"),
    ("2023-11-12", "NSE/CMTR/59124", "2023-10-27", "CMTR59124.pdf", "09f80430f3ec95aeaeeb98938124273892abccc38a7aaa440b38a6426b428c21", "NSE/FAOP/59126", "2023-10-27", "FAOP59126.pdf", "6c12da2fd692b4ba0560b5bdfc67e5f0b75f909a37441d81b47dc2e0710cafed"),
]  # fmt: skip
_BUDGET_2020 = {
    "CM": _c(
        "NSE/CMTR/43290",
        "2020-01-22",
        "CMTR43290.pdf",
        "2f667503047c3399bc7c013271dd64b3119bc532b0cbb6d988d4d9a6998da4a9",
    ),
    "FO": _c(
        "NSE/FAOP/43291",
        "2020-01-22",
        "FAOP43291.pdf",
        "0ad8d9eb169857bcccbaa005d2592ad6e2e26296b499fc3ad0bf270137d5c39c",
    ),
}

SPECIAL_SESSIONS = (
    *(
        SpecialSession(
            date.fromisoformat(day),
            segment,
            "muhurat",
            _MUHURAT,
            time(18, 15),
            time(19, 15),
            None,
            _annual(int(day[:4]), segment),
            _c(ref, published, file, sha),
        )
        for day, *both in _MUHURAT_2019_2023
        for segment, (ref, published, file, sha) in [("CM", both[:4]), ("FO", both[4:])]
    ),
    *(
        SpecialSession(
            date(2020, 2, 1), segment, "special", _BUDGET, time(9, 15), time(15, 30), None, c, c
        )
        for segment, c in _BUDGET_2020.items()
    ),
    *(
        SpecialSession(
            date(2024, 1, 20),
            segment,
            "special",
            "Special live trading session (primary site, regular timings)",
            time(9, 15),
            time(15, 30),
            None,
            _SAT_20_JAN_ANNOUNCED,
            _SAT_20_JAN_FINAL,
        )
        for segment in SEGMENTS
    ),
    *(
        SpecialSession(
            day, segment, "special", _DR_DRILL, time(9, 15), time(12, 30), "10:00-11:30", c, c
        )
        for day, c in [(date(2024, 3, 2), _SAT_2_MAR), (date(2024, 5, 18), _SAT_18_MAY)]
        for segment in SEGMENTS
    ),
    SpecialSession(
        date(2024, 11, 1),
        "CM",
        "muhurat",
        _MUHURAT,
        time(18, 0),
        time(19, 0),
        None,
        _annual(2024, "CM"),
        _c(
            "NSE/CMTR/64628",
            "2024-10-19",
            "CMTR64628.pdf",
            "dd1b8bc34a4b3c2900002341c41e4b8f165af862a74fd2a5bfb1355b0afec4a8",
        ),
    ),
    SpecialSession(
        date(2024, 11, 1),
        "FO",
        "muhurat",
        _MUHURAT,
        time(18, 0),
        time(19, 0),
        None,
        _annual(2024, "FO"),
        _c(
            "NSE/FAOP/64630",
            "2024-10-19",
            "FAOP64630.pdf",
            "bfa175c9155fd9bf01a2986b536ab7ee78c08917e748a44fc6379f9f4eb8092b",
        ),
    ),
    *(
        SpecialSession(
            date(2025, 2, 1), segment, "special", _BUDGET, time(9, 15), time(15, 30), None, c, c
        )
        for segment, c in [
            (
                "CM",
                _c(
                    "NSE/CMTR/65729",
                    "2024-12-23",
                    "CMTR65729.pdf",
                    "84d12e29654e75f77baa0b9064a26f6d0e4c3ff58e64df14e01247a0c15a91be",
                ),
            ),
            (
                "FO",
                _c(
                    "NSE/FAOP/65730",
                    "2024-12-23",
                    "FAOP65730.pdf",
                    "d5179d0d0fab72ef3928eb8d8157a1e547751e792ff3040e0301015fc23c9145",
                ),
            ),
        ]
    ),
    SpecialSession(
        date(2025, 10, 21),
        "CM",
        "muhurat",
        _MUHURAT,
        time(13, 45),
        time(14, 45),
        None,
        _annual(2025, "CM"),
        _c(
            "NSE/CMTR/70319",
            "2025-09-22",
            "CMTR70319.pdf",
            "19b7d88003cb05eb8c6abdc8d1bfad5df821a17e4f9ae36f75e327a68a48d258",
        ),
    ),
    SpecialSession(
        date(2025, 10, 21),
        "FO",
        "muhurat",
        _MUHURAT,
        time(13, 45),
        time(14, 45),
        None,
        _annual(2025, "FO"),
        _c(
            "NSE/FAOP/70320",
            "2025-09-22",
            "FAOP70320.pdf",
            "79c9658482fa30a3bc774ca7390737e4745017606b6b41f616e6d88cfa044e61",
        ),
    ),
    *(
        SpecialSession(
            date(2026, 2, 1), segment, "special", _BUDGET, time(9, 15), time(15, 30), None, c, c
        )
        for segment, c in [
            (
                "CM",
                _c(
                    "NSE/CMTR/72349",
                    "2026-01-16",
                    "CMTR72349.pdf",
                    "70458f7b8126f47584d4bc402a78dde357e42dbebaa5d53cfce0c70c82dabfc3",
                ),
            ),
            (
                "FO",
                _c(
                    "NSE/FAOP/72352",
                    "2026-01-16",
                    "FAOP72352.pdf",
                    "7b282150e8cf7757da6944c682fe810189d2ed86fe6b171094bb4cd4d7f1facb",
                ),
            ),
        ]
    ),
    # Sunday 8 November 2026, announced in the 2026 annual lists. CM closes with the closing
    # auction for derivative-eligible stocks (15:15-15:35); other stocks stop at 15:30.
    SpecialSession(
        date(2026, 11, 8),
        "CM",
        "muhurat",
        _MUHURAT,
        time(14, 20),
        time(15, 35),
        None,
        _annual(2026, "CM"),
        _c(
            "NSE/CMTR/76941",
            "2026-10-19",
            "CMTR76941.pdf",
            "ce94ee1c54d98eccdf3c30fa0673ae2b6a49ea4ed4a72fb83d826f4359f71d58",
        ),
    ),
    SpecialSession(
        date(2026, 11, 8),
        "FO",
        "muhurat",
        _MUHURAT,
        time(14, 20),
        time(15, 40),
        None,
        _annual(2026, "FO"),
        _c(
            "NSE/FAOP/76940",
            "2026-10-19",
            "FAOP76940.pdf",
            "78d97b9c3632d78272a59dd38349ec1124fa6c34b40efe5a77061992cd7478ff",
        ),
    ),
)

# ----- Pre-window notices: dates known from the circular index, timings unreviewed -----

_NOTICES = [
    # Extended capital-market sessions (hours changed; scope per instrument not reviewed).
    ("2011-05-06", ("CM",), "extended_session", "NSE/CMTR/17674", "2011-05-03", "cmtr17674.pdf", None),
    ("2011-10-24", ("CM",), "extended_session", "NSE/CMTR/19202", "2011-10-21", "CMTR19202.pdf", None),
    ("2012-04-24", ("CM",), "extended_session", "NSE/CMTR/20587", "2012-04-19", "CMTR20587.pdf", None),
    ("2013-05-13", ("CM",), "extended_session", "NSE/CMTR/23346", "2013-05-07", "CMTR23346.pdf", None),
    ("2014-05-02", ("CM",), "extended_session", "NSE/CMTR/26583", "2014-04-30", "CMTR26583.pdf", None),
    ("2014-10-21", ("CM",), "extended_session", "NSE/CMTR/27852", "2014-10-16", "CMTR27852.pdf", None),
    ("2015-04-21", ("CM",), "extended_session", "NSE/CMTR/29462", "2015-04-16", "CMTR29462.pdf", None),
    ("2015-11-09", ("CM",), "extended_session", "NSE/CMTR/31058", "2015-11-02", "CMTR31058.pdf", None),
    ("2016-05-09", ("CM",), "extended_session", "NSE/CMTR/32304", "2016-05-03", "CMTR32304.pdf", None),
    ("2016-10-28", ("CM",), "extended_session", "NSE/CMTR/33442", "2016-10-18", "CMTR33442.pdf", None),
    ("2017-04-28", ("CM",), "extended_session", "NSE/CMPT/34712", "2017-04-24", "CMPT34712.pdf", None),
    ("2017-10-17", ("CM",), "extended_session", "NSE/CMTR/36003", "2017-10-04", "CMTR36003.pdf", None),
    ("2018-04-18", ("CM",), "extended_session", "NSE/CMTR/37495", "2018-04-11", "CMTR37495.pdf", None),
    ("2018-11-05", ("CM",), "extended_session", "NSE/CMTR/39215", "2018-10-23", "CMTR39215.pdf", None),
    # Muhurat sessions; several weekday ones are absent from the holiday master.
    ("2011-10-26", SEGMENTS, "muhurat", "NSE/CMTR/19187", "2011-10-20", "CMTR19187.pdf", "b5639b0f3af5c7597f78bfe29546cc4c7ff56b2962dcd79eb54f4cd4e11904d5"),
    ("2012-11-13", SEGMENTS, "muhurat", "NSE/CMTR/22027", "2012-10-30", "CMTR22027.pdf", "cecbadc1bb0904efe41025d5fe573115d1b8ccf495de0206a67828f35efeb050"),
    ("2013-11-03", SEGMENTS, "muhurat", "NSE/CMTR/24773", "2013-10-18", "CMTR24773.pdf", "6292ce71f08cff22b7478de7917fe49de4422adba3a09e89f78b38c7d20afaf3"),
    ("2014-10-23", SEGMENTS, "muhurat", "NSE/CMTR/27779", "2014-10-09", "CMTR27779.pdf", "1e77a9a4e2730c78c22ca5e1a8698d0e4fb46d6412749df86b90ce4eb9123430"),
    ("2015-11-11", SEGMENTS, "muhurat", "NSE/CMTR/31047", "2015-10-30", "CMTR31047.pdf", "060afe66d01e7d03098254bbd6fe772f485184684c3453e411dceb3339bd169d"),
    ("2016-10-30", SEGMENTS, "muhurat", "NSE/FAOP/33425", "2016-10-17", "FAOP33425.pdf", "2b0bfff36c3577e6469756102c83dbd29215c3f64d6133e597191e75da4af14a"),
    ("2017-10-19", SEGMENTS, "muhurat", "NSE/FAOP/35994", "2017-10-04", "FAOP35994.pdf", "dc206010c72308e4357c8c8c648535aa05f4f188610ab6b23b8c98e17299d5cb"),
    ("2018-11-07", SEGMENTS, "muhurat", "NSE/FAOP/39218", "2018-10-23", "FAOP39218.pdf", "cbdde12b4a7172f174c640ce6cef9eeb6a93015be28b7a7e97cb9e6bedf084f2"),
    # Weekend live sessions (weekends outside the window are unknown anyway; kept for lineage).
    ("2012-01-07", SEGMENTS, "special_session", "NSE/CMTR/19734", "2012-01-03", "CMTR19734.pdf", None),
    ("2012-03-03", SEGMENTS, "special_session", "NSE/CMTR/20063", "2012-02-21", "CMTR20063.pdf", None),
    ("2012-04-28", SEGMENTS, "special_session", "NSE/CMTR/20561", "2012-04-17", "CMTR20561.pdf", None),
    ("2012-09-08", SEGMENTS, "special_session", "NSE/CMTR/21547", "2012-08-24", "CMTR21547.pdf", None),
    ("2012-11-11", SEGMENTS, "special_session", "NSE/CMTR/22063", "2012-11-02", "CMTR22063.pdf", None),
    ("2013-05-11", SEGMENTS, "special_session", "NSE/CMTR/23302", "2013-04-30", "CMTR23302.pdf", None),
    ("2014-03-22", SEGMENTS, "special_session", "NSE/CMTR/26045", "2014-03-04", "CMTR26045.pdf", None),
    ("2015-02-28", SEGMENTS, "special_session", "NSE/FAOP/28940", "2015-02-20", "FAOP28940.pdf", None),
]  # fmt: skip
UNREVIEWED_NOTICES = tuple(
    ExceptionNotice(date.fromisoformat(day), segments, kind, _c(ref, published, file, sha))
    for day, segments, kind, ref, published, file, sha in _NOTICES
)


@dataclass(frozen=True)
class ExpiryNotice:
    """A circular fixing where contracts scheduled to expire on a non-trading day expire instead."""

    underlying: str
    """Index symbol, or "*" for every FO contract scheduled on that day."""
    scheduled: date
    effective: date
    circular: Circular


EXPIRY_NOTICES = (
    # Late holiday: expiry moved to the Saturday special session, not the previous Friday.
    ExpiryNotice(
        "MIDCPNIFTY",
        date(2024, 1, 22),
        date(2024, 1, 20),
        next(h.evidence for h in LATE_HOLIDAYS if h.day == date(2024, 1, 22) and h.segment == "FO"),
    ),
    # Late holiday: expiry stayed on Friday despite the later Saturday disaster-recovery session.
    ExpiryNotice(
        "MIDCPNIFTY",
        date(2024, 5, 20),
        date(2024, 5, 17),
        _c(
            "NSE/FAOP/62001",
            "2024-05-14",
            "FAOP62001.pdf",
            "d2f8fb162153a452761196433c8c2b6779f88d61fe327e3a0404a4890d4aa19c",
        ),
    ),
    # Holiday moved from 28 to 29 June: Thursday expiries moved back to the reopened 28 June.
    ExpiryNotice(
        "*",
        date(2023, 6, 29),
        date(2023, 6, 28),
        next(h.evidence for h in LATE_HOLIDAYS if h.day == date(2023, 6, 29) and h.segment == "FO"),
    ),
    ExpiryNotice(
        "BANKNIFTY",
        date(2025, 12, 25),
        date(2025, 12, 24),
        _c(
            "NSE/FAOP/65336",
            "2024-11-29",
            "FAOP65336.pdf",
            "54371bb2fa00744fb4d6c12b0ab513769b00591da003ac763726febf65962b2a",
        ),
    ),
    ExpiryNotice(
        "*",
        date(2026, 3, 31),
        date(2026, 3, 30),
        _c(
            "NSE/FAOP/71876",
            "2025-12-18",
            "FAOP71876.pdf",
            "9fd9ecafba6e070458330133a439f83670748d71c431dd57a3ed6abad3fdadd2",
        ),
    ),
)


def hours_rule(segment: str, day: date) -> HoursRule | None:
    """The regular-hours rule in force for `segment` on `day`, or None before the first rule."""
    rules = [r for r in HOURS_RULES if r.segment == segment and r.effective_from <= day]
    return max(rules, key=lambda r: r.effective_from) if rules else None


def reviewed(day: date) -> bool:
    return EXCEPTIONS_REVIEWED_FROM <= day <= EXCEPTIONS_REVIEWED_THROUGH
