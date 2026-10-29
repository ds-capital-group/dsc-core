"""Official NSE F&O contract files: the daily contract master and the session bhavcopy.

Contract master `NSE_FO_contract_DDMMYYYY.csv.gz` (UDiFF layout, about 150 columns). The file
for date D is generated at the end of D and applies to trading in the next session: it lists no
contract expiring on D, and its newest start date is the next session. NSE's archive was sampled
from 5-Feb-2024 (2-Feb-2024 and every older sampled date return 404), so no earlier date is
requested. Times are seconds since 1980-01-01 00:00 India time; the expiry timestamp's 14:30 is
an internal stamp, not a trading cutoff, so only its India date is used. Strikes and the bid
interval (tick) are in paise. Rows flagged `DelFlg=Y` carry no identity and are counted, not
stored. The file's `CorpAdjstmnt` flag stayed `N` on the RELIANCE bonus adjustment, so it is
not used as evidence; its `Mltplr` field is blank.

Session bhavcopy, stored with its identity columns and raw daily prices: UDiFF
`BhavCopy_NSE_FO_...` files exist from 1-Jan-2024 (the UDiFF URL for 29-Dec-2023 is 404; that
day's legacy file exists) and add the token, trading symbol, actual expiry, that session's
market lot, last and previous close, underlying price and number of trades; earlier sessions use
the legacy `foDDMONYYYYbhav.csv.zip`, which has no lot, tick, token or settlement method but does
carry the settlement price (`SETTLE_PR`). Both formats were published for 1-Jan to 5-Jul-2024 and
agree on every price, settlement, volume and open-interest field; units differ only for turnover
(legacy lakhs, UDiFF rupees). Prices and counts are stored as NSE wrote them: finite numbers or
blank, counts whole numbers (2005 files write untraded counts as `0.0`, which is accepted; a real
fraction is not). Instruments other than FUTIDX/FUTSTK/OPTIDX/OPTSTK (for example
FUTIVX in 2015) are counted in the receipt and left out.

A 404 is "no file" only when the FO calendar says the day was closed; otherwise it is a failure,
so a missing archive is never stored as an empty day. Errors reuse the CM bhavcopy types.
"""

from __future__ import annotations

import csv
import gzip
import hashlib
import io
import re
import zipfile
from collections import Counter
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pandas as pd

from dsc_datalake.datasets.nse_fo_contracts import (
    IDENTITY_VERSION,
    INSTRUMENTS,
    NSE_FO_CONTRACT_MASTER,
    NSE_FO_SESSION_CONTRACTS,
    identity_columns,
    nse_fo_contract_master,
    nse_fo_session_contracts,
    strike_paise,
)
from dsc_datalake.sources.nse_bhavcopy import (
    PUBLICATION_LAG,
    PUBLISHED_AFTER,
    ArchiveMissingError,
    InvalidArchiveError,
    SessionNotFinalError,
    _finite,
    describe,
)
from dsc_datalake.sources.nse_http import NseHttp, complete_gzip, complete_zip
from dsc_datalake.sources.source import FetchRequest, FetchResult, Source, SourceError

INDIA = ZoneInfo("Asia/Kolkata")
NSE_EPOCH = datetime(1980, 1, 1, tzinfo=INDIA)
MASTER_ARCHIVE_FROM = date(2024, 2, 5)
SESSION_UDIFF_FROM = date(2024, 1, 1)
UDIFF_TYPES = {"IDF": "FUTIDX", "STF": "FUTSTK", "IDO": "OPTIDX", "STO": "OPTSTK"}

CalendarRow = Callable[[date], tuple[str, datetime | None]]
"""Date -> (FO trading_status, aware close time or None)."""

MASTER_REQUIRED = (
    "FinInstrmId", "UndrlygFinInstrmId", "FinInstrmNm", "TckrSymb", "XpryDt", "StrkPric",
    "OptnTp", "PrtdToTrad", "MinLot", "NewBrdLotQty", "BidIntrvl", "StartDt", "StockNm",
    "SttlmMtd", "DelFlg", "OptnExrcStyle",
)  # fmt: skip
LEGACY_PRICES = {
    "open": "OPEN", "high": "HIGH", "low": "LOW", "close": "CLOSE",
    "settlement_price": "SETTLE_PR", "turnover": "VAL_INLAKH",
}  # fmt: skip
LEGACY_COUNTS = {"volume": "CONTRACTS", "open_interest": "OPEN_INT", "change_in_oi": "CHG_IN_OI"}
UDIFF_PRICES = {
    "open": "OpnPric", "high": "HghPric", "low": "LwPric", "close": "ClsPric", "last": "LastPric",
    "prev_close": "PrvsClsgPric", "underlying_price": "UndrlygPric",
    "settlement_price": "SttlmPric", "turnover": "TtlTrfVal",
}  # fmt: skip
UDIFF_COUNTS = {
    "volume": "TtlTradgVol", "trades": "TtlNbOfTxsExctd", "open_interest": "OpnIntrst",
    "change_in_oi": "ChngInOpnIntrst",
}  # fmt: skip
PRICE_COLUMNS = list(UDIFF_PRICES)
COUNT_COLUMNS = list(UDIFF_COUNTS)
LEGACY_REQUIRED = (
    "INSTRUMENT", "SYMBOL", "EXPIRY_DT", "STRIKE_PR", "OPTION_TYP", "TIMESTAMP",
    *LEGACY_PRICES.values(), *LEGACY_COUNTS.values(),
)  # fmt: skip
LEGACY_ALIASES = {"OPTIONTYPE": "OPTION_TYP"}
"""Header spellings in most 2005 legacy files; renamed exactly, and a file with both rejects."""
LEGACY_FUTURE_SIDES = ("", "XX", "FF")
"""Some 2005 files (e.g. 20-Jul-2005) mark futures FF instead of XX; UDiFF files never do."""
UDIFF_REQUIRED = (
    "TradDt", "Sgmt", "FinInstrmTp", "FinInstrmId", "TckrSymb", "XpryDt", "FininstrmActlXpryDt",
    "StrkPric", "OptnTp", "FinInstrmNm", "NewBrdLotQty",
    *UDIFF_PRICES.values(), *UDIFF_COUNTS.values(),
)  # fmt: skip


def master_url(day: date) -> str:
    return f"https://nsearchives.nseindia.com/content/fo/NSE_FO_contract_{day:%d%m%Y}.csv.gz"


def session_url(day: date) -> tuple[str, str]:
    if day >= SESSION_UDIFF_FROM:
        return (
            "https://nsearchives.nseindia.com/content/fo/"
            f"BhavCopy_NSE_FO_0_0_0_{day:%Y%m%d}_F_0000.csv.zip",
            "udiff",
        )
    month = day.strftime("%b").upper()
    return (
        "https://nsearchives.nseindia.com/content/historical/DERIVATIVES/"
        f"{day.year}/{month}/fo{day:%d}{month}{day.year}bhav.csv.zip",
        "legacy",
    )


def nse_date(seconds: int) -> date:
    """India date of an NSE timestamp (seconds since 1980-01-01 00:00 India time)."""
    return (NSE_EPOCH + timedelta(seconds=seconds)).date()


def _int(text: str) -> int:
    """A whole number from CSV text. Rejects decimals, exponents, `inf` and `nan`."""
    value = text.strip()
    if not value.lstrip("-").isdigit():
        raise ValueError(f"not an integer: {text!r}")
    return int(value)


_WHOLE_COUNT = re.compile(r"-?\d+(?:\.0+)?")
_ZERO_STRIKE = re.compile(r"0+(?:\.0+)?")


def _zero_strike(text: str) -> bool:
    """A futures strike field: blank or zero in any plain spelling (`0`, `0.00`, `0.0000000`).

    Some legacy files (e.g. 28-Aug-2019) write every number with seven decimals; matching only
    `0` and `0.00` rejected all their futures, and so the whole day.
    """
    return text == "" or bool(_ZERO_STRIKE.fullmatch(text))


def _count(text: str) -> int | None:
    """A whole-number count, or None when NSE left the field blank.

    NSE sometimes writes a whole count as a decimal (`0.0` on every untraded row of 2005 files);
    only an all-zero fraction is accepted, so 100.5 contracts are never rounded to 100.
    """
    value = text.strip()
    if not value:
        return None
    if not _WHOLE_COUNT.fullmatch(value):
        raise ValueError(f"not a whole-number count: {text!r}")
    count = int(value.split(".")[0])
    if not -(2**63) <= count < 2**63:
        raise ValueError(f"count outside int64: {text!r}")  # rejected, never wrapped
    return count


def _reader(text: str, required, aliases=None) -> csv.DictReader:
    """A reader whose header has every `required` column, after exact `aliases` renames."""
    reader = csv.DictReader(io.StringIO(text))
    names = [h.strip() if h else h for h in reader.fieldnames or []]
    for alias, name in (aliases or {}).items():
        if alias in names:
            if name in names:
                raise ValueError(f"both {alias} and {name} in the header")
            names[names.index(alias)] = name
    reader.fieldnames = names
    columns = [h for h in names if h]
    # A repeated header would let csv.DictReader silently keep the last column's values.
    if len(columns) != len(set(columns)) or not set(required) <= set(columns):
        raise ValueError("unexpected header")
    return reader


def parse_contract_master(raw: bytes, *, day: date, url: str) -> tuple[pd.DataFrame, dict]:
    """Live contract rows of one master file, plus counts of what was left out."""
    try:
        text = gzip.decompress(raw).decode("utf-8-sig")
        reader = _reader(text, MASTER_REQUIRED)
        rows, deleted, other = [], 0, Counter()
        for record in reader:
            record = {k.strip(): (v or "").strip() for k, v in record.items() if k}
            if record["DelFlg"] == "Y":
                deleted += 1
                continue
            if record["DelFlg"] != "N":
                raise ValueError("unknown DelFlg")
            instrument = record["FinInstrmNm"]
            if instrument not in INSTRUMENTS:
                other[instrument or "<blank>"] += 1
                continue
            option = INSTRUMENTS[instrument][1] == "option"
            strike = _int(record["StrkPric"])
            side = record["OptnTp"]
            if option and (strike <= 0 or side in ("", "XX")):
                raise ValueError("option without strike or side")
            if not option and (strike != -1 or side != "XX"):
                raise ValueError("future with a strike or side")
            expiry = _int(record["XpryDt"])
            if expiry <= 0:
                raise ValueError("missing expiry")
            original = record.get("OrgnlXpryDt", "")
            rows.append(
                {
                    "file_date": day.isoformat(),
                    "instrument": instrument,
                    "underlying_symbol": record["TckrSymb"],
                    "expiry_date": nse_date(expiry),
                    "strike_paise": strike if option else None,
                    "option_type": side if option else None,
                    "token": _int(record["FinInstrmId"]),
                    "underlying_token": _int(record["UndrlygFinInstrmId"]),
                    "trading_symbol": record["StockNm"],
                    "expiry_seconds": expiry,
                    "lot_size": _int(record["NewBrdLotQty"]),
                    "min_lot": _int(record["MinLot"]),
                    "tick_paise": _int(record["BidIntrvl"]),
                    "settlement_method": record["SttlmMtd"],
                    "exercise_style": record["OptnExrcStyle"],
                    "start_date": nse_date(_int(record["StartDt"])),
                    "prtd_to_trad": _int(record["PrtdToTrad"]),
                    "original_expiry_seconds": _int(original) if original else None,
                }
            )
        if not rows:
            raise ValueError("no live contracts")
        frame = identity_columns(pd.DataFrame(rows))
    except (OSError, EOFError, UnicodeError, csv.Error, ValueError, TypeError, KeyError) as error:
        reason = describe(error)
        raise InvalidArchiveError(
            f"Invalid NSE F&O contract master for {day}: {reason}; no coverage published",
            reason=reason,
            payload=raw,
            source_uri=url,
        ) from None
    frame["evidence_url"] = url
    frame["evidence_sha256"] = hashlib.sha256(raw).hexdigest()
    for column in ("strike_paise", "original_expiry_seconds"):
        frame[column] = frame[column].astype("Int64")
    stats = {"live_rows": len(frame), "deleted_rows": deleted, "other_instruments": dict(other)}
    return frame.loc[:, nse_fo_contract_master.columns.names], stats


def parse_session_file(
    raw: bytes, *, day: date, file_format: str, url: str
) -> tuple[pd.DataFrame, dict]:
    """Identity columns of one F&O bhavcopy session, plus counts of what was left out."""
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            names = [n for n in archive.namelist() if n.lower().endswith(".csv")]
            if len(names) != 1:
                raise ValueError("expected one CSV")
            text = archive.read(names[0]).decode("utf-8-sig")
        udiff = file_format == "udiff"
        if udiff:
            reader = _reader(text, UDIFF_REQUIRED)
        else:
            reader = _reader(text, LEGACY_REQUIRED, LEGACY_ALIASES)
        future_sides = ("", "XX") if udiff else LEGACY_FUTURE_SIDES
        rows, other = [], Counter()
        for record in reader:
            record = {k.strip(): (v or "").strip() for k, v in record.items() if k}
            if udiff:
                if record["Sgmt"] != "FO":
                    other[f"segment {record['Sgmt'] or '<blank>'}"] += 1
                    continue
                instrument = UDIFF_TYPES.get(record["FinInstrmTp"])
                code = record["FinInstrmTp"]
                trade_day = date.fromisoformat(record["TradDt"])
                expiry = date.fromisoformat(record["XpryDt"])
                strike_text, side = record["StrkPric"], record["OptnTp"]
            else:
                instrument = record["INSTRUMENT"] if record["INSTRUMENT"] in INSTRUMENTS else None
                code = record["INSTRUMENT"]
                trade_day = datetime.strptime(record["TIMESTAMP"], "%d-%b-%Y").date()
                expiry = datetime.strptime(record["EXPIRY_DT"], "%d-%b-%Y").date()
                strike_text, side = record["STRIKE_PR"], record["OPTION_TYP"]
            if instrument is None:
                other[code or "<blank>"] += 1
                continue
            if trade_day != day:
                raise InvalidArchiveError(
                    f"NSE F&O bhavcopy for {day} contains other dates",
                    reason="contains other dates",
                    payload=raw,
                    source_uri=url,
                )
            option = INSTRUMENTS[instrument][1] == "option"
            if option:
                if side in ("", "XX"):
                    raise ValueError("option without side")
                strike = strike_paise(strike_text)
            else:
                if side not in future_sides or not _zero_strike(strike_text):
                    raise ValueError("future with a strike or side")
                strike, side = None, None
            row = {
                "session": day.isoformat(),
                "trade_date": day,
                "instrument": instrument,
                "underlying_symbol": record["TckrSymb" if udiff else "SYMBOL"],
                "expiry_date": expiry,
                "strike_paise": strike,
                "option_type": side,
                "actual_expiry_date": None,
                "token": None,
                "trading_symbol": None,
                "lot_size": None,
            }
            if udiff:
                actual = record["FininstrmActlXpryDt"]
                row["actual_expiry_date"] = date.fromisoformat(actual) if actual else None
                row["token"] = _int(record["FinInstrmId"])
                row["trading_symbol"] = record["FinInstrmNm"] or None
                row["lot_size"] = _int(record["NewBrdLotQty"])
            prices, counts = (
                (UDIFF_PRICES, UDIFF_COUNTS) if udiff else (LEGACY_PRICES, LEGACY_COUNTS)
            )
            # Text for now: `_finite` checks the whole column below. Absent fields stay blank.
            row.update({c: record[prices[c]] if c in prices else "" for c in PRICE_COLUMNS})
            row.update(
                {c: _count(record[counts[c]]) if c in counts else None for c in COUNT_COLUMNS}
            )
            rows.append(row)
        if not rows:
            raise ValueError("no equity-derivative contracts")
        frame = identity_columns(pd.DataFrame(rows))
        for column in PRICE_COLUMNS:
            frame[column] = _finite(frame[column])
    except SourceError:
        raise
    except (zipfile.BadZipFile, UnicodeError, csv.Error, ValueError, TypeError, KeyError) as error:
        reason = describe(error)
        raise InvalidArchiveError(
            f"Invalid NSE F&O bhavcopy for {day}: {reason}; no coverage published",
            reason=reason,
            payload=raw,
            source_uri=url,
        ) from None
    for column in ("strike_paise", "token", "lot_size", *COUNT_COLUMNS):
        frame[column] = frame[column].astype("Int64")
    frame["actual_expiry_date"] = pd.to_datetime(frame["actual_expiry_date"])
    frame["file_format"] = file_format
    frame["evidence_url"] = url
    frame["evidence_sha256"] = hashlib.sha256(raw).hexdigest()
    stats = {"rows": len(frame), "other_instruments": dict(other)}
    return frame.loc[:, nse_fo_session_contracts.columns.names], stats


class _FoFileSource(Source):
    """One whole-market file per date, fetched only once it can be final."""

    dataset_name = ""
    key_name = ""
    what = ""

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

    def _day(self, request: FetchRequest) -> date:
        if request.datasets != (self.dataset_name,) or set(request.key) != {self.key_name}:
            raise ValueError(f"{type(self).__name__} fills {self.dataset_name} one date at a time")
        day = date.fromisoformat(request.key[self.key_name])
        now = self.clock().astimezone(INDIA)
        if day > now.date():
            raise SessionNotFinalError(f"The {day} {self.what} is not final yet; nothing stored")
        if day == now.date():
            status, close = self.calendar(day)
            if (
                now.time() < PUBLISHED_AFTER
                or (close is not None and now < close + PUBLICATION_LAG)
                or (close is None and status != "closed")
            ):
                raise SessionNotFinalError(
                    f"The {day} {self.what} is not final yet; nothing stored"
                )
        return day

    def _download(
        self, day: date, url: str, accept: str, check: Callable[[bytes], None]
    ) -> bytes | None:
        raw = self.http.get(
            url, accept=accept, what=f"{self.what} {day}", missing_ok=True, check=check
        )
        if raw is None:
            status, _ = self.calendar(day)
            if status != "closed":
                raise ArchiveMissingError(
                    f"No NSE {self.what} for {day}, and the FO calendar says {status!r}, not "
                    "closed; a missing file is not stored as a day without contracts",
                    calendar_status=status,
                )
        return raw

    def _closed(self, dataset, day: date, url: str) -> FetchResult:
        return FetchResult(
            {self.dataset_name: dataset.empty_frame().drop(columns=["fetched_at"])},
            source_uri=url,
            completeness_evidence=f"NSE archive has no file and the FO calendar says closed on {day}",
        )


class NseFoContractMasterSource(_FoFileSource):
    """Fill `nse_fo_contract_master` for one file date per key."""

    name = "nse_fo_contract_master"
    dataset_name = NSE_FO_CONTRACT_MASTER
    key_name = "file_date"
    what = "F&O contract master"

    def settings(self) -> dict:
        return {
            "segment": "FO",
            "archive_from": MASTER_ARCHIVE_FROM.isoformat(),
            "identity_version": IDENTITY_VERSION,
        }

    def fetch(self, request: FetchRequest) -> FetchResult:
        day = self._day(request)
        url = master_url(day)
        if day < MASTER_ARCHIVE_FROM:
            raise ArchiveMissingError(
                f"NSE's contract-master archive was sampled from {MASTER_ARCHIVE_FROM}; {day} "
                "is not requested",
                calendar_status="before_archive",
            )
        raw = self._download(day, url, "application/gzip", complete_gzip)
        if raw is None:
            return self._closed(nse_fo_contract_master, day, url)
        frame, stats = parse_contract_master(raw, day=day, url=url)
        return FetchResult(
            {NSE_FO_CONTRACT_MASTER: frame},
            raw_payload=raw,
            raw_media_type="application/gzip",
            source_uri=url,
            completeness_evidence=(
                f"Official NSE F&O contract master for end of {day}: {stats['live_rows']} live "
                f"rows; {stats['deleted_rows']} deleted rows and other instruments "
                f"{stats['other_instruments']} not stored"
            ),
        )


class NseFoSessionContractsSource(_FoFileSource):
    """Fill `nse_fo_session_contracts` for one session per key."""

    name = "nse_fo_session_contracts"
    dataset_name = NSE_FO_SESSION_CONTRACTS
    key_name = "session"
    what = "F&O bhavcopy"

    def settings(self) -> dict:
        return {
            "segment": "FO",
            "udiff_from": SESSION_UDIFF_FROM.isoformat(),
            "identity_version": IDENTITY_VERSION,
        }

    def fetch(self, request: FetchRequest) -> FetchResult:
        day = self._day(request)
        url, file_format = session_url(day)
        raw = self._download(day, url, "application/zip", complete_zip)
        if raw is None:
            return self._closed(nse_fo_session_contracts, day, url)
        frame, stats = parse_session_file(raw, day=day, file_format=file_format, url=url)
        return FetchResult(
            {NSE_FO_SESSION_CONTRACTS: frame},
            raw_payload=raw,
            raw_media_type="application/zip",
            source_uri=url,
            completeness_evidence=(
                f"Official NSE F&O {file_format} bhavcopy for {day}: {stats['rows']} contracts; "
                f"other instruments {stats['other_instruments']} not stored; identity and raw "
                "prices stored"
            ),
        )
