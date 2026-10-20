"""Synthetic NSE F&O contract files in NSE's real layouts, and a lake wired like the real one.

`MASTER_HEADER` is the exact 150-column header of NSE_FO_contract_24102024.csv.gz and the session
files use the real legacy and UDiFF F&O bhavcopy headers. Every row is made up (synthetic test
fixtures, not NSE records), though several mirror real events found in NSE's files: the
BANKNIFTY expiry re-dating (token 36611), the NIFTY April 2024 lot change and the RELIANCE bonus.
"""

import gzip
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pandas as pd
from nse_calendar_fixtures import master_json
from nse_equity_fixtures import CalendarFiles, serve_session, zip_of

from dsc_datalake.datasets import (
    exchange_calendar,
    nse_cm_bhavcopy,
    nse_fo_contract_master,
    nse_fo_session_contracts,
)
from dsc_datalake.sources.nse_bhavcopy import NseBhavcopySource
from dsc_datalake.sources.nse_exchange_calendar import NseExchangeCalendarSource
from dsc_datalake.sources.nse_exchange_calendar import master_url as calendar_url
from dsc_datalake.sources.nse_fo_contracts import (
    NseFoContractMasterSource,
    NseFoSessionContractsSource,
    master_url,
    session_url,
)

INDIA = ZoneInfo("Asia/Kolkata")
EPOCH = datetime(1980, 1, 1, tzinfo=INDIA)

MASTER_HEADER = (
    "FinInstrmId,UndrlygFinInstrmId,FinInstrmNm,TckrSymb,XpryDt,StrkPric,OptnTp,PrtdToTrad,MinLot"
    ",NewBrdLotQty,BidIntrvl,StartDt,EndDt,MtrtyDt,PdctStartDt,SrsId,AsstCd,UndrlygInstrmAsstClss"
    ",StockNm,SttlmMtd,BasePric,DelFlg,ExrcStartDt,ExrcEndDt,IssdCptl,MinPric,MaxPric,MktTpAndId,"
    "OffclCorpActnEvtId,AdmssnTp,IssePric,TradgStsNrmlMkt,ElgbltyNrmlMkt,TradgStsOddLotMkt,Elgblt"
    "yOddLotMkt,TradgStsSpotMkt,ElgbltySpotMkt,TradgStsAuctnMkt,ElgbltyAuctnMkt,MrgnPctg,MaxTradQ"
    "ty,WrngQty,AdmssnDt,RmvlDt,RadmssnDt,RcrdDt,NoDlvryStartDt,NoDlvryEndDt,SpclExDt,BookClsrSta"
    "rtDt,BookClsrEndDt,StockRcrdDt,TckrSelctn,OdOffclCorpActnEvtId,CdtRatg,Mtg,IntrstOrDvdd,Rght"
    "sOrBns,MinFillAllOrNn,AddtlInf,OptnExrcStyle,ExrcAllwd,ExrcRjctAllwd,PLAllwd,CorpAdjstmnt,Un"
    "drlygInstrm,DcmlstnPric,PartnIdr,UnqPdctIdr,CpctyGrpId,SctyId,Mltplr,SctyLngNm,UndrlygMkt,Ct"
    "rctTp,FinInstrmPdctTpCd,FinInstrmTp,TradToTradInd,IndxFlg,Indx,IndxPrtcptnInd,ExtrnlDataSrcF"
    "lg,LastUpd,FinInstrmGnlAttrbts,AddtlUndrlygAttrbts,UndrlygAsst,OrgnlXpryDt,SgmtId,UnitOfMeas"
    "r,PricQtQty,PricRgTp,InitlMrgnTp,BuyInitlMrgnRate,MaxSnglTxnQty,MaxSnglTxnVal,AsstClss,NearM"
    "nthInstrmIdr,FarMnthInstrmIdr,PricNmrtr,Spcfctn,PricDnmtr,GnlNmrtr,GnlDnmtr,LotNmrtr,LotDnmt"
    "r,DcmlLctr,SttlmTp,ParVal,CorpActnRsn,FreeFltCptl,ISIN,SellInitlMrgnRate,RatgDtls,FinInstrmC"
    "lssfctn,SpclMrgnTp,BuySpclMrgnRat,SellSpclMrgnRat,InitlMrgnSprdBnftFlg,InstrmEndDtTm,Ccy,Pdc"
    "tMnth,GrpId,MtchgCrit,SprdTp,ValMtd,SLBMElgblty,PricMtd,InstrmId,XpryPrcDt,MrgnInd,RglrBuyMr"
    "gn,RglrSellMrgn,SprdBnftAllwd,DlvryWght,DlvryUnit,Rsvd01,Rsvd02,Rsvd03,Rsvd04,Rsvd05,Rsvd06,"
    "Rsvd07,Rsvd08,Rsvd09,Rsvd10,Rsvd11,Rsvd12,Rsvd13,Rsvd14,Rsvd15"
)
MASTER_COLUMNS = MASTER_HEADER.split(",")
LEGACY_HEAD = (
    "INSTRUMENT,SYMBOL,EXPIRY_DT,STRIKE_PR,OPTION_TYP,OPEN,HIGH,LOW,CLOSE,SETTLE_PR,CONTRACTS,"
    "VAL_INLAKH,OPEN_INT,CHG_IN_OI,TIMESTAMP,"
)
UDIFF_HEAD = (
    "TradDt,BizDt,Sgmt,Src,FinInstrmTp,FinInstrmId,ISIN,TckrSymb,SctySrs,XpryDt,"
    "FininstrmActlXpryDt,StrkPric,OptnTp,FinInstrmNm,OpnPric,HghPric,LwPric,ClsPric,LastPric,"
    "PrvsClsgPric,UndrlygPric,SttlmPric,OpnIntrst,ChngInOpnIntrst,TtlTradgVol,TtlTrfVal,"
    "TtlNbOfTxsExctd,SsnId,NewBrdLotQty,Rmks,Rsvd1,Rsvd2,Rsvd3,Rsvd4"
)
UDIFF_CODES = {"FUTIDX": "IDF", "FUTSTK": "STF", "OPTIDX": "IDO", "OPTSTK": "STO"}


def nse_seconds(day: str, hour: int = 0, minute: int = 0) -> int:
    """NSE timestamp: seconds since 1980-01-01 00:00 India time."""
    moment = datetime.combine(date.fromisoformat(day), datetime.min.time(), tzinfo=INDIA)
    return int((moment + timedelta(hours=hour, minutes=minute) - EPOCH).total_seconds())


@dataclass(frozen=True)
class Contract:
    """One synthetic contract's published terms; strike is text as NSE writes it."""

    instrument: str
    symbol: str
    expiry: str
    strike: str | None = None
    side: str | None = None
    token: int = 1
    lot: int = 50
    tick: int = 5
    settle: str = "C"
    start: str = "2024-01-01"
    exercise: str = "E"
    min_lot: int | None = None
    trading_symbol: str | None = None
    underlying_token: int = 26000
    actual_expiry: str | None = None
    # Session-file prices and counts as NSE writes them; "" writes an empty field.
    open: str = "10"
    high: str = "11"
    low: str = "9"
    close: str = "10"
    last: str = "10"
    prev: str = "10"
    underlying_price: str = "1000"
    settle_price: str = "10"
    oi: str = "100"
    chg_oi: str = "0"
    volume: str = "5"
    turnover: str | None = None
    """Rupees in UDiFF files ("500" by default), lakhs in legacy files ("1.5")."""
    trades: str = "3"

    def but(self, **changes) -> "Contract":
        return replace(self, **changes)

    @property
    def name(self) -> str:
        if self.trading_symbol:
            return self.trading_symbol
        stamp = pd.Timestamp(self.expiry).strftime("%y%b").upper()
        if self.strike is None:
            return f"{self.symbol}{stamp}FUT"
        return f"{self.symbol}{stamp}{self.strike}{self.side}"


def future(symbol, expiry, **terms) -> Contract:
    instrument = "FUTSTK" if terms.pop("stock", False) else "FUTIDX"
    return Contract(instrument, symbol, expiry, **terms)


def option(symbol, expiry, strike, side, **terms) -> Contract:
    instrument = "OPTSTK" if terms.pop("stock", False) else "OPTIDX"
    return Contract(instrument, symbol, expiry, str(strike), side, **terms)


def master_file(contracts, *, deleted: int = 0, raw_rows=()) -> bytes:
    """A gzipped NSE_FO_contract file with NSE's header; `raw_rows` are dicts of exact fields."""
    lines = [MASTER_HEADER]
    rows = []
    for c in contracts:
        option_row = c.strike is not None
        rows.append(
            {
                "FinInstrmId": c.token,
                "UndrlygFinInstrmId": c.underlying_token,
                "FinInstrmNm": c.instrument,
                "TckrSymb": c.symbol,
                "XpryDt": nse_seconds(c.expiry, 14, 30),
                "StrkPric": round(float(c.strike) * 100) if option_row else -1,
                "OptnTp": c.side if option_row else "XX",
                "PrtdToTrad": 1,
                "MinLot": c.lot if c.min_lot is None else c.min_lot,
                "NewBrdLotQty": c.lot,
                "BidIntrvl": c.tick,
                "StartDt": nse_seconds(c.start),
                "StockNm": c.name,
                "SttlmMtd": c.settle,
                "DelFlg": "N",
                "OptnExrcStyle": c.exercise,
                "CorpAdjstmnt": "N",
            }
        )
    rows += [{"FinInstrmId": 90000 + n, "DelFlg": "Y", "SttlmMtd": "C"} for n in range(deleted)]
    rows += list(raw_rows)
    for row in rows:
        lines.append(",".join(str(row.get(column, "")) for column in MASTER_COLUMNS))
    return gzip.compress(("\n".join(lines) + "\n").encode())


def udiff_session_file(day: str, contracts, *, segment="FO", trade_day=None) -> bytes:
    lines = [UDIFF_HEAD]
    for c in contracts:
        strike = f"{float(c.strike):.2f}" if c.strike is not None else ""
        fields = [trade_day or day, day, segment, "NSE", UDIFF_CODES[c.instrument], c.token, ""]
        fields += [c.symbol, "", c.expiry, c.actual_expiry or c.expiry, strike, c.side or ""]
        fields += [c.name, c.open, c.high, c.low, c.close, c.last, c.prev, c.underlying_price]
        fields += [c.settle_price, c.oi, c.chg_oi, c.volume]
        fields += ["500" if c.turnover is None else c.turnover, c.trades]
        fields += ["F1", c.lot, "", "", "", "", ""]
        lines.append(",".join(str(f) for f in fields))
    return zip_of(f"BhavCopy_NSE_FO_0_0_0_{day.replace('-', '')}_F_0000.csv", lines)


def legacy_session_file(
    day: str,
    contracts,
    *,
    extra_lines=(),
    trade_day=None,
    option_header="OPTION_TYP",
    future_side="XX",
) -> bytes:
    """`option_header="OPTIONTYPE"` and `future_side="FF"` are spellings found in 2005 files."""
    stamp = pd.Timestamp(trade_day or day).strftime("%d-%b-%Y").upper()
    lines = [LEGACY_HEAD.replace("OPTION_TYP", option_header)]
    for c in contracts:
        expiry = pd.Timestamp(c.expiry).strftime("%d-%b-%Y")
        strike, side = (c.strike, c.side) if c.strike is not None else ("0", future_side)
        turnover = "1.5" if c.turnover is None else c.turnover
        fields = [c.instrument, c.symbol, expiry, strike, side, c.open, c.high, c.low, c.close]
        fields += [c.settle_price, c.volume, turnover, c.oi, c.chg_oi, stamp]
        lines.append(",".join(str(f) for f in fields) + ",")
    lines += list(extra_lines)
    name = "fo" + pd.Timestamp(day).strftime("%d%b%Y").upper() + "bhav.csv"
    return zip_of(name, lines)


def serve_master(http, file_date: str, contracts, **options) -> str:
    url = master_url(date.fromisoformat(file_date))
    http.payloads[url] = master_file(contracts, **options)
    return url


def serve_fo_session(http, day: str, contracts, **options) -> str:
    url, file_format = session_url(date.fromisoformat(day))
    maker = udiff_session_file if file_format == "udiff" else legacy_session_file
    http.payloads[url] = maker(day, contracts, **options)
    return url


def serve_day(http, session: str, previous: str, contracts, *, master_contracts=None):
    """Session file for `session` and the master generated at the end of `previous`."""
    serve_fo_session(http, session, contracts)
    serve_master(http, previous, contracts if master_contracts is None else master_contracts)


def serve_cm(http, day: str, rows):
    """A CM bhavcopy for underlying resolution; rows are equity-fixture `bar(...)` dicts."""
    return serve_session(http, day, rows)


HOLIDAYS_2023 = [("25-Dec-2023", "Christmas")]
"""A small 2023 list (the real Christmas holiday) so late-December 2023 sessions are `open`."""


def calendar_with_2023() -> CalendarFiles:
    """The usual recorded calendars plus `HOLIDAYS_2023`, for the legacy-to-UDiFF switch."""
    files = CalendarFiles()
    for kind in ("trading", "clearing"):
        files.payloads[calendar_url(kind, 2023)] = master_json(HOLIDAYS_2023)
    return files


def fo_lake(make_lake, clock, http, calendar_files: CalendarFiles | None = None, *, cm=True):
    """A lake with the real calendar, F&O and (optionally) CM bhavcopy sources, offline."""
    lake = make_lake()
    calendar = NseExchangeCalendarSource(first_retry_wait_seconds=0)
    calendar._download = calendar_files or CalendarFiles()
    lake.add_dataset(exchange_calendar, calendar)
    options = {"calendar": lake._fo_session_row, "clock": clock, "http": http}
    lake.add_dataset(nse_fo_contract_master, NseFoContractMasterSource(**options))
    lake.add_dataset(nse_fo_session_contracts, NseFoSessionContractsSource(**options))
    if cm:
        lake.add_dataset(
            nse_cm_bhavcopy,
            NseBhavcopySource(calendar=lake._cm_session_row, clock=clock, http=http),
        )
    return lake
