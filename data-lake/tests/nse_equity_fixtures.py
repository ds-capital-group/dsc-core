"""Synthetic NSE CM bhavcopy files and a lake wired like the real one, for equity price tests.

The files use NSE's real legacy and UDiFF layouts. Their rows are made up (synthetic test
fixtures, not NSE records); ISINs get valid check digits so identity code treats them as real.
"""

import io
import zipfile

import pandas as pd
from corporate_action_fixtures import FakeHttp
from nse_calendar_fixtures import CLEARING_2024, TRADING_2024, master_json

from dsc_datalake.datasets import (
    corporate_action_notices,
    corporate_action_observation_log,
    corporate_action_observations,
    exchange_calendar,
    nse_cm_bhavcopy,
)
from dsc_datalake.datasets.security_master import clean_isin
from dsc_datalake.sources.nse_bhavcopy import NseBhavcopySource, bhavcopy_url
from dsc_datalake.sources.nse_corporate_actions import NseCorporateActionSource
from dsc_datalake.sources.nse_exchange_calendar import NseExchangeCalendarSource, master_url


def make_isin(body: str) -> str:
    """An ISIN from its first 11 characters, with a correct check digit."""
    for digit in "0123456789":
        try:
            return clean_isin(body + digit)
        except ValueError:
            continue
    raise ValueError(body)


ACME = make_isin("INE002A0101")  # equity share (type 01)
BETA = make_isin("INE467B0102")
GAMMA = make_isin("INE123C0101")
ETF = make_isin("INF204KB14I")  # fund unit trading in series EQ
BOND = make_isin("INE338I0709")  # debenture (type 07)
PREF = make_isin("INE999D0401")  # preference share (type 04)
DVR = make_isin("IN9155A0102")  # differential-voting equity share class


def bar(
    symbol,
    close,
    *,
    series="EQ",
    isin=ACME,
    prev=None,
    open=None,
    high=None,
    low=None,
    last=None,
    volume=1000,
    turnover=None,
    trades=10,
):
    """One bhavcopy row. Unset prices default around `close`; "" writes an empty field."""
    return {
        "symbol": symbol,
        "series": series,
        "isin": isin,
        "open": close if open is None else open,
        "high": close * 1.01 if high is None else high,
        "low": close * 0.99 if low is None else low,
        "close": close,
        "last": close if last is None else last,
        "prev": close if prev is None else prev,
        "volume": volume,
        "turnover": round(close * volume, 2) if turnover is None else turnover,
        "trades": trades,
    }


def _text(value) -> str:
    return "" if value is None else str(value)


def legacy_file(day: str, rows, *, with_isin=True) -> bytes:
    """A cmDDMONYYYYbhav.csv.zip; without ISIN/TOTALTRADES like files before 22-Jun-2011."""
    stamp = pd.Timestamp(day).strftime("%d-%b-%Y").upper()
    head = "SYMBOL,SERIES,OPEN,HIGH,LOW,CLOSE,LAST,PREVCLOSE,TOTTRDQTY,TOTTRDVAL,TIMESTAMP"
    lines = [head + (",TOTALTRADES,ISIN," if with_isin else ",")]
    for r in rows:
        fields = [r["symbol"], r["series"], r["open"], r["high"], r["low"], r["close"]]
        fields += [r["last"], r["prev"], r["volume"], r["turnover"], stamp]
        if with_isin:
            fields += [r["trades"], r["isin"]]
        lines.append(",".join(_text(f) for f in fields) + ",")
    return zip_of("cm" + pd.Timestamp(day).strftime("%d%b%Y").upper() + "bhav.csv", lines)


UDIFF_HEAD = (
    "TradDt,BizDt,Sgmt,Src,FinInstrmTp,FinInstrmId,ISIN,TckrSymb,SctySrs,XpryDt,"
    "FininstrmActlXpryDt,StrkPric,OptnTp,FinInstrmNm,OpnPric,HghPric,LwPric,ClsPric,LastPric,"
    "PrvsClsgPric,UndrlygPric,SttlmPric,OpnIntrst,ChngInOpnIntrst,TtlTradgVol,TtlTrfVal,"
    "TtlNbOfTxsExctd,SsnId,NewBrdLotQty,Rmks,Rsvd1,Rsvd2,Rsvd3,Rsvd4"
)


def udiff_file(day: str, rows, *, segment="CM") -> bytes:
    lines = [UDIFF_HEAD]
    for r in rows:
        fields = [day, day, segment, "NSE", "STK", "1", r["isin"], r["symbol"], r["series"]]
        fields += ["", "", "", "", f"{r['symbol']} LTD", r["open"], r["high"], r["low"]]
        fields += [r["close"], r["last"], r["prev"], "", r["close"], "", "", r["volume"]]
        fields += [r["turnover"], r["trades"], "F1", "1", "", "", "", "", ""]
        lines.append(",".join(_text(f) for f in fields))
    return zip_of(f"BhavCopy_NSE_CM_0_0_0_{day.replace('-', '')}_F_0000.csv", lines)


def zip_of(name, lines) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(name, "\n".join(lines) + "\n")
    return buffer.getvalue()


def serve_session(http: FakeHttp, day: str, rows, **options):
    """Publish one session file at NSE's URL for that day, in the format NSE uses then."""
    url, file_format = bhavcopy_url(pd.Timestamp(day).date())
    maker = udiff_file if file_format == "udiff" else legacy_file
    http.payloads[url] = maker(day, rows, **options)
    return url


def url_of(day: str) -> str:
    return bhavcopy_url(pd.Timestamp(day).date())[0]


CALENDAR_YEARS = {
    2024: (TRADING_2024, CLEARING_2024),
    2025: ([("26-Feb-2025", "Mahashivratri")], [("26-Feb-2025", "Mahashivratri")]),
    2018: ([("26-Jan-2018", "Republic Day")], [("26-Jan-2018", "Republic Day")]),
}


class CalendarFiles:
    """NSE holiday masters by URL, editable by tests; records every download."""

    def __init__(self):
        self.payloads = {}
        for year, (trading, clearing) in CALENDAR_YEARS.items():
            self.payloads[master_url("trading", year)] = master_json(trading)
            self.payloads[master_url("clearing", year)] = master_json(clearing)
        self.calls: list[str] = []

    def __call__(self, url):
        self.calls.append(url)
        if url not in self.payloads:
            return b"{}"  # NSE answers years without a list with an empty document
        value = self.payloads[url]
        if isinstance(value, Exception):
            raise value
        return value


def equity_lake(make_lake, clock, http, calendar_files, *, listing=None, **options):
    """A lake with only the real calendar and bhavcopy datasets and sources, offline.

    `listing` ({ticker: [{"series", "isin"}]}) also adds NSE corporate actions over `http`;
    other options (e.g. `equity_evidence`) go to the lake.
    """
    lake = make_lake(**options)
    calendar = NseExchangeCalendarSource(first_retry_wait_seconds=0)
    calendar._download = calendar_files
    lake.add_dataset(exchange_calendar, calendar)
    lake.add_dataset(
        nse_cm_bhavcopy,
        NseBhavcopySource(calendar=lake._cm_session_row, clock=clock, http=http),
    )
    if listing is not None:
        actions = NseCorporateActionSource(
            listing=lambda ticker: listing.get(ticker, []), clock=clock, http=http
        )
        for dataset in (
            corporate_action_observations,
            corporate_action_notices,
            corporate_action_observation_log,
        ):
            lake.add_dataset(dataset, actions)
    return lake
