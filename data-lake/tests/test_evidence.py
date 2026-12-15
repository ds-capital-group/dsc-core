"""Evidence manifests: validation, approval states, times, append-only archive and packaging."""

import json
from datetime import date

import pandas as pd
import pytest
from evidence_fixtures import (
    alias,
    approval,
    citation,
    document,
    evidence,
    fact,
    manifest,
    publication_rule,
)
from nse_equity_fixtures import ACME, BETA

from dsc_datalake.evidence.manifest import (
    EvidenceError,
    digest_of,
    load_equity_evidence,
    packaged_digests,
    parse_manifest,
)
from dsc_datalake.evidence.repo import (
    check_append_only,
    clean_url,
    ingest_document,
    package,
    read_manifest,
    redact,
    verify_archive,
    write_manifest,
)
from dsc_datalake.temporal import next_india_day

ACTION = {
    "provider": "issuer",
    "symbol": "ACME",
    "series": "EQ",
    "family": "cash_dividend",
    "ex_date": "1996-05-24",
    "cash_amount": 6.0,
}


def test_canonical_digest_ignores_formatting_and_key_order():
    data = manifest(fact("f1", "action", ACTION))
    shuffled = json.loads(json.dumps(data, indent=4, sort_keys=False))
    assert digest_of(shuffled) == digest_of(data)
    assert parse_manifest(data, digest=digest_of(data)).digest == digest_of(data)
    with pytest.raises(EvidenceError, match="does not match"):
        parse_manifest(data, digest="0" * 64)


def test_approval_states_are_distinct():
    lead = fact("lead", "action", ACTION, state="lead")
    unapproved = fact("pending", "action", ACTION)
    gap = fact(
        "gap",
        "action",
        {**ACTION, "family": "bonus", "window_from": "1997-10-27", "window_to": "1997-11-05"},
        state="known_gap",
    )
    approved = fact("ok", "action", ACTION)
    found = evidence(
        lead,
        unapproved,
        gap,
        approved,
        approvals=[approval(lead), approval(gap), approval(approved)],
    )
    assert [f.fact_id for f in found.facts("action")] == ["ok"]
    assert [f.fact_id for f in found.gaps()] == ["gap"]
    reasons = {f.fact_id: f.inert_reason for f in found.inert()}
    assert reasons == {"lead": "lead", "pending": "pending_approval"}


def test_an_approval_is_bound_to_the_exact_fact_content():
    original = fact("f1", "action", ACTION)
    stale = approval(original)
    edited = fact("f1", "action", {**ACTION, "cash_amount": 7.0})
    with pytest.raises(EvidenceError, match="fact_digest does not match"):
        parse_manifest(manifest(edited, approvals=[stale]))
    with pytest.raises(EvidenceError, match="approved before it was reviewed"):
        parse_manifest(
            manifest(original, approvals=[approval(original, approved_at="2026-10-25T00:00Z")])
        )


def test_a_revoked_fact_is_inert():
    target = fact("f1", "action", ACTION)
    revocation = {
        "revocation_id": "rev1",
        "revokes": "f1",
        "reason": "wrong ex-date",
        "approved_by": "evidence-approver",
        "approved_at": "2026-10-27T00:00:00+00:00",
    }
    found = evidence(target, revocations=[revocation])
    assert found.facts("action") == ()
    assert found.inert()[0].inert_reason == "revoked_by:rev1"


def test_public_availability_follows_publication_not_review():
    old = fact("f1", "action", ACTION, documents=("circular_1996",))
    found = evidence(old, documents=[document("circular_1996", published_on="1996-05-10")])
    item = found.facts("action")[0]
    # Reviewed and approved in 2026, but public since the day after the 1996 circular.
    assert item.source_available_at == next_india_day(date(1996, 5, 10))
    assert item.source_availability_basis == "document_date_next_india_day"
    exact = evidence(
        fact("f2", "action", ACTION, documents=("notice",)),
        documents=[document("notice", published_at="1996-05-10T09:30:00+05:30")],
    )
    assert exact.facts("action")[0].source_available_at == pd.Timestamp("1996-05-10T04:00Z")
    unknown = evidence(
        fact("f3", "action", ACTION, documents=("undated",)),
        documents=[document("undated", published_on=None)],
    )
    assert unknown.facts("action")[0].source_available_at is None
    assert unknown.facts("action")[0].source_availability_basis == "unknown"


def test_the_bhavcopy_publication_rule_applies_only_inside_its_window():
    found = evidence(publication_rule("2011-01-01", "2026-10-19"))
    inside, basis, fact_id = found.publication_time("nse_cm_bhavcopy", date(2024, 7, 3))
    assert inside == next_india_day(date(2024, 7, 3)) and fact_id == "pub_rule"
    assert basis == "publication_rule:pub_rule"
    outside = found.publication_time("nse_cm_bhavcopy", date(1997, 10, 27))
    assert outside == (None, "unknown", None)
    pending = evidence(publication_rule(), approve=False)
    assert pending.publication_time("nse_cm_bhavcopy", date(2024, 7, 3))[0] is None


@pytest.mark.parametrize(
    "payload, message",
    [
        ({"method": "issuer_cost_apportionment", "price_factor": 0.75}, "tax allocation"),
        (
            {"method": "terp", "rights_new": 1, "rights_held": 15, "issue_price": 1257},
            "methodology",
        ),
        ({"method": "guess", "price_factor": 0.75}, "method must be one of"),
    ],
)
def test_price_terms_need_a_market_method_and_methodology_evidence(payload, message):
    base = {"symbol": "ACME", "ex_date": "2006-01-18", "entitlement_type": "demerger"}
    with pytest.raises(EvidenceError, match=message):
        parse_manifest(manifest(fact("t", "price_adjustment_terms", {**base, **payload})))
    good = {
        **base,
        "method": "exchange_published_adjustment",
        "price_factor": 0.75,
        "methodology_citations": [citation("fo_circular")],
    }
    assert evidence(fact("t", "price_adjustment_terms", good)).facts("price_adjustment_terms")


def test_structural_validation_catches_bad_records():
    with pytest.raises(EvidenceError, match="excerpt_sha256 does not match"):
        bad = fact("f1", "action", ACTION)
        bad["citations"][0]["excerpt"] = "different"
        parse_manifest(manifest(bad))
    with pytest.raises(EvidenceError, match="unknown document"):
        parse_manifest(manifest(fact("f1", "action", ACTION), documents=[]))
    with pytest.raises(EvidenceError, match="check digit|ISIN"):
        parse_manifest(manifest(alias("a", "INE002A01019", "ACME", "EQ", "1996-01-01", "2000")))
    with pytest.raises(EvidenceError, match="two ISINs"):
        parse_manifest(
            manifest(
                alias("a1", ACME, "ACME", "EQ", "1996-01-01", "2000-12-31"),
                alias("a2", BETA, "ACME", "EQ", "2000-06-01", "2005-12-31"),
            )
        )
    with pytest.raises(EvidenceError, match="query or fragment"):
        parse_manifest(manifest(documents=[document("d", url="https://x.com/a?token=1")]))


def test_append_only_rejects_edits_and_removals_but_allows_appends():
    first = manifest(fact("f1", "action", ACTION), approve=False)
    appended = manifest(fact("f1", "action", ACTION), fact("f2", "action", ACTION))
    assert check_append_only(first, appended) == []
    edited = manifest(fact("f1", "action", {**ACTION, "cash_amount": 9.0}), approve=False)
    removed = manifest(approve=False)
    assert any("was edited" in p for p in check_append_only(first, edited))
    assert any("was removed" in p for p in check_append_only(first, removed))


def test_archive_ingest_verify_and_package(tmp_path):
    archive = tmp_path / "dsc-evidences"
    record = ingest_document(
        archive,
        b"%PDF-1.4 circular",
        document_id="circular",
        url="https://user:pw@nsearchives.nseindia.com/c.pdf?x=1#frag",
        title="Circular",
        publisher="NSE",
        content_type="application/pdf",
        published_on="2006-01-17",
        redistribution="internal_only",
    )
    assert record["url"] == "https://nsearchives.nseindia.com/c.pdf"
    secret = fact("f1", "action", ACTION, documents=("circular",), redistribution="internal_only")
    data = manifest(secret, documents=[record])
    write_manifest(archive, data)
    assert verify_archive(archive) == []
    with pytest.raises(EvidenceError, match="was edited"):
        changed = read_manifest(archive)
        changed["facts"][0]["payload"]["cash_amount"] = 1.0
        changed["approvals"] = []
        write_manifest(archive, changed)

    shipped = redact(data)
    assert shipped["facts"][0]["citations"][0]["excerpt"] is None
    assert shipped["source_manifest_digest"] == digest_of(data)
    assert parse_manifest(shipped).facts("action")  # approval follows the redacted digest
    out = tmp_path / "equity"
    first = package(archive, out)
    assert json.loads((out / "index.json").read_text())["current"] == first

    (archive / record["archive_path"]).write_bytes(b"tampered")
    assert "don't match" in verify_archive(archive)[0]


def test_a_missing_document_fails_verify_once_an_effective_fact_cites_it(tmp_path):
    archive = tmp_path / "archive"
    record = ingest_document(
        archive,
        b"%PDF-1.4 notice",
        document_id="notice",
        url="https://nsearchives.nseindia.com/n.pdf",
        title="Notice",
        publisher="NSE",
        content_type="application/pdf",
        published_on="2006-01-17",
        redistribution="public",
    )
    (archive / record["archive_path"]).unlink()
    lead = fact("f1", "action", ACTION, documents=("notice",), state="lead")
    write_manifest(archive, manifest(lead, documents=[record]))
    pending = []
    assert verify_archive(archive, pending) == []
    assert "notice" in pending[0] and "archive before approval" in pending[0]
    approved = tmp_path / "approved"
    write_manifest(
        approved, manifest(fact("f1", "action", ACTION, documents=("notice",)), documents=[record])
    )
    assert "is missing" in verify_archive(approved)[0]


def test_the_packaged_manifest_loads_and_matches_the_archive():
    found = load_equity_evidence()
    assert found.digest in packaged_digests()
    for digest in packaged_digests():
        assert load_equity_evidence(digest).digest == digest
    with pytest.raises(EvidenceError, match="No packaged"):
        load_equity_evidence("f" * 64)


def test_packaged_reliance_records_stay_inert_until_approved():
    import json
    from pathlib import Path

    archive = Path(__file__).parents[2] / "dsc-evidences" / "manifests" / "equity.json"
    found = load_equity_evidence()
    assert found.source_manifest_digest == digest_of(json.loads(archive.read_text()))
    assert {f.fact_id for f in found.inert()} >= {"ril_bonus_1997", "nse_cm_closed_2005_07_28"}
    assert not any(found.facts(kind) for kind in ("action", "session", "identity_alias"))
    assert [g.fact_id for g in found.gaps()] == ["nse_fo_bhavcopy_missing_2021_03_30"]


def test_the_packaged_bhavcopy_publication_rule_is_an_auto_signoff():
    found = load_equity_evidence()
    (rule,) = found.facts("publication_rule")
    assert rule.approval.approved_by == "auto_signoff"
    assert rule.approval.owner == "Devesh Shah"
    when, basis, _ = found.publication_time("nse_cm_bhavcopy", date(2024, 7, 3))
    assert when == pd.Timestamp("2024-07-04", tz="Asia/Kolkata")
    assert basis == f"publication_rule:{rule.fact_id}"


def test_clean_url_keeps_ports_and_drops_secrets():
    assert clean_url("https://a:b@host:8443/p?q=1") == "https://host:8443/p"


def test_the_2021_03_30_gap_is_approved_by_claude_and_its_excerpts_stay_redacted():
    evidence = load_equity_evidence()
    fact_id = "nse_fo_bhavcopy_missing_2021_03_30"
    candidate = evidence.all_facts[fact_id]
    assert candidate.effect == "known_gap"
    assert candidate.approval.approved_by.startswith("Claude")
    assert candidate.approval.owner == "Devesh Shah"
    assert candidate.citations
    assert all(c.excerpt is None and c.excerpt_sha256 for c in candidate.citations)
    assert "2021-03-30" in evidence.source_file_gaps("nse_fo_session_contracts")


def test_a_backtest_sees_only_facts_public_by_its_moment():
    from evidence_fixtures import alias, document, manifest
    from nse_equity_fixtures import make_isin

    record = alias("late_alias", make_isin("INE001A0101"), "ACME", "EQ", "2010-01-01", "2030-12-31")
    found = parse_manifest(manifest(record, documents=[document(published_on="2024-06-01")]))
    assert [f.fact_id for f in found.facts("identity_alias")] == ["late_alias"]
    # Public from 00:00 India time the day after the document's date.
    assert found.known_by(pd.Timestamp("2024-06-01T23:00+05:30")).facts("identity_alias") == ()
    later = found.known_by(pd.Timestamp("2024-06-02T00:00+05:30"))
    assert [f.fact_id for f in later.facts("identity_alias")] == ["late_alias"]


def test_isin_changes_at_nse_splits_are_linked_and_known_only_after_the_switch():
    evidence = load_equity_evidence()
    links = {f.payload["symbol"]: f for f in evidence.facts("security_lineage")}
    hdfc = evidence.all_facts["isin_change_hdfcbank_2019_09_20"]
    assert hdfc.payload["pre_isin"] == "INE040A01026"
    assert hdfc.payload["post_isin"] == "INE040A01034"
    assert hdfc.payload["relationship"] == "face_value_split"
    assert hdfc.approval.approved_by.startswith("Claude")
    assert evidence.all_facts["isin_change_yesbank_2020_03_16"].payload["relationship"] == (
        "isin_change"
    )
    assert len(evidence.facts("security_lineage")) >= 50 and "CCAVENUE" not in links
    assert "isin_change_hdfcbank_2019_09_20" not in {
        f.fact_id
        for f in evidence.known_by(pd.Timestamp("2019-09-20 15:30", tz="Asia/Kolkata")).facts(
            "security_lineage"
        )
    }
    assert "isin_change_hdfcbank_2019_09_20" in {
        f.fact_id
        for f in evidence.known_by(pd.Timestamp("2019-09-21", tz="Asia/Kolkata")).facts(
            "security_lineage"
        )
    }


def test_a_private_document_stays_out_of_the_archive_and_is_checked_in_the_store(
    tmp_path, monkeypatch
):
    archive, store = tmp_path / "dsc-evidences", tmp_path / "private"
    record = ingest_document(
        archive,
        b"%PDF-1.4 letter of offer",
        document_id="lof",
        url="https://issuer.example/lof.pdf",
        title="Letter of offer",
        publisher="ACME Ltd",
        content_type="application/pdf",
        published_on="2020-05-15",
        redistribution="internal_only",
        private=store,
    )
    assert record["storage"] == "private"
    assert not (archive / record["archive_path"]).exists()
    assert (store / record["archive_path"]).exists()
    note = ingest_document(
        archive,
        b"# review note",
        document_id="note",
        url="https://example.org/note",
        title="Review note",
        publisher="DS Capital Group",
        content_type="text/markdown",
        published_on="2026-12-15",
        redistribution="public",
    )
    cited = fact("f1", "action", ACTION, documents=("lof", "note"), redistribution="internal_only")
    write_manifest(archive, manifest(cited, documents=[record, note]))

    pending = []
    monkeypatch.delenv("DSC_EVIDENCE_PRIVATE", raising=False)
    assert verify_archive(archive, pending) == []  # public CI: not checked, not a problem
    assert pending == ["lof: private, not checked here"]
    assert verify_archive(archive, private=store) == []
    (store / record["archive_path"]).write_bytes(b"tampered")
    assert "don't match" in verify_archive(archive, private=store)[0]
    (store / record["archive_path"]).unlink()
    assert "is missing" in verify_archive(archive, private=store)[0]

    public = dict(record, redistribution="public", document_id="lof2")
    with pytest.raises(EvidenceError, match="can't be public"):
        parse_manifest(manifest(documents=[public]))


def test_reviewed_rights_terms_are_packaged_with_private_documents_redacted():
    evidence = load_equity_evidence()
    terms = {(t.symbol, str(t.ex_date)): t for t in evidence.price_terms()}
    ril = terms[("NSE:RELIANCE", "2020-05-13")]
    assert (ril.method, ril.rights_new, ril.rights_held, ril.issue_price) == ("terp", 1, 15, 1257)
    assert len(terms) >= 17
    fact = evidence.all_facts["rights_terms_reliance_2020_05_13"]
    assert fact.approval.approved_by.startswith("Claude")
    letter = evidence.documents[fact.citations[0].document_id]
    assert letter.storage == "private" and letter.redistribution == "internal_only"
    assert all(c.excerpt is None for c in fact.citations)  # internal excerpts never ship
    # Known only once the letter of offer (dated 2020-05-15) was public.
    assert fact.source_available_at == pd.Timestamp("2020-05-16", tz="Asia/Kolkata")


def test_an_effective_fact_must_cite_a_repo_document_and_public_facts_only_public_ones(tmp_path):
    archive, store = tmp_path / "dsc-evidences", tmp_path / "private"
    kwargs = dict(
        url="https://issuer.example/l.pdf",
        title="Letter",
        publisher="ACME Ltd",
        content_type="application/pdf",
        published_on="2020-05-15",
        redistribution="internal_only",
    )
    private = ingest_document(archive, b"%PDF private", document_id="p", private=store, **kwargs)
    only_private = fact("f1", "action", ACTION, documents=("p",), redistribution="internal_only")
    write_manifest(archive, manifest(only_private, documents=[private]))
    assert (
        "cites no document stored in this repository" in verify_archive(archive, private=store)[0]
    )

    leaky = fact("f2", "action", ACTION, documents=("p",), redistribution="public")
    with pytest.raises(EvidenceError, match="public fact cites non-public documents"):
        parse_manifest(manifest(leaky, documents=[private]))

    note = dict(private, document_id="n", redistribution="public", storage="repo")
    via_method = fact("f3", "action", ACTION, documents=("n",), redistribution="public")
    via_method["payload"]["methodology_citations"] = [
        dict(via_method["citations"][0], document_id="p")
    ]
    with pytest.raises(EvidenceError, match=r"non-public documents \['p'\]"):
        parse_manifest(manifest(via_method, documents=[private, note]))
    via_method["payload"]["methodology_citations"] = [
        dict(via_method["citations"][0], document_id="nowhere")
    ]
    with pytest.raises(EvidenceError):
        parse_manifest(manifest(via_method, documents=[private, note]))
