"""Small, hand-checkable NSE corporate-action fixtures shaped like NSE's real JSON and files."""

import io
import json
import zipfile
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pandas as pd

from dsc_datalake import build_ledger
from dsc_datalake.checks import fix_column_types
from dsc_datalake.datasets.corporate_actions import (
    corporate_action_notices,
    corporate_action_observations,
)
from dsc_datalake.datasets.security_master import listing_id, security_id
from dsc_datalake.sources.nse_corporate_actions import parse_actions, parse_notices
from dsc_datalake.sources.nse_http import checked
from dsc_datalake.sources.source import SourceError

INDIA = ZoneInfo("Asia/Kolkata")
ISIN = "INE002A01018"
OLD_ISIN = "INE467B01029"
SERVED = [
    {
        "series": "EQ",
        "isin": ISIN,
        "instrument_id": security_id(ISIN),
        "listing_id": listing_id(security_id(ISIN), "NSE"),
    }
]


def record(subject, ex="-", rec=None, *, symbol="ACME", series="EQ", isin=ISIN, bc="-"):
    """One record as /api/corporates-corporateActions writes it."""
    return {
        "symbol": symbol,
        "series": series,
        "subject": subject,
        "exDate": ex,
        "recDate": ex if rec is None else rec,
        "bcStartDate": bc,
        "bcEndDate": "-",
        "ndStartDate": "-",
        "ndEndDate": "-",
        "caBroadcastDate": None,
        "comp": "Acme Limited",
        "isin": isin,
        "faceVal": "10",
        "ind": "-",
    }


def notice(text, when, *, category="Record Date", seq="1", disseminated=True, symbol="ACME"):
    """One record as /api/corporate-announcements writes it ("dd-Mon-yyyy HH:MM:SS" India)."""
    return {
        "symbol": symbol,
        "desc": category,
        "attchmntText": text,
        "an_dt": when,
        "exchdisstime": when if disseminated else "-",
        "seq_id": seq,
        "attchmntFile": f"https://nsearchives.nseindia.com/corporate/{symbol}_{seq}.pdf",
        "sm_isin": ISIN,
        "sm_name": "Acme Limited",
    }


def observe(records, notices=(), *, at, symbol="NSE:ACME", listing=SERVED):
    raw = json.dumps(records).encode()
    actions = parse_actions(
        raw, symbol=symbol, observed_at=at, url="https://nse/a", listing=listing
    )
    found = parse_notices(
        json.dumps(list(notices)).encode(), symbol=symbol, observed_at=at, url="https://nse/n"
    )
    return (
        fix_column_types(actions, corporate_action_observations),
        fix_column_types(found, corporate_action_notices),
    )


def ledger_from(*observations, **options):
    """observations: (aware time, records, notices) tuples, in any order."""
    parts = [observe(records, notices, at=at) for at, records, notices in observations]
    return build_ledger(
        pd.concat([p[0] for p in parts], ignore_index=True),
        pd.concat([p[1] for p in parts], ignore_index=True),
        **options,
    )


def india(*parts) -> datetime:
    return datetime(*parts, tzinfo=INDIA)


def bhav(day, *rows, url="https://nsearchives.nseindia.com/x.zip", sha="a" * 64):
    """Reference bhavcopy rows: (symbol, prev_close, close, isin)."""
    return pd.DataFrame(
        [
            {
                "session": day,
                "symbol": symbol,
                "series": "EQ",
                "isin": isin,
                "close": close,
                "prev_close": prev,
                "evidence_url": url,
                "evidence_sha256": sha,
            }
            for symbol, prev, close, isin in rows
        ]
    )


def prices(symbol, rows):
    """Raw prices: (date, close, volume); open/high/low equal the close."""
    frame = pd.DataFrame(rows, columns=["date", "close", "volume"])
    frame["date"] = pd.to_datetime(frame["date"])
    frame.insert(0, "symbol", symbol)
    for column in ("open", "high", "low"):
        frame[column] = frame["close"]
    return frame


def legacy_zip(day: str, rows) -> bytes:
    """A legacy cmDDMONYYYYbhav.csv.zip: rows are (symbol, close, prev_close, isin)."""
    stamp = pd.Timestamp(day).strftime("%d-%b-%Y").upper()
    lines = [
        "SYMBOL,SERIES,OPEN,HIGH,LOW,CLOSE,LAST,PREVCLOSE,TOTTRDQTY,TOTTRDVAL,TIMESTAMP,TOTALTRADES,ISIN,"
    ]
    for symbol, close, prev, isin in rows:
        lines.append(
            f"{symbol},EQ,{close},{close},{close},{close},{close},{prev},100,1000.5,{stamp},10,{isin},"
        )
    return _zip("cm" + pd.Timestamp(day).strftime("%d%b%Y").upper() + "bhav.csv", lines)


def udiff_zip(day: str, rows) -> bytes:
    head = (
        "TradDt,BizDt,Sgmt,Src,FinInstrmTp,FinInstrmId,ISIN,TckrSymb,SctySrs,XpryDt,"
        "FininstrmActlXpryDt,StrkPric,OptnTp,FinInstrmNm,OpnPric,HghPric,LwPric,ClsPric,LastPric,"
        "PrvsClsgPric,UndrlygPric,SttlmPric,OpnIntrst,ChngInOpnIntrst,TtlTradgVol,TtlTrfVal,"
        "TtlNbOfTxsExctd,SsnId,NewBrdLotQty,Rmks,Rsvd1,Rsvd2,Rsvd3,Rsvd4"
    )
    lines = [head]
    for symbol, close, prev, isin in rows:
        lines.append(
            f"{day},{day},CM,NSE,STK,1,{isin},{symbol},EQ,,,,,{symbol} LTD,{close},{close},{close},"
            f"{close},{close},{prev},,{close},,,100,1000.5,10,F1,1,,,,,"
        )
    return _zip(f"BhavCopy_NSE_CM_0_0_0_{day.replace('-', '')}_F_0000.csv", lines)


def _zip(name, lines) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(name, "\n".join(lines) + "\n")
    return buffer.getvalue()


class FakeHttp:
    """Stands in for NseHttp: answers by URL prefix and records every URL asked for.

    A value may be bytes, None (a 404), an exception to raise, or a callable returning bytes.
    """

    def __init__(self):
        self.payloads: dict[str, object] = {}
        self.calls: list[str] = []

    def get(self, url, *, accept, what, missing_ok=False, check=None):
        self.calls.append(url)
        for prefix in sorted(self.payloads, key=len, reverse=True):
            if url.startswith(prefix):
                value = self.payloads[prefix]
                if isinstance(value, Exception):
                    raise value
                if callable(value):
                    value = value()
                if value is None:
                    if missing_ok:
                        return None
                    raise SourceError(f"404 for {what}")
                return checked(value, check, what=what, url=url)
        if missing_ok:
            return None
        raise AssertionError(f"unexpected URL {url}")

    def count(self, prefix):
        return sum(url.startswith(prefix) for url in self.calls)


NOW = datetime(2025, 1, 10, 14, 30, tzinfo=UTC)
