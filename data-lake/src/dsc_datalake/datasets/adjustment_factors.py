"""Price and volume adjustment factors from the corporate-action ledger, kept apart from prices.

Conventions (`CONVENTIONS`):

- `split_adjusted`: splits, consolidations and bonus issues only. Returns exclude dividends,
  so a dividend shows up as a price drop on its ex-date.
- `special_dividend_adjusted`: as above, plus dividends NSE labels "special" (or above an
  explicit `extraordinary_threshold`). Ordinary dividends still show as price drops.
- `total_return`: as above, plus every cash dividend, as if reinvested.

Reviewed rights/demerger/merger terms, when the caller supplies them, apply in every
convention because those events break price continuity otherwise.

Factor direction and boundary: an event with ex-date t has price factor f. Every price on a
date d strictly before t is multiplied by f; the ex-date itself is already on the new basis.
`adjust_prices` anchors at `anchor` (default: each symbol's last date): adjusted(d) =
raw(d) * C(d) / C(anchor), where C(d) is the product of factors of events after d. So the
anchor day's prices equal raw prices, and returns do not depend on the anchor.

- Share event (a holder of `old` shares ends with `new`): f = old/new; volume factor new/old.
- Cash dividends D on one ex-date: f = 1 - sum(D) / P, where P is the raw close of the
  security's last session before the ex-date (NSE's ex-date bhavcopy `prev_close`). P must be
  raw: it is the price the dividend was paid against, and the factor is then basis-free.
- Rights (reviewed): f = TERP / P, TERP = (held * P + new * issue) / (held + new); volume
  factor 1.0, because the parent share count doesn't change on the ex-date (new shares are
  allotted later and are a holdings event). Explicit reviewed factor (e.g. demerger): f as
  given; volume 1.

A dividend and a share event on the same ex-date are unresolved: the per-share amount's share
base is not stated. Dividends whose total on one ex-date is at or above P are unresolved,
even when each one alone is below P.
"""

from __future__ import annotations

import json
import math
from collections.abc import Iterable, Mapping

import pandas as pd

from dsc_datalake.datasets.corporate_actions import (
    CAPITAL_EVENTS,
    INDIA_TIMEZONE,
    KNOWN_AT_STATUSES,
    PARSER_VERSION,
    SHARE_EVENTS,
    HolderEvent,
    PortfolioEntitlementTerms,
    PriceAdjustmentTerms,
    ReviewedTerms,
)
from dsc_datalake.datasets.equity_identity import lineage_of
from dsc_datalake.datasets.security_master import clean_isin, listing_id, security_id
from dsc_datalake.temporal import SourceAvailabilityUnknownError, known_by, latest

FACTOR_VERSION = "factors-5"
"""Version of the factor methodology. Independent of PARSER_VERSION and dataset versions.
4: require a finite positive reference; observed factors also bind references to each action."""

CONVENTIONS = ("split_adjusted", "special_dividend_adjusted", "total_return")
PRICE_BASES = ("raw", "provider_adjusted")
"""raw: exchange prices as traded (e.g. NSE bhavcopy). provider_adjusted: a provider already
applied its own splits/bonuses, and possibly its own rights/demerger factors, which Yahoo
`stock_daily_prices` does (RELIANCE 2020 rights and 2023 demerger). Anything else is rejected."""

DERIVATIVE_COLUMNS = {"expiry", "strike", "option_type", "instrument_type", "contract_id"}
FO_FRAMES = {"nse_fo_prices", "nse_fo_roll_map", "nse_continuous_futures"}
"""`attrs["dsc_frame"]` markers of F&O query results; equity factors never apply to them."""
PRICE_COLUMNS = ["open", "high", "low", "close"]

FACTOR_COLUMNS = [
    "symbol",
    "ex_date",
    "action_id",
    "entitlement_id",
    "entitlement_type",
    "dividend_kind",
    "dividend_class_basis",
    "cash_amount",
    "share_ratio",
    "reference_close",
    "reference_status",
    "reference_url",
    "reference_sha256",
    "price_factor",
    "volume_factor",
    "in_convention",
    "status",
    "status_reason",
    "instrument_id",
    "listing_id",
    "isin",
    "identity_basis",
    "evidence_ref",
    "terms_method",
    "terms_fact_id",
    "lineage_id",
    "pre_event_instrument_id",
    "post_event_instrument_id",
    "action_source_available_at",
    "reference_available_at",
    "terms_available_at",
    "factor_available_at",
    "fact_ids",
    "convention",
    "factor_version",
    "parser_version",
]

REFERENCE_COLUMNS = [
    "symbol",
    "ex_date",
    "reference_status",
    "reference_close",
    "ex_date_close",
    "reference_symbol",
    "reference_series",
    "reference_isin",
    "reference_match",
    "reference_url",
    "reference_sha256",
]


class IncompatibleAdjustmentError(ValueError):
    """The prices' basis and the requested adjustment would double-adjust or can't be combined."""


class UnresolvedAdjustmentError(LookupError):
    """An event the convention needs has no proven factor; the series would be discontinuous."""

    def __init__(self, events: pd.DataFrame):
        self.events = events
        listed = ", ".join(
            f"{r.symbol} {pd.Timestamp(r.ex_date).date()} {r.entitlement_type} ({r.status_reason})"
            for r in events.itertuples()
        )
        super().__init__(
            f"Unresolved events would break the adjusted series: {listed}. Supply reviewed "
            "terms or pass on_unresolved='flag' to mark continuity breaks instead."
        )


def reference_prices(
    entitlements: pd.DataFrame,
    bhavcopies: Mapping[str, pd.DataFrame | Exception],
    reported_isins: Mapping[str, str | None] | None = None,
    *,
    match_issuer: bool = False,
) -> pd.DataFrame:
    """Raw reference closes per (symbol, ex-date) from ex-date bhavcopies keyed by ISO date.

    Observed replay binds each action to its reported ISIN when available, including across a
    rename. The diagnostic path keeps the ticker-and-series lookup with a unique ISIN fallback.
    Missing or ambiguous evidence yields a status.
    """
    rows = []
    keys = ["action_id"] if match_issuer else ["symbol", "ex_date", "series"]
    wanted = entitlements.dropna(subset=["ex_date"]).drop_duplicates(keys)
    for entitlement in wanted.itertuples():
        day = pd.Timestamp(entitlement.ex_date).date().isoformat()
        base = {
            "symbol": entitlement.symbol,
            "ex_date": pd.Timestamp(entitlement.ex_date),
            **dict.fromkeys(REFERENCE_COLUMNS[3:]),
        }
        if match_issuer:
            base["action_id"] = entitlement.action_id
        file = bhavcopies.get(day)
        if file is None or isinstance(file, Exception):
            rows.append({**base, "reference_status": "unavailable"})
            continue
        if file.empty:
            rows.append({**base, "reference_status": "not_a_session"})
            continue
        ticker = entitlement.symbol.split(":", 1)[1]
        match = file[(file["symbol"] == ticker) & (file["series"] == entitlement.series)]
        how = "symbol"
        isin = (reported_isins or {}).get(entitlement.action_id)
        if match_issuer and pd.notna(isin):
            try:
                isin = clean_isin(isin)
            except ValueError:
                rows.append({**base, "reference_status": "invalid_reported_isin"})
                continue
            at_ticker = match
            match = file[file["isin"].astype("string").str.upper().eq(isin)]
            if match.empty and not at_ticker.empty:
                rows.append({**base, "reference_status": "identity_mismatch"})
                continue
            if len(match) > 1:
                in_series = match[match["series"] == entitlement.series]
                if not in_series.empty:
                    match = in_series
                at_symbol = match[match["symbol"] == ticker]
                if not at_symbol.empty:
                    match = at_symbol
            how = "reported_isin"
        elif match.empty and pd.notna(isin):
            match = file[file["isin"] == isin]
            how = "reported_isin"
        if len(match) != 1:
            status = "ambiguous_identity" if match_issuer and len(match) > 1 else "not_in_bhavcopy"
            rows.append({**base, "reference_status": status})
            continue
        row = match.iloc[0]
        rows.append(
            {
                **base,
                "reference_status": "found",
                "reference_close": row["prev_close"],
                "ex_date_close": row["close"],
                "reference_symbol": row["symbol"],
                "reference_series": row["series"],
                "reference_isin": None if pd.isna(row["isin"]) else row["isin"],
                "reference_match": how,
                "reference_url": row["evidence_url"],
                "reference_sha256": row["evidence_sha256"],
            }
        )
    columns = [*REFERENCE_COLUMNS, "action_id"] if match_issuer else REFERENCE_COLUMNS
    return pd.DataFrame(rows, columns=columns)


def _reference_price_problem(price) -> str | None:
    if pd.isna(price):
        return "reference_price_missing"
    if not math.isfinite(price) or price <= 0:
        return "reference_price_invalid"
    return None


def _identity(isin: str | None) -> tuple[str | None, str | None, str | None, str]:
    if not isin:
        return None, None, None, "unverified"
    try:
        instrument = security_id(isin)
    except ValueError:
        return None, None, None, "unverified"
    return instrument, listing_id(instrument, "NSE"), isin, "nse_bhavcopy_isin_on_ex_date"


def _in_convention(kind: str, dividend_kind: str | None, convention: str) -> bool:
    if kind in SHARE_EVENTS or kind in CAPITAL_EVENTS:
        return True
    if kind == "cash_dividend":
        return convention == "total_return" or (
            convention == "special_dividend_adjusted" and dividend_kind == "special"
        )
    return False


def event_factors(
    entitlements: pd.DataFrame,
    reference: pd.DataFrame | None = None,
    *,
    convention: str = "total_return",
    reviewed_terms: Iterable[ReviewedTerms | PriceAdjustmentTerms] = (),
    extraordinary_threshold: float | None = None,
) -> pd.DataFrame:
    """One factor row per entitlement, with why it does or doesn't apply.

    `status` is applied, not_in_convention, not_adjusted, unresolved or inactive (withdrawn,
    cancelled or superseded records). `in_convention` says whether the convention needs it;
    an unresolved row with in_convention=True breaks continuity.
    """
    if convention not in CONVENTIONS:
        raise ValueError(f"convention must be one of {CONVENTIONS}, not {convention!r}")
    if extraordinary_threshold is not None and not 0 < extraordinary_threshold < 1:
        raise ValueError("extraordinary_threshold must be a fraction between 0 and 1")
    reviewed = {(t.symbol, pd.Timestamp(t.ex_date), t.entitlement_type): t for t in reviewed_terms}
    refs = {}
    by_action = reference is not None and "action_id" in reference.columns
    if reference is not None and not reference.empty:
        refs = {
            r.action_id if by_action else (r.symbol, pd.Timestamp(r.ex_date)): r
            for r in reference.itertuples()
        }
    share_days = {
        (r.symbol, pd.Timestamp(r.ex_date))
        for r in entitlements.itertuples()
        if r.entitlement_type in SHARE_EVENTS
        and r.status == "supported"
        and r.record_status == "active"
        and pd.notna(r.ex_date)
    }
    rows = []
    for e in entitlements.itertuples():
        ex = pd.Timestamp(e.ex_date) if pd.notna(e.ex_date) else pd.NaT
        ref = refs.get(e.action_id if by_action else (e.symbol, ex))
        reference_close = None if ref is None else ref.reference_close
        reference_problem = _reference_price_problem(reference_close)
        instrument, listing, isin, basis = _identity(None if ref is None else ref.reference_isin)
        kind = e.dividend_kind
        class_basis = "nse_label" if e.entitlement_type == "cash_dividend" else None
        row = {
            "symbol": e.symbol,
            "ex_date": ex,
            "action_id": e.action_id,
            "entitlement_id": e.entitlement_id,
            "entitlement_type": e.entitlement_type,
            "dividend_kind": kind,
            "dividend_class_basis": class_basis,
            "cash_amount": e.cash_amount,
            "share_ratio": e.share_ratio,
            "reference_close": reference_close,
            "reference_status": None if ref is None else ref.reference_status,
            "reference_url": None if ref is None else ref.reference_url,
            "reference_sha256": None if ref is None else ref.reference_sha256,
            "price_factor": None,
            "volume_factor": None,
            "in_convention": False,
            "status": "unresolved",
            "status_reason": e.status_reason,
            "instrument_id": instrument,
            "listing_id": listing,
            "isin": isin,
            "identity_basis": basis,
            "evidence_ref": None,
            "terms_method": None,
            "terms_fact_id": None,
            "lineage_id": instrument,
            "pre_event_instrument_id": instrument,
            "post_event_instrument_id": instrument,
            "action_source_available_at": getattr(e, "source_available_at", None),
            "reference_available_at": None,
            "terms_available_at": None,
            "factor_available_at": None,
            "fact_ids": getattr(e, "fact_ids", None) or "[]",
            "convention": convention,
            "factor_version": FACTOR_VERSION,
            "parser_version": PARSER_VERSION,
        }
        if (
            e.entitlement_type == "cash_dividend"
            and e.status == "supported"
            and extraordinary_threshold is not None
            and reference_problem is None
            and e.cash_amount / reference_close >= extraordinary_threshold
            and kind != "special"
        ):
            row["dividend_kind"] = kind = "special"
            row["dividend_class_basis"] = f"threshold_{extraordinary_threshold:g}"
        row["in_convention"] = _in_convention(e.entitlement_type, kind, convention)
        when = getattr(e, "known_at_status", None)
        if (
            isinstance(when, str)
            and when != "known"
            and e.record_status in ("active", "ambiguous")
            and e.status != "not_adjusted"
        ):
            # Under known_at, the terms that were public at that moment can't be proven.
            if e.entitlement_type in SHARE_EVENTS + CAPITAL_EVENTS or e.status == "unrecognized":
                row["in_convention"] = True
            row.update(
                status="unresolved" if row["in_convention"] else "not_in_convention",
                status_reason=when,
            )
            rows.append(row)
            continue
        if e.record_status != "active":
            if e.record_status == "ambiguous":
                row.update(status="unresolved", status_reason="same_key_assertions")
                row["in_convention"] = e.entitlement_type != "cash_dividend" or row["in_convention"]
            elif _withdrawn_after_ex_date(e):
                # NSE dropping an event that already took effect is an anomaly, not a cancellation.
                row.update(status="unresolved", status_reason="withdrawn_after_ex_date")
                row["in_convention"] = (
                    e.entitlement_type in SHARE_EVENTS + CAPITAL_EVENTS or (row["in_convention"])
                )
            else:
                row.update(status="inactive", status_reason=e.record_status, in_convention=False)
            rows.append(row)
            continue
        if e.status == "not_adjusted":
            row.update(status="not_adjusted", price_factor=1.0, volume_factor=1.0)
            row["in_convention"] = False
        elif e.entitlement_type in SHARE_EVENTS and e.status == "supported":
            row.update(
                status="applied",
                status_reason=None,
                price_factor=e.old_shares / e.new_shares,
                volume_factor=e.new_shares / e.old_shares,
            )
        elif e.entitlement_type == "cash_dividend" and e.status == "supported":
            row["volume_factor"] = 1.0
            if (e.symbol, ex) in share_days:
                row["status_reason"] = "same_day_cash_and_share_event"
            elif reference_problem is not None:
                if ref is not None and ref.reference_status != "found":
                    row["status_reason"] = f"reference_{ref.reference_status}"
                else:
                    row["status_reason"] = reference_problem
            elif e.cash_amount >= reference_close:
                row["status_reason"] = "dividend_not_below_reference"
            else:
                row["price_factor"] = 1 - e.cash_amount / reference_close
                row["status"] = "applied" if row["in_convention"] else "not_in_convention"
                row["status_reason"] = None
            if row["status"] == "unresolved" and not row["in_convention"]:
                row["status"] = "not_in_convention"
        elif e.entitlement_type in CAPITAL_EVENTS:
            terms = reviewed.get((e.symbol, ex, e.entitlement_type))
            if terms is not None:
                _apply_reviewed(row, terms, reference_close)
        elif e.entitlement_type == "cash_dividend":
            row["status"] = "unresolved" if row["in_convention"] else "not_in_convention"
        else:
            # An unreadable share event or subject may change the price basis: never skip it.
            row["in_convention"] = e.entitlement_type in SHARE_EVENTS or e.status == "unrecognized"
            row["status"] = "unresolved" if row["in_convention"] else "not_adjusted"
        rows.append(row)
    frame = pd.DataFrame(rows, columns=FACTOR_COLUMNS)
    # Dividends on one ex-date are combined as 1 - sum(D)/P, so each one being below P is not
    # enough: the sum must be too, whatever the convention applies.
    cash = (frame["entitlement_type"] == "cash_dividend") & frame["price_factor"].notna()
    group = ["symbol", "ex_date", "isin"] if by_action else ["symbol", "ex_date"]
    totals = frame[cash].groupby(group, dropna=False)["cash_amount"].transform("sum")
    over = totals >= frame.loc[cash, "reference_close"]
    over = over[over].index
    frame.loc[over, "price_factor"] = None
    frame.loc[over, "status_reason"] = "combined_dividends_not_below_reference"
    frame.loc[over, "status"] = frame.loc[over, "in_convention"].map(
        {True: "unresolved", False: "not_in_convention"}
    )
    return frame.sort_values(["symbol", "ex_date", "entitlement_id"], ignore_index=True)


def merge_terms(
    caller: Iterable[ReviewedTerms | PriceAdjustmentTerms],
    built_in: Iterable[PriceAdjustmentTerms],
) -> list[ReviewedTerms | PriceAdjustmentTerms]:
    """Caller terms plus approved packaged terms; two different terms for one event raise."""
    merged: dict[tuple, ReviewedTerms | PriceAdjustmentTerms] = {}
    for terms in [*built_in, *caller]:
        if not isinstance(terms, ReviewedTerms | PriceAdjustmentTerms):
            raise TypeError(
                f"{type(terms).__name__} can't adjust prices; holder events go to "
                "holding_entitlements(..., terms=...)"
            )
        key = (terms.symbol, pd.Timestamp(terms.ex_date), terms.entitlement_type)
        other = merged.get(key)
        if other is None:
            merged[key] = terms
            continue
        same = (other.price_factor, other.rights_new, other.rights_held, other.issue_price) == (
            terms.price_factor,
            terms.rights_new,
            terms.rights_held,
            terms.issue_price,
        )
        if not same:
            label = getattr(other, "fact_id", None) or "another term"
            raise ValueError(
                f"Terms for {key[0]} {key[1].date()} {key[2]} conflict with {label}; reviewed "
                "evidence and caller terms must agree"
            )
    return list(merged.values())


def add_factor_context(
    factors: pd.DataFrame,
    entitlements: pd.DataFrame,
    *,
    lineage_table: Mapping[str, str],
    lineages: Iterable = (),
    reference_times: Mapping | None = None,
    moment: pd.Timestamp | None = None,
    action_commits: Mapping | None = None,
) -> pd.DataFrame:
    """Lineage, factor availability and point-in-time state for each factor row.

    `factor_available_at` is the latest availability time of the action, any reference
    bhavcopy and approved terms. Observed reference time includes ex-date identity evidence.
    Under `known_at`, a factor whose inputs weren't public yet is `not_known_at` (not applied
    and not needed), and one whose input times can't be shown is unresolved.
    """
    if factors.empty:
        return factors
    frame = factors.copy()
    reference_times = reference_times or {}
    lineages = list(lineages)
    known = {}
    action_times = {}
    observed = action_commits is not None
    if "known_at_status" in entitlements:
        known = dict(
            zip(entitlements["entitlement_id"], entitlements["known_at_status"], strict=True)
        )
    if observed:
        action_times = dict(
            zip(entitlements["entitlement_id"], entitlements["available_at"], strict=True)
        )
    for index, row in frame.iterrows():
        isin = row["isin"]
        if isinstance(isin, str):
            frame.at[index, "lineage_id"] = lineage_of(isin, lineage_table)
            ex = pd.Timestamp(row["ex_date"]).date() if pd.notna(row["ex_date"]) else None
            for link in lineages:
                if link.post_isin == isin and ex is not None and link.effective_at == ex:
                    frame.at[index, "pre_event_instrument_id"] = security_id(link.pre_isin)
                    ids = json.loads(row["fact_ids"] or "[]")
                    frame.at[index, "fact_ids"] = json.dumps(sorted({*ids, link.fact_id}))
        uses_reference = row["entitlement_type"] == "cash_dividend" or (
            row["entitlement_type"] == "rights" and row["status"] == "applied"
        )
        uses_reference |= observed and row["identity_basis"] == "nse_bhavcopy_isin_on_ex_date"
        needed = [action_times.get(row["entitlement_id"], row["action_source_available_at"])]
        action_commit = action_commits.get(row["symbol"]) if observed else None
        if observed:
            needed.append(action_commit)
        reference_time = None
        if uses_reference and row["reference_status"] == "found":
            reference_time = reference_times.get(pd.Timestamp(row["ex_date"]).date())
            frame.at[index, "reference_available_at"] = reference_time
            needed.append(reference_time)
        uses_terms = pd.notna(row["terms_method"])
        if uses_terms:
            needed.append(row["terms_available_at"])
        frame.at[index, "factor_available_at"] = latest(needed)
        if moment is None or row["status"] not in ("applied", "unresolved"):
            continue
        if uses_terms:
            terms_state = known_by(row["terms_available_at"], moment)
            if terms_state != "known":
                frame.at[index, "status"] = "unresolved"
                frame.at[index, "status_reason"] = (
                    "terms_not_yet_public"
                    if terms_state == "not_known_at"
                    else "terms_time_unknown"
                )
                frame.loc[
                    index,
                    [
                        "price_factor",
                        "volume_factor",
                        "evidence_ref",
                        "terms_method",
                        "terms_fact_id",
                        "terms_available_at",
                        "factor_available_at",
                    ],
                ] = None
                continue
        action_state = known.get(row["entitlement_id"])
        states = [
            "known" if action_state == "known" else action_state or "source_availability_unknown"
        ]
        if observed:
            states.append(known_by(action_commit, moment))
        if uses_reference and row["reference_status"] == "found":
            states.append(known_by(reference_time, moment))
        if "not_known_at" in states:
            frame.at[index, "status"] = "not_known_at"
            frame.at[index, "status_reason"] = "inputs_not_yet_public"
            frame.at[index, "price_factor"] = None
            frame.at[index, "in_convention"] = False
        elif any(s != "known" for s in states) and row["status"] == "applied":
            frame.at[index, "status"] = "unresolved"
            frame.at[index, "status_reason"] = next(s for s in states if s != "known")
            frame.at[index, "price_factor"] = None
    return frame


def _withdrawn_after_ex_date(e) -> bool:
    withdrawn = getattr(e, "withdrawn_at", None)
    if (
        e.record_status != "withdrawn"
        or pd.isna(e.ex_date)
        or withdrawn is None
        or pd.isna(withdrawn)
    ):
        return False
    return (
        pd.Timestamp(withdrawn).tz_convert(INDIA_TIMEZONE).date() >= pd.Timestamp(e.ex_date).date()
    )


def _apply_reviewed(
    row: dict, terms: ReviewedTerms | PriceAdjustmentTerms, reference_close: float | None
) -> None:
    if isinstance(terms, PriceAdjustmentTerms):
        row["evidence_ref"] = terms.describe()
        row["terms_method"] = terms.method
        row["terms_fact_id"] = terms.fact_id
        row["terms_available_at"] = terms.source_available_at
    else:
        row["evidence_ref"] = (
            f"{terms.evidence_ref} ({terms.evidence_url}, sha256 {terms.evidence_sha256})"
        )
        row["terms_method"] = "caller_reviewed"
    if terms.price_factor is not None:
        row.update(
            status="applied",
            status_reason="reviewed_terms",
            price_factor=terms.price_factor,
            volume_factor=1.0,
        )
        return
    if problem := _reference_price_problem(reference_close):
        row["status_reason"] = problem
        return
    held, new, issue = terms.rights_held, terms.rights_new, terms.issue_price
    terp = (held * reference_close + new * issue) / (held + new)
    if terp >= reference_close:
        row["status_reason"] = "rights_issue_price_not_below_reference"
        return
    # The parent share count doesn't change on the ex-date: rights shares are allotted later.
    row.update(
        status="applied",
        status_reason="reviewed_terms",
        price_factor=terp / reference_close,
        volume_factor=1.0,
    )


def _check_basis(prices: pd.DataFrame, price_basis: str) -> None:
    if prices.attrs.get("dsc_frame") == "equity_prices":
        raise IncompatibleAdjustmentError(
            "get_equity_prices frames are adjusted with its adjust= argument, not again"
        )
    if price_basis not in PRICE_BASES:
        raise IncompatibleAdjustmentError(
            f"price_basis must be one of {PRICE_BASES}; {price_basis!r} prices can't be "
            "adjusted again without double-counting"
        )
    declared = prices.attrs.get("price_basis")
    if declared is not None and declared != price_basis:
        raise IncompatibleAdjustmentError(
            f"These prices declare price_basis={declared!r}, not {price_basis!r}"
        )
    if prices.attrs.get("dsc_adjustment") or any(c.startswith("adj_") for c in prices.columns):
        raise IncompatibleAdjustmentError("These prices were already adjusted by the lake")
    if prices.attrs.get("dsc_frame") == "nse_equity_prices":
        # Its `symbol` is the ticker as published that day, not the ledger's NSE:<current>
        # symbol, so factors would silently match nothing.
        raise IncompatibleAdjustmentError(
            "Pass NSE equity bars through raw_prices_for_adjustment(bars) first"
        )
    if "symbol" in prices and any(":" not in str(s) for s in prices["symbol"].dropna().unique()):
        # Ledger factors use NSE:<symbol>; a bare bhavcopy symbol would match none of them.
        raise IncompatibleAdjustmentError(
            "prices['symbol'] must be exchange-qualified like 'NSE:RELIANCE'"
        )
    if DERIVATIVE_COLUMNS & set(prices.columns) or prices.attrs.get("dsc_frame") in FO_FRAMES:
        raise IncompatibleAdjustmentError(
            "Equity factors never apply to futures or options; contract adjustments follow "
            "NSE F&O circulars"
        )


def adjust_prices(
    prices: pd.DataFrame,
    factors: pd.DataFrame,
    *,
    price_basis: str,
    convention: str,
    anchor=None,
    on_unresolved: str = "raise",
) -> pd.DataFrame:
    """Add adjusted columns next to the untouched raw ones. See the module docstring.

    With provider_adjusted prices, share factors are already in the prices and are
    skipped (recorded, not silently reapplied); reviewed capital factors are rejected because
    the provider may already have applied its own. Unresolved events the convention needs raise
    UnresolvedAdjustmentError, or with on_unresolved="flag" set `continuity_break` on the
    first session on or after their ex-date.
    """
    if convention not in CONVENTIONS:
        raise ValueError(f"convention must be one of {CONVENTIONS}, not {convention!r}")
    if on_unresolved not in ("raise", "flag"):
        raise ValueError("on_unresolved must be 'raise' or 'flag'")
    _check_basis(prices, price_basis)
    if not factors.empty and set(factors["convention"]) != {convention}:
        raise IncompatibleAdjustmentError("Factors were computed for a different convention")
    factors = factors[factors["symbol"].isin(prices["symbol"].unique())]
    use = factors[(factors["status"] == "applied") & factors["in_convention"]]
    skipped_share = use["entitlement_type"].isin(SHARE_EVENTS)
    if price_basis == "provider_adjusted":
        if use["entitlement_type"].isin(CAPITAL_EVENTS).any():
            raise IncompatibleAdjustmentError(
                "The provider's treatment of rights/demergers is unknown; adjust raw prices instead"
            )
        use = use[~skipped_share]
    breaks = factors[(factors["status"] == "unresolved") & factors["in_convention"]]
    if not breaks.empty and on_unresolved == "raise":
        unknown = breaks[breaks["status_reason"].isin(KNOWN_AT_STATUSES[1:])]
        if not unknown.empty:
            listed = ", ".join(
                f"{r.symbol} {pd.Timestamp(r.ex_date).date()} {r.entitlement_type} "
                f"({r.status_reason})"
                for r in unknown.itertuples()
            )
            raise SourceAvailabilityUnknownError(
                f"known_at can't prove which terms were public for: {listed}. Pass "
                "on_unresolved='flag' to mark these as continuity breaks instead."
            )
        raise UnresolvedAdjustmentError(breaks)

    adjusted = []
    for symbol, rows in prices.groupby("symbol", sort=False):
        rows = rows.sort_values("date").reset_index(drop=True)
        dates = pd.to_datetime(rows["date"])
        anchor_day = pd.Timestamp(anchor) if anchor is not None else dates.max()
        events = use[use["symbol"] == symbol]
        price_day, volume_day = {}, {}
        for ex, group in events.groupby("ex_date"):
            cash = group["entitlement_type"] == "cash_dividend"
            other = math.prod(group.loc[~cash, "price_factor"])
            dividend = 1 - sum(1 - group.loc[cash, "price_factor"])
            price_day[ex] = other * dividend
            volume_day[ex] = math.prod(group["volume_factor"])
            if not (price_day[ex] > 0 and volume_day[ex] > 0):
                raise ValueError(
                    f"{symbol} {pd.Timestamp(ex).date()}: combined factors must be positive, "
                    f"got price {price_day[ex]!r} and volume {volume_day[ex]!r}"
                )

        price_factor = _relative_factors(dates, price_day, anchor_day)
        volume_factor = _relative_factors(dates, volume_day, anchor_day)
        for column in PRICE_COLUMNS:
            if column in rows:
                rows[f"adj_{column}"] = rows[column] * price_factor
        if "volume" in rows:
            rows["adj_volume"] = rows["volume"] * volume_factor
        rows["price_factor"] = price_factor
        rows["volume_factor"] = volume_factor
        rows["continuity_break"] = False
        mine = breaks.loc[breaks["symbol"] == symbol, "ex_date"]
        if mine.isna().any():
            # An unresolved event with no ex-date could put any row on the wrong basis.
            rows["continuity_break"] = True
        for ex in mine.dropna().unique():
            after = dates >= ex
            if after.any() and dates.min() < ex:
                rows.loc[after.idxmax(), "continuity_break"] = True
        rows["price_basis"] = price_basis
        rows["adjustment_convention"] = convention
        rows["anchor_date"] = anchor_day
        rows["factor_version"] = FACTOR_VERSION
        adjusted.append(rows)
    frame = (
        pd.concat(adjusted, ignore_index=True)
        if adjusted
        else prices.head(0).assign(price_factor=pd.Series(dtype=float))
    )
    frame.attrs["dsc_adjustment"] = {
        "price_basis": price_basis,
        "convention": convention,
        "factor_version": FACTOR_VERSION,
        "provider_applied_share_events": int(skipped_share.sum())
        if price_basis == "provider_adjusted"
        else 0,
    }
    return frame


def _after(day, table: dict) -> float:
    """Product of the factors of events strictly after `day`."""
    return math.prod(f for ex, f in table.items() if ex > day)


def _relative_factors(dates: pd.Series, table: dict, anchor: pd.Timestamp) -> pd.Series:
    at_anchor = _after(anchor, table)
    return dates.map(lambda day: _after(day, table) / at_anchor)


HOLDING_COLUMNS = [
    "symbol",
    "ex_date",
    "record_date",
    "action_id",
    "entitlement_id",
    "entitlement_type",
    "shares_before",
    "shares_after",
    "share_delta",
    "fractional_shares",
    "cash_amount",
    "currency",
    "payment_date",
    "status",
    "status_reason",
    "holder_event",
    "event_date",
    "instrument_isin",
    "units",
    "fact_id",
]
RIGHTS_POLICIES = ("subscribe", "lapse")


NO_SHARE_CHANGE = ("cash_dividend", "meeting", "buyback")
"""Entitlement types that never change a passive holder's share count."""


def _changes_shares_unknowably(e) -> bool:
    """True when this event may change the share count by an amount the ledger can't prove."""
    if e.entitlement_type in NO_SHARE_CHANGE:
        return False
    if e.record_status == "ambiguous" or _withdrawn_after_ex_date(e):
        return True
    return e.record_status == "active" and e.status != "supported"


def holding_entitlements(
    entitlements: pd.DataFrame,
    holdings: Mapping[str, float],
    *,
    terms: Iterable[PortfolioEntitlementTerms] = (),
    rights_policy: str | None = None,
) -> pd.DataFrame:
    """Cash and share entitlements for a holder who keeps `holdings` (shares per symbol).

    Shares are those held at the close of the last session before each ex-date, carried from
    event to event with no trades. These are quantities, not prices: value them with raw
    prices. Combining them with split-adjusted or total-return prices counts the benefit twice.
    Fractional bonus/split entitlements are reported, not credited (issuers sell fractions and
    pay cash later; that amount is unknown). Cash is due on `payment_date`, which NSE's action
    records do not give, so it stays null rather than being set to the ex-date.

    An event that may change the share count without proven terms (rights, mergers,
    demergers, capital reductions, unreadable or ambiguous share events, or a share event NSE
    withdrew after its ex-date) makes the count unknown: that row and every later row for the
    symbol are unresolved, with null shares and cash, instead of carrying the old count.
    A dividend on the same ex-date as a share event is unresolved too: its share base isn't
    stated.

    Reviewed `terms` (e.g. `equity_evidence.portfolio_terms()`) settle a demerger, and a rights
    issue once `rights_policy` says what the holder did: "subscribe" (take up every
    entitlement and pay every call) or "lapse" (let them lapse). The parent count doesn't
    change on the ex-date; each holder event follows as its own row with `holder_event`,
    `event_date`, `instrument_isin` and `units` (payments are negative `cash_amount`). A
    conversion into the parent ISIN adds to the parent count for ex-dates after its date (not
    on it: entitlements go to shares held at the previous close). From allotment until a
    conversion (for ever, if the terms give none) a parent share event makes the count
    unknown: it would also change the partly paid units. The new instruments' own actions are
    in their own ledgers. Each symbol's rows are
    in date order (`event_date`, else `ex_date`).
    """
    if rights_policy not in (None, *RIGHTS_POLICIES):
        raise ValueError(f"rights_policy must be None or one of {RIGHTS_POLICIES}")
    reviewed: dict[tuple, PortfolioEntitlementTerms] = {}
    for t in terms:
        if not isinstance(t, PortfolioEntitlementTerms):
            raise TypeError(
                f"terms takes PortfolioEntitlementTerms, not {type(t).__name__}: price terms "
                "never change holdings"
            )
        symbol = t.symbol.upper() if ":" in t.symbol else f"NSE:{t.symbol.upper()}"
        key = (symbol, pd.Timestamp(t.ex_date), t.entitlement_type)
        other = reviewed.setdefault(key, t)
        if (other.isin, other.events) != (t.isin, t.events):
            raise ValueError(
                f"Holder events for {symbol} {t.ex_date} {t.entitlement_type} conflict with "
                f"{other.fact_id or 'another term'}"
            )

    def settled(e) -> PortfolioEntitlementTerms | None:
        t = reviewed.get((e.symbol, pd.Timestamp(e.ex_date), e.entitlement_type))
        if t is None or e.record_status != "active":
            return None
        return t if t.entitlement_type == "demerger" or rights_policy else None

    rows = []
    usable = entitlements["ex_date"].notna() & (
        entitlements["record_status"].isin(["active", "ambiguous"])
        | entitlements.apply(_withdrawn_after_ex_date, axis=1).astype(bool)
        if not entitlements.empty
        else entitlements["ex_date"].notna()
    )
    events = entitlements[usable].sort_values(["symbol", "ex_date", "component"])
    for symbol, shares in holdings.items():
        mine = events[events["symbol"] == symbol]
        share_days = {
            e.ex_date
            for e in mine.itertuples()
            if e.entitlement_type not in NO_SHARE_CHANGE
            and (e.status == "supported" or _changes_shares_unknowably(e))
            and settled(e) is None
        }
        state = {"held": float(shares), "unknown_after": None, "pending": [], "partly_paid": set()}
        for e in mine.itertuples():
            _convert(rows, state, upto=pd.Timestamp(e.ex_date).date())
            if e.record_status != "active" and not _changes_shares_unknowably(e):
                continue  # e.g. an ambiguous dividend: no share effect, nothing to pay
            held = state["held"]
            row = {
                "symbol": symbol,
                "ex_date": e.ex_date,
                "record_date": e.record_date,
                "action_id": e.action_id,
                "entitlement_id": e.entitlement_id,
                "entitlement_type": e.entitlement_type,
                "shares_before": held,
                "shares_after": held,
                "share_delta": 0.0 if held is not None else None,
                "fractional_shares": 0.0 if held is not None else None,
                "cash_amount": None,
                "currency": None,
                "payment_date": e.payment_date,
                "status": e.status,
                "status_reason": e.status_reason,
            }
            t = settled(e)
            if held is None:
                row.update(
                    status="unresolved",
                    status_reason=f"share_count_unknown_after_{state['unknown_after']}",
                )
            elif t is not None:
                rows.append(row)
                _holder_events(rows, row, state, t, rights_policy)
                continue
            elif _changes_shares_unknowably(e) or (
                state["partly_paid"]
                and e.status == "supported"
                and e.entitlement_type in SHARE_EVENTS
            ):
                reason = e.status_reason
                if e.record_status == "ambiguous":
                    reason = "same_key_assertions"
                elif e.record_status == "withdrawn":
                    reason = "withdrawn_after_ex_date"
                elif not _changes_shares_unknowably(e):
                    reason = "share_event_while_partly_paid_outstanding"
                row.update(
                    status="unresolved" if e.status != "unrecognized" else "unrecognized",
                    status_reason=reason,
                    shares_after=None,
                    share_delta=None,
                    fractional_shares=None,
                )
                state["held"] = None
                state["unknown_after"] = pd.Timestamp(e.ex_date).date().isoformat()
            elif e.status == "supported" and e.entitlement_type in SHARE_EVENTS:
                exact = held * e.new_shares / e.old_shares
                whole = math.floor(exact + 1e-9)
                row.update(shares_after=float(whole), share_delta=whole - held)
                row["fractional_shares"] = round(exact - whole, 9)
                if row["fractional_shares"] > 0:
                    row["status_reason"] = "fractional_entitlement_cash_unknown"
                state["held"] = float(whole)
            elif e.status == "supported" and e.entitlement_type == "cash_dividend":
                if e.ex_date in share_days:
                    row.update(status="unresolved", status_reason="same_day_cash_and_share_event")
                else:
                    row.update(cash_amount=held * e.cash_amount, currency=e.currency)
                    if pd.isna(e.payment_date):
                        row["status_reason"] = "payment_date_unknown"
            rows.append(row)
        _convert(rows, state, upto=None)
    frame = pd.DataFrame(rows, columns=HOLDING_COLUMNS)
    if frame.empty:
        return frame
    rank = frame["symbol"].map({symbol: i for i, symbol in enumerate(holdings)})
    when = pd.to_datetime(frame["event_date"]).fillna(pd.to_datetime(frame["ex_date"]))
    order = pd.DataFrame({"rank": rank, "when": when}).sort_values(["rank", "when"], kind="stable")
    return frame.loc[order.index].reset_index(drop=True)


def _holder_events(
    rows: list, parent: dict, state: dict, t: PortfolioEntitlementTerms, policy: str | None
) -> None:
    """Rows for the reviewed holder events of one rights issue or demerger."""
    held = state["held"]
    parent.update(status="supported", status_reason="portfolio_terms", instrument_isin=t.isin)
    parent["fact_id"] = t.fact_id

    def event_row(event: HolderEvent, units: float, cash: float | None = None, **extra) -> dict:
        row = parent | {
            "holder_event": event.kind,
            "event_date": pd.Timestamp(event.on),
            "instrument_isin": event.instrument_isin,
            "units": float(units),
            "status_reason": None,
        }
        if cash is not None:
            row.update(cash_amount=cash, currency="INR")
        return row | extra

    def ratio_units(event: HolderEvent) -> tuple[int, float]:
        exact = held * event.new / event.held
        whole = math.floor(exact + 1e-9)
        return whole, round(exact - whole, 9)

    if t.entitlement_type == "demerger":
        for event in t.events:
            units, fraction = ratio_units(event)
            rows.append(event_row(event, units, fractional_shares=fraction))
        return
    receipt = t.first("rights_entitlement_receipt")
    units, fraction = ratio_units(receipt)
    rows.append(event_row(receipt, units, fractional_shares=fraction))
    if policy == "lapse":
        lapse = t.first("lapse")
        if lapse is None:
            parent.update(status="unresolved", status_reason="lapse_date_unknown")
        else:
            rows.append(event_row(lapse, -units))
        return
    subscription, allotment = t.first("subscription"), t.first("allotment")
    if subscription is None or allotment is None:
        parent.update(status="unresolved", status_reason="subscription_terms_missing")
        state["held"] = None
        state["unknown_after"] = pd.Timestamp(t.ex_date).date().isoformat()
        return
    rows.append(event_row(subscription, units, cash=-units * subscription.amount))
    for event in t.events:
        if event.kind == "allotment":
            rows.append(event_row(event, units))
            state["partly_paid"].add(event.instrument_isin)
        elif event.kind == "call":
            rows.append(event_row(event, units, cash=-units * event.amount))
        elif event.kind == "conversion":
            row = event_row(event, units, status_reason=f"converts_to_{event.converts_to}")
            into_parent = units if event.converts_to == t.isin else 0.0
            state["pending"].append((event.on, into_parent, row, event.instrument_isin))


def _convert(rows: list, state: dict, *, upto) -> None:
    """Emit conversions dated before `upto` (all when None), adding to the count.

    Strictly before: an entitlement goes to shares held at the close before its ex-date, so
    units converted on the ex-date itself don't receive it.
    """
    due = [p for p in state["pending"] if upto is None or p[0] < upto]
    state["pending"] = [p for p in state["pending"] if p not in due]
    for _, into_parent, row, partly_paid in due:
        state["partly_paid"].discard(partly_paid)
        held = state["held"]
        if held is None:
            row.update(
                status="unresolved",
                status_reason=f"share_count_unknown_after_{state['unknown_after']}",
                shares_before=None,
                shares_after=None,
                share_delta=None,
            )
        else:
            row.update(shares_before=held, shares_after=held + into_parent, share_delta=into_parent)
            state["held"] = held + into_parent
        rows.append(row)


COMPARISON_COLUMNS = [
    "symbol",
    "date",
    "kind",
    "ledger_value",
    "provider_value",
    "provider_value_raw_basis",
    "relative_difference",
    "status",
]


def compare_provider_actions(
    entitlements: pd.DataFrame, provider_actions: pd.DataFrame, *, tolerance: float = 0.005
) -> pd.DataFrame:
    """Compare ledger dividends and share ratios with a provider's (e.g. Yahoo) actions.

    Yahoo restates past dividends for later splits/bonuses, so its amounts are converted back
    with the ledger's later share ratios before comparing. This is secondary evidence only;
    a mismatch means someone must look, not that either side is right.
    """
    active = entitlements[
        (entitlements["record_status"] == "active")
        & (entitlements["status"] == "supported")
        & entitlements["ex_date"].notna()
    ]
    rows = []
    for symbol in sorted(set(active["symbol"]) | set(provider_actions["symbol"])):
        ledger = active[active["symbol"] == symbol]
        provider = provider_actions[provider_actions["symbol"] == symbol]
        shares = ledger[ledger["entitlement_type"].isin(SHARE_EVENTS)]
        share_by_day = shares.groupby("ex_date")["share_ratio"].prod().to_dict()
        cash_by_day = (
            ledger[ledger["entitlement_type"] == "cash_dividend"]
            .groupby("ex_date")["cash_amount"]
            .sum()
            .to_dict()
        )
        provider_cash = provider[provider["dividend"] > 0].set_index("date")["dividend"].to_dict()
        provider_split = (
            provider[provider["split_ratio"] != 1.0].set_index("date")["split_ratio"].to_dict()
        )

        for kind, mine, theirs, convert in (
            ("dividend", cash_by_day, provider_cash, True),
            ("share_ratio", share_by_day, provider_split, False),
        ):
            for day in sorted(set(mine) | set(theirs)):
                value, other = mine.get(day), theirs.get(day)
                raw = (
                    None if other is None else other * (_after(day, share_by_day) if convert else 1)
                )
                if value is None:
                    status, diff = "missing_in_ledger", None
                elif other is None:
                    status, diff = "missing_in_provider", None
                else:
                    diff = abs(raw - value) / value
                    status = "match" if diff <= tolerance else "mismatch"
                rows.append(
                    {
                        "symbol": symbol,
                        "date": pd.Timestamp(day),
                        "kind": kind,
                        "ledger_value": value,
                        "provider_value": other,
                        "provider_value_raw_basis": raw,
                        "relative_difference": diff,
                        "status": status,
                    }
                )
    return pd.DataFrame(rows, columns=COMPARISON_COLUMNS)
