"""Reviewed equity identity: dated (symbol, series) aliases, security lineage and sessions.

NSE session files before 22-Jun-2011 have no ISIN column, so nothing in them says which
security a ticker was. An approved `identity_alias` fact says that `(symbol, series)` was
ISIN X from `valid_from` to `valid_to`; bars matched through one get identity basis
`approved_alias`. AE/BE/EQ moves are separate aliases, never inferred.

A `security_lineage` fact says that `pre_isin` became `post_isin` on `effective_at` (a
face-value split, partly-paid conversion or plain ISIN change). ISINs joined by lineage facts
share a `lineage_id`; an ISIN in no lineage fact is its own lineage (`lineage_id` equals its
`instrument_id`). Adjustment joins on `lineage_id`, so an ISIN change without a lineage fact
stays a break.

An approved `session` fact says NSE was open or closed on a day the holiday master doesn't
cover (before 2011), e.g. from an NSE press release. Aliases say nothing about sessions.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date

from dsc_datalake.datasets.security_master import AmbiguousIdentityError, security_id

IDENTITY_VERSION = "equity-identity-1"
"""Version of the alias, lineage and session-fact rules. Pins record it."""

NAMESPACE = uuid.UUID("5f0f6f5e-2f4b-4d8a-9a51-1f2d6c3e7b90")


@dataclass(frozen=True)
class IdentityAlias:
    isin: str
    symbol: str
    series: str
    valid_from: date
    valid_to: date
    fact_id: str

    def covers(self, day: date) -> bool:
        return self.valid_from <= day <= self.valid_to


@dataclass(frozen=True)
class SecurityLineage:
    pre_isin: str
    post_isin: str
    effective_at: date
    relationship: str
    fact_id: str


def identity_aliases(evidence) -> list[IdentityAlias]:
    return [
        IdentityAlias(
            isin=f.get("isin"),
            symbol=str(f.get("symbol")).upper(),
            series=str(f.get("series")).upper(),
            valid_from=date.fromisoformat(f.get("valid_from")),
            valid_to=date.fromisoformat(f.get("valid_to")),
            fact_id=f.fact_id,
        )
        for f in evidence.facts("identity_alias")
    ]


def security_lineages(evidence) -> list[SecurityLineage]:
    return [
        SecurityLineage(
            pre_isin=f.get("pre_isin"),
            post_isin=f.get("post_isin"),
            effective_at=date.fromisoformat(f.get("effective_at")),
            relationship=f.get("relationship"),
            fact_id=f.fact_id,
        )
        for f in evidence.facts("security_lineage")
    ]


def session_facts(evidence, segment: str = "CM") -> dict[date, tuple[str, str]]:
    """{day: (status, fact_id)} from approved session facts for one segment."""
    found: dict[date, tuple[str, str]] = {}
    for fact in evidence.facts("session"):
        if fact.get("segment") != segment:
            continue
        day = date.fromisoformat(fact.get("date"))
        if day in found and found[day][0] != fact.get("status"):
            raise AmbiguousIdentityError(
                f"Approved session facts {found[day][1]} and {fact.fact_id} disagree about {day}"
            )
        found[day] = (fact.get("status"), fact.fact_id)
    return found


def aliases_on(aliases: Iterable[IdentityAlias], day: date) -> list[IdentityAlias]:
    """Aliases in force on `day`. Two for one ISIN on one day raise AmbiguousIdentityError."""
    found = [a for a in aliases if a.covers(day)]
    seen: dict[str, IdentityAlias] = {}
    for alias in found:
        other = seen.get(alias.isin)
        if other is not None:
            raise AmbiguousIdentityError(
                f"Approved aliases {other.fact_id} ({other.symbol} {other.series}) and "
                f"{alias.fact_id} ({alias.symbol} {alias.series}) both claim {alias.isin} on {day}"
            )
        seen[alias.isin] = alias
    return found


def lineage_table(lineages: Iterable[SecurityLineage]) -> dict[str, str]:
    """{isin: lineage_id} for every ISIN named in a lineage fact (connected components)."""
    parent: dict[str, str] = {}

    def root(isin: str) -> str:
        parent.setdefault(isin, isin)
        while parent[isin] != isin:
            parent[isin] = parent[parent[isin]]
            isin = parent[isin]
        return isin

    for link in lineages:
        a, b = root(link.pre_isin), root(link.post_isin)
        if a != b:
            parent[max(a, b)] = min(a, b)
    groups: dict[str, list[str]] = {}
    for isin in list(parent):
        groups.setdefault(root(isin), []).append(isin)
    table = {}
    for members in groups.values():
        name = "lin_" + uuid.uuid5(NAMESPACE, "|".join(sorted(members))).hex
        for isin in members:
            table[isin] = name
    return table


def lineage_of(isin: str | None, table: Mapping[str, str]) -> str | None:
    """The lineage of an ISIN: its lineage fact group, else its own instrument_id."""
    if not isinstance(isin, str) or not isin:
        return None
    if isin in table:
        return table[isin]
    try:
        return security_id(isin)
    except ValueError:
        return None


def bridging_fact(
    lineages: Iterable[SecurityLineage], before: str, after: str, day: date
) -> SecurityLineage | None:
    """The lineage fact that turns ISIN `before` into `after` effective on or before `day`."""
    for link in lineages:
        if link.pre_isin == before and link.post_isin == after and link.effective_at <= day:
            return link
    return None
