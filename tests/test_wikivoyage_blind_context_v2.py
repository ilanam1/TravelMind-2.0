import json
from types import SimpleNamespace

import pytest

from evaluation.chunking_readiness.embedding_r3 import blind_context_v2 as successor
from evaluation.chunking_readiness.embedding_r3 import blind_geography as geo
from _wikivoyage_ledger_lifecycle import accepted_ledger

base = successor.base


def geography(scope="settlement", country="AA", direct=None, conflict=False, parents=()):
    return dict(scope=scope, country_context_code=country, country_conflict=conflict,
                country_context_disposition="corroborated_claim" if country else "point_only",
                direct_geonameid=direct, direct_disposition="accepted" if direct else "unresolved",
                district_parent_settlement=None, parent_page_relationships=[
                    {"disposition": status, "page_id": page} for status, page in parents])


def chunk(cid, page, g):
    return {"chunk_id": cid, "article": {"page_id": page}, "geography": g}


def record(scope, identifier, kind, source=None, status="accepted", uncertainty=""):
    return dict(scope=scope, identifier=identifier, resolution_status=status, uncertainty=uncertainty,
                provenance={"kind": kind, "source_page_id": source})


@pytest.fixture
def sample():
    pages = {
        "1": geography(direct="101"),
        "2": geography("region"),
        "3": geography("country"),
        "4": geography(country=None, parents=[("resolved", "2")]),
        "5": geography(country="BB", direct="201"),
        "6": geography(conflict=True, parents=[("resolved", "2")]),
        "7": geography(country=None, parents=[("resolved", "8")]),
        "8": geography(country=None, parents=[("resolved", "7"), ("ambiguous", "2")]),
    }
    contexts = {
        "i1": record("settlement", "101", "frozen_settlement"),
        "i2": record("region", "2", "resolved_tourism_parent", "4"),
        "i3": record("country", "AA", "inventory_country", "3"),
        "i4": record("unresolved", None, "oracle_abstention", "6", "conflicting", "Conflicting source claims."),
    }
    return {"schema": geo.SCHEMA, "contexts": contexts}, [chunk(i, i, g) for i, g in pages.items()], pages


def test_typed_admission_and_tourism_scope(sample):
    data, chunks, pages = sample
    for kind in ("inventory_area", "resolved_tourism_parent"):
        page = "2" if kind == "inventory_area" else "4"
        data["contexts"]["i2"] = record("region", "2", kind, page)
        contexts = geo.admit(data, chunks, pages.get, set(data["contexts"]))
        assert contexts["i1"]["target"] == pages["1"]
        assert contexts["i2"]["target"] == pages["2"]
        assert contexts["i3"]["target"] == pages["3"]
        assert contexts["i4"]["target"] is None
        tags = {c["chunk_id"]: geo.broad_signal(contexts["i2"], c, pages.get) for c in chunks}
        assert tags["4"] == tags["2"] == "tourism_area"
        assert tags["5"] == "different_country"
        assert tags["6"] == "conflict"
        assert tags["7"] == tags["8"] == "unknown"
        assert geo.broad_signal(contexts["i3"], chunks[3], pages.get) == "unknown"
        assert geo.broad_signal(contexts["i4"], chunks[0], pages.get) == "unresolved_context"


@pytest.mark.parametrize(("intent", "new_record"), [
    ("i1", record("settlement", "999", "frozen_settlement")),
    ("i2", record("region", "2", "resolved_tourism_parent", "6")),
    ("i2", record("region", "3", "inventory_area", "3")),
    ("i2", record("region", "2", "resolved_tourism_parent", "8")),
    ("i3", record("country", "BB", "inventory_country", "3")),
    ("i4", record("unresolved", "2", "oracle_abstention", status="unresolved", uncertainty="Missing")),
])
def test_unaccepted_claims_and_fabricated_ids(sample, intent, new_record):
    data, chunks, pages = sample
    data["contexts"][intent] = new_record
    with pytest.raises(base.Blocked):
        geo.admit(data, chunks, pages.get, set(data["contexts"]))


def test_conflicting_settlement_and_missing_membership(sample):
    data, chunks, pages = sample
    with pytest.raises(base.Blocked, match="conflicting"):
        geo.admit(data, chunks + [chunk("9", "9", geography(country="BB", direct="101"))],
                  pages.get, set(data["contexts"]))
    with pytest.raises(base.Blocked, match="Every blind intent"):
        geo.admit(data, chunks, pages.get, set(data["contexts"]) | {"missing"})


def test_no_incompatible_padding_and_registry_isolation(sample, monkeypatch):
    data, chunks, pages = sample
    contexts = geo.admit(data, chunks, pages.get, set(data["contexts"]))
    monkeypatch.setattr(base, "registered_pool", lambda *a: pytest.fail("Registry consumed during ranking"))
    rank = lambda scope: [(cid, 1) for cid in sorted(scope)]
    lex = SimpleNamespace(rank=lambda query, scope, depth: rank(scope))
    monkeypatch.setattr(base.ranking, "exact", lambda docs, vector, locs, scope, depth: rank(scope))
    for intent in ("i2", "i3"):
        hits, tags = geo.rank_one("fixture", None, contexts[intent], chunks, None, None, lex, pages.get)
        assert "5" not in hits and len(hits) == 7 and tags["5"] == "different_country"
        if intent == "i2":
            assert hits[:2] == ["2", "4"]
    hits, tags = geo.rank_one("fixture", None, contexts["i4"], chunks, None, None, lex, pages.get)
    assert len(hits) == 8 and set(tags.values()) == {"unresolved_context"}


def test_all_36_cached_development_settlement_rankings_exact():
    receipt = base.review.read(base.RESULTS / f"{base.fix.PROFILE}-vectors.json")
    chunks, docs, locations = base.vector_inputs(receipt)
    queries = base.development()
    vectors = dict(base.fix.query_vector(docs, row, queries) for row in receipt["development_queries"])
    contexts = base.fix.oracle_context(chunks, queries)
    expected = {(r["intent"], r["language"]): r["hits"]
                for r in base.review.read(base.fix.OUT / "rankings.json") if r["policy"] == "scope_original"}
    lexical = base.ranking.BM25(chunks)
    assert len(expected) == len(queries) == 36
    for pair, query in queries.items():
        target = contexts[pair[0]][1]
        hits, tags = geo.rank_one(query, vectors[pair], {"scope": "settlement", "target": target},
                                  chunks, docs, locations, lexical, None)
        assert [(cid, tags[cid]) for cid in hits] == [(r["chunk"], r["geographic_signal"]) for r in expected[pair]]


def test_successor_bindings_preservation_and_gate(monkeypatch, tmp_path):
    prior = successor.preservation()
    stage = accepted_ledger(base.LEDGER, prior["ledger_sha256"])
    template = base.review.read(successor.APPROVAL_TEMPLATE)
    assert template == successor.approval_bindings() | {"owner_approved": False}
    assert (successor.STATE / "rankings.json").exists() == (stage == "sealed")
    assert not (base.OUT / "run").exists()
    monkeypatch.setattr(successor, "STATE", tmp_path / "never-dispatched")
    assert not successor.STATE.exists()
    monkeypatch.setattr(base, "sealed_queries", lambda: pytest.fail("Blind queries loaded"))
    monkeypatch.setattr(base, "HostedAdapter", lambda key: pytest.fail("Provider initialized"))
    for approval in (None, successor.APPROVAL_TEMPLATE):
        with pytest.raises(base.Blocked, match="owner approval"):
            successor.execute(SimpleNamespace(approval=approval))
    path = tmp_path / "approval.json"
    path.write_text(json.dumps(template | {"owner_approved": True, "context_sha256": "invalid"}))
    with pytest.raises(base.Blocked, match="pins"):
        successor.approved(path)
    path.write_text(json.dumps(base.review.read(successor.OUT / "owner_approval_template.json") |
                               {"owner_approved": True}))
    with pytest.raises(base.Blocked, match="pins"):
        successor.approved(path)


def test_lifecycle_rejects_ledger_with_modified_bytes(tmp_path):
    prior = successor.preservation()
    file = tmp_path / "corrupt.sqlite"
    file.write_bytes(base.LEDGER.read_bytes() + b"changed")
    with pytest.raises(AssertionError):
        accepted_ledger(file, prior["ledger_sha256"])


def test_dispatch_lock_preserves_full_fingerprint_set(tmp_path):
    path = tmp_path / "execution-lock.sqlite"
    path.touch()

    def fingerprint_set():
        return {file.name: base.digest(file) for file in tmp_path.iterdir()}

    accepted = fingerprint_set()
    with successor.dispatch_lock(path):
        assert fingerprint_set() == accepted
        with pytest.raises(base.Blocked, match="execution lock"):
            with base.execution_lock(path):
                pytest.fail("A cooperating runner acquired the same execution lock")
        assert fingerprint_set() == accepted
    assert fingerprint_set() == accepted


def test_review_requires_sealed_rankings(tmp_path, monkeypatch):
    monkeypatch.setattr(successor, "approved", lambda path: None)
    monkeypatch.setattr(successor, "STATE", tmp_path)
    with pytest.raises(base.Blocked, match="completed execution with sealed rankings"):
        successor.reviewer_packet(None)


def test_stratified_scoring_retains_empty_and_unknown():
    empty = dict(policy="scope_original_v2", language="he", intent="synthetic-1", cutoff=10,
                 expected="local", search_ms=1, returned=0, judged=0, geography_applicable=0,
                 geography_incompatible=0, unknown_geography=0, empty_result=True, geography_counts={},
                 recall=None, precision=None, rr=None, ndcg=None, complete_evidence_support=None,
                 context_type="region", previous_context="blocked")
    other = empty | dict(intent="synthetic-2", context_type="country", returned=2, judged=2,
                         geography_applicable=1, unknown_geography=1, empty_result=False,
                         geography_counts={"unknown": 1, "compatible": 1}, recall=1.0)
    groups = successor.grouped_scores([empty, other])
    metric = groups["overall"]["scope_original_v2/he/10"]
    assert metric["lists"] == 2 and metric["empty_rate"] == .5
    assert metric["geography_counts"] == {"unknown": 1, "compatible": 1}
    assert not metric["gates_at_10"]["recall"] and not metric["gates_at_10"]["geographic_mismatch"]
    assert groups["context_type/region"]["scope_original_v2/he/10"]["returned"] == 0
