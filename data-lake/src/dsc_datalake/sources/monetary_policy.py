"""Parse official policy decision artifacts without confusing decision and effective time.

Archived HTML alone can establish a document's stated release schedule, not prove that
today's bytes match the original vintage. An unproven vintage remains unknown by default.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from fractions import Fraction
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

_DATE = r"[A-Za-z]+ \d{1,2}, \d{4}"
_RATE = r"(?:\d+/\d+|\d+(?:\.\d+|-\d+/\d+| \d+/\d+)?)"
IST = ZoneInfo("Asia/Kolkata")
ET = ZoneInfo("America/New_York")


class _Body(HTMLParser):
    def __init__(self, raw: bytes):
        super().__init__()
        self.parts: list[str] = []
        self.skip = set()
        self.feed(raw.decode("utf-8-sig"))
        self.close()

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style"}:
            self.skip.add(tag)

    def handle_endtag(self, tag):
        self.skip.discard(tag)

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)

    @property
    def value(self):
        text = " ".join(self.parts)
        text = text.replace("–", "-").replace("—", "-").replace("−", "-").replace(chr(0x2011), "-")
        return re.sub(r"\s+", " ", text).strip()


def fed_calendar_links(raw: bytes, *, start: date, end: date):
    """Discover published decision artifacts only; ignore minutes and future calendar slots."""
    if start > end:
        raise ValueError("Start date must not exceed end date")

    class Calendar(HTMLParser):
        def __init__(self):
            super().__init__()
            self.links = {}

        def handle_starttag(self, tag, attrs):
            href = dict(attrs).get("href")
            if tag != "a" or not href:
                return
            url = urlsplit(urljoin("https://www.federalreserve.gov/", href))
            if url.scheme != "https" or url.netloc != "www.federalreserve.gov":
                return
            match = re.fullmatch(r"/newsevents/pressreleases/monetary(\d{8})(a1?)\.htm", url.path)
            if not match:
                return
            day = datetime.strptime(match[1], "%Y%m%d").date()
            if start <= day <= end:
                self.links[day, match[2]] = urlunsplit((url.scheme, url.netloc, url.path, "", ""))

    calendar = Calendar()
    calendar.feed(raw.decode("utf-8-sig"))
    calendar.close()
    return [
        dict(
            day=day.isoformat(),
            kind="fed-statement" if suffix == "a" else "fed-implementation",
            url=url,
        )
        for (day, suffix), url in sorted(calendar.links.items())
    ]


def _utc(dt: datetime) -> str:
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError("Timestamp requires a timezone")
    return dt.astimezone(UTC).isoformat()


def _date(value: str) -> date:
    for fmt in ("%B %d, %Y", "%b %d, %Y"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            pass
    raise ValueError(f"Unsupported document date: {value}")


def _rate(value: str) -> float:
    if "/" not in value:
        return float(value)
    if "-" not in value and " " not in value:
        return float(Fraction(value))
    whole, part = re.split(r"[- ]", value)
    return float(int(whole) + Fraction(part))


def _single(values, field: str):
    unique = set(values)
    if len(unique) != 1:
        raise ValueError(f"Expected one unique {field}; got {len(unique)}")
    return unique.pop()


def _end_of_release_day(day: date, zone: ZoneInfo) -> datetime:
    return datetime.combine(day + timedelta(days=1), time(), zone)


@dataclass(frozen=True)
class Evidence:
    url: str
    raw: bytes

    @property
    def text(self) -> str:
        return _Body(self.raw).value

    @property
    def sha(self) -> str:
        return hashlib.sha256(self.raw).hexdigest()


def _fact(
    source,
    *,
    series,
    day,
    revision,
    value,
    release,
    basis,
    proven,
    effective_date=None,
    correction_published_at=None,
    correction_evidence_url=None,
    **extra,
):
    if revision < 1:
        raise ValueError("revision must be positive")
    if revision > 1 and proven:
        if correction_published_at is None or not correction_evidence_url:
            raise ValueError(
                "A verified correction requires its own publication clock and evidence URL"
            )
        _utc(correction_published_at)
        if correction_published_at <= release:
            raise ValueError("Correction clock must be later than the stated original release")
        release = correction_published_at
        basis = "exact"
    elif correction_published_at is not None or correction_evidence_url is not None:
        raise ValueError("Correction timing requires a proven later revision")
    if effective_date and effective_date < day:
        raise ValueError("Effective date precedes announcement date")
    return dict(
        series=series,
        key=day.isoformat(),
        revision=revision,
        value=value,
        effective_at=None,
        effective_date=effective_date.isoformat() if effective_date else None,
        published_at=_utc(release) if proven else None,
        timestamp_basis=basis if proven else "unknown",
        source_url=source.url,
        sha256=source.sha,
        stated_release_bound=_utc(release),
        correction_evidence_url=correction_evidence_url,
        **extra,
    )


def _fed_identity(source: Evidence, suffix: str) -> date:
    u = urlsplit(source.url)
    if u.scheme != "https" or u.netloc != "www.federalreserve.gov":
        raise ValueError("Expected the Federal Reserve's official site")
    match = re.fullmatch(r"/newsevents/pressreleases/monetary(\d{8})" + suffix + r"\.htm", u.path)
    if not match:
        raise ValueError("Unexpected Fed artifact type or canonical URL")
    day = datetime.strptime(match[1], "%Y%m%d").date()
    if not any(_date(x) == day for x in re.findall(_DATE, source.text)):
        raise ValueError("Fed artifact does not contain the date in its URL")
    return day


def _fed_release(source: Evidence, day: date):
    candidates = re.findall(
        r"For release at (\d{1,2}):(\d{2})\s*([ap])\.?m\.?\s*(EDT|EST|ET)\b",
        source.text,
        re.I,
    )
    if not candidates:
        return _end_of_release_day(day, ET), "verified_date_upper_bound"
    h, m, half, abbr = _single(
        [(int(h), int(m), a.lower(), z.upper()) for h, m, a, z in candidates],
        "Fed release time",
    )
    if not 1 <= h <= 12 or not 0 <= m <= 59:
        raise ValueError("Invalid Fed release time")
    release = datetime.combine(day, time(h % 12 + (12 if half == "p" else 0), m), ET)
    if abbr != "ET" and release.tzname() != abbr:
        raise ValueError("Fed EST/EDT label conflicts with calendar")
    return release, "exact"


def _fed_range(source: Evidence):
    pattern = (
        r"target range (?:for the federal funds rate )?"
        r"(?:by [0-9/]+ percentage points? )?(?:to|at|of) ("
        + _RATE
        + r")\s+(?:to|-)\s+("
        + _RATE
        + r")\s+(?:percent|per cent)"
    )
    # Statements record dissent separately; a dissenter's preferred range is not policy.
    operative_text = re.split(r"\bVoting (?:for|against)\b", source.text, maxsplit=1, flags=re.I)[0]
    low, high = _single(
        [
            (_rate(low_text), _rate(high_text))
            for low_text, high_text in re.findall(pattern, operative_text, re.I)
        ],
        "Fed target range",
    )
    if not 0 <= low <= high <= 30:
        raise ValueError("Fed target range invalid")
    return {"low_pct": low, "high_pct": high}


def fed_statement(source: Evidence, *, revision=1, proven=False, **timing):
    """Target as announced, including no-change meetings."""
    day = _fed_identity(source, "a")
    release, basis = _fed_release(source, day)
    return _fact(
        source,
        series="fed.target_announcement",
        day=day,
        revision=revision,
        value=_fed_range(source),
        release=release,
        basis=basis,
        proven=proven,
        **timing,
    )


def fed_implementation(source: Evidence, *, revision=1, proven=False, **timing):
    """Target in force, with a date-level effective clock distinct from release.

    Do not use a separate release's timestamp for the implementation note.
    """
    day = _fed_identity(source, "a1")
    release, basis = _fed_release(source, day)
    pattern = r"Effective (" + _DATE + r"), the Federal Open Market Committee directs the Desk"
    effective = _single(
        [_date(d) for d in re.findall(pattern, source.text, re.I)], "Fed directive effective date"
    )
    return _fact(
        source,
        series="fed.target_policy",
        day=day,
        revision=revision,
        value=_fed_range(source),
        release=release,
        basis=basis,
        proven=proven,
        effective_date=effective,
        **timing,
    )


def rbi_resolution(source: Evidence, *, day: date, revision=1, proven=False, **timing):
    u = urlsplit(source.url)
    query = parse_qs(u.query)
    if (
        u.scheme != "https"
        or u.netloc not in {"www.rbi.org.in", "rbi.org.in"}
        or u.path.lower()
        not in {"/scripts/bs_pressreleasedisplay.aspx", "/scripts/fs_pressrelease.aspx"}
        or not re.fullmatch(r"\d+", (query.get("prid") or [""])[0])
    ):
        raise ValueError("Expected an RBI press release, not an index or data series")
    contents = source.text
    if not any(_date(d) == day for d in re.findall(_DATE, contents)):
        raise ValueError("Verify the supplied RBI release date against the raw artifact")
    if not re.search(r"Resolution of the Monetary Policy Committee", contents, re.I):
        raise ValueError("Expected an MPC resolution")
    pattern = (
        r"(?:reduce|increase|keep|maintain|retain|cut|raise)\s+(?:the\s+)?policy repo rate"
        r"[^.;]{0,180}?\b(?:to|at)\s+("
        + _RATE
        + r")\s+(?:per cent|percent)(?P<effective>\s+with immediate effect)?"
    )
    # Match decimal separator via _RATE; the pre-rate clause excludes sentence boundaries.
    decisions = [
        (_rate(m.group(1)), bool(m.group("effective")))
        for m in re.finditer(pattern, contents, re.I)
    ]
    # Policy narrative may repeat the decided rate and omit implementation wording.
    rate = _single([r for r, _ in decisions], "RBI policy repo decision")
    if not 0 <= rate <= 30:
        raise ValueError("RBI repo rate invalid")
    immediate = any(flag for _, flag in decisions)
    unchanged = bool(
        re.search(
            r"(?:keep|maintain|retain)\s+(?:the\s+)?policy repo rate[^.;]{0,180}?\bunchanged\b",
            contents,
            re.I,
        )
    )
    stance = re.findall(
        r"(?:change|continue(?: with)?|retain|maintain|keep)\s+(?:the\s+)?(?:monetary policy |policy )?stance"
        r"(?: from [a-z '-]+)?(?: to| as| of)?\s+['’‘“\"]?(neutral|accommodative|withdrawal of accommodation)\b",
        contents,
        re.I,
    )
    return _fact(
        source,
        series="rbi.policy_repo",
        day=day,
        revision=revision,
        value=rate,
        release=_end_of_release_day(day, IST),
        basis="verified_date_upper_bound",
        proven=proven,
        effective_date=day if immediate or unchanged else None,
        stance_state=stance[0].lower() if len(set(map(str.lower, stance))) == 1 else None,
        **timing,
    )


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("kind", choices=["rbi", "fed-statement", "fed-implementation"])
    cli.add_argument("path", type=Path)
    cli.add_argument("url")
    cli.add_argument("--rbi-release-date", type=date.fromisoformat)
    cli.add_argument("--revision", type=int, default=1)
    cli.add_argument(
        "--attest-vintage",
        action="store_true",
        help="Reviewed evidence proves these bytes' release vintage",
    )
    cli.add_argument("--correction-published-at", type=datetime.fromisoformat)
    cli.add_argument("--correction-evidence-url")
    args = cli.parse_args()
    source = Evidence(args.url, args.path.read_bytes())
    kwargs = dict(
        revision=args.revision,
        proven=args.attest_vintage,
        correction_published_at=args.correction_published_at,
        correction_evidence_url=args.correction_evidence_url,
    )
    if args.kind == "rbi":
        if args.rbi_release_date is None:
            cli.error("RBI requires --rbi-release-date from official evidence")
        row = rbi_resolution(source, day=args.rbi_release_date, **kwargs)
    elif args.kind == "fed-statement":
        row = fed_statement(source, **kwargs)
    else:
        row = fed_implementation(source, **kwargs)
    print(json.dumps(row, sort_keys=True))


if __name__ == "__main__":
    main()
