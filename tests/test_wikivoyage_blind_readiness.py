import json
from types import SimpleNamespace

import pytest

from evaluation.chunking_readiness.embedding_r3 import blind_evaluation as blind, review
from evaluation.chunking_readiness.embedding_r3.adapters import Blocked
from evaluation.chunking_readiness.embedding_r3.runner import input_key
from evaluation.corpus_pilot.source import digest


def test_frozen_candidate_matches_policy_and_source():
    candidate = review.read(blind.OUT / "frozen_candidate.json")
    code = blind.ROOT / "evaluation/chunking_readiness/embedding_r3/blind_evaluation.py"
    assert candidate["code_sha256"][code.relative_to(blind.ROOT).as_posix()] == digest(code)
    assert candidate["chunk_config"]["input_cap"] == 384
    assert candidate["chunk_config"]["narrative_overlap_max"] == 0
    assert candidate["hybrid"]["rrf_constant"] == 60 and candidate["hybrid"]["top_k"] == 10
    assert candidate["original_query_language"] and not candidate["automatically_translate"]
    blind.verify_execution_pins(candidate)


def test_preflight_counts_and_historical_ledger():
    data = review.read(blind.OUT / "cost_and_resource_preflight.json")
    assert (data["documents"], data["chunks"], data["source_partitions"]) == (703, 787, 39)
    assert data["required_query_vectors"] == 72 and data["exact_reusable_query_vectors"] == 0
    assert data["historic_requests"] == 52 and data["historic_tokens"] == 177142
    assert data["expected_tokens"] == 2851 and data["retry_inclusive_requests"] == 2
    assert data["within_existing_hard_caps"]
    assert digest(blind.LEDGER) == review.read(blind.OUT / "integrity_receipt.json")["ledger_sha256"]
    assert not (blind.OUT / "run" / "rankings.json").exists()


def test_cumulative_retry_budget_enforces_limits():
    prior = [{"tokens": 1}] * 99
    result = blind.budget(25, 1, prior)
    assert result["expected_usd"] == .0000005
    assert result["cumulative_requests_with_retries"] == 101 and not result["within_existing_hard_caps"]


def test_query_plan_reuses_exact_payload_only_and_deduplicates():
    reused = input_key("model", "query", "reused")
    wrong_role = input_key("model", "document", "fresh")
    store = SimpleNamespace(model_pin="model", index={reused: (), wrong_role: ()})
    counter = SimpleNamespace(count=lambda text: len(text))
    queries = {("B01", "en"): "reused", ("B02", "en"): "fresh", ("B03", "en"): "fresh"}
    keys, planned, counts = blind.query_plan(queries, counter, store)
    assert keys["B01", "en"] == reused
    assert len(planned) == len(planned[0]) == 1
    assert planned[0][0] == (input_key("model", "query", "fresh"), "fresh", 5)
    assert sum(counts.values()) == 11


def test_development_ids_cannot_pass_sealed_preflight(tmp_path):
    path = tmp_path / "bad.json"
    path.write_text(json.dumps([{"id": i, "queries": {l: "fixture" for l in blind.LANGUAGES}}
                                for i in sorted((blind.IDS - {"B01"}) | {"D01"})]))
    with pytest.raises(Blocked, match="membership"):
        blind.sealed_queries(path)


def test_registration_rejects_answer_keys_and_bad_evidence(tmp_path):
    path = tmp_path / "registry.json"
    registry = {i: ["e"] for i in blind.IDS}
    path.write_text(json.dumps(registry))
    assert blind.registered_pool(path, {"e"}) == registry
    for change in ({"B01": {"anchor": "e"}}, {"B01": ["e", "e"]}, {"D01": ["e"]}, {"B01": ["missing"]}):
        path.write_text(json.dumps(registry | change))
        with pytest.raises(Blocked, match="registry"):
            blind.registered_pool(path, {"e"})


def test_owner_approval_stops_before_any_rank_or_dispatch(monkeypatch):
    monkeypatch.setattr(blind, "sealed_queries", lambda: pytest.fail("Sealed prompts were loaded"))
    with pytest.raises(Blocked, match="owner approval"):
        blind.execute(SimpleNamespace(approval=None, context=None, independent_pool=None))


def test_scoring_denominators_and_missing_pool_judgments():
    a = {"judgment_status": "judged", "relevance_grade": 3, "geography": "compatible",
         "freshness": "snapshot_context", "supports_complete_answer": "yes"}
    b = a | {"relevance_grade": 2, "supports_complete_answer": "no"}
    full = review.measure("B01", ["a", "a"], {("B01", "a"): a, ("B01", "b"): b}, {"a", "b"}, "local", 10)
    assert full["returned"] == full["judged"] == 1
    assert full["precision"] == .1 and full["recall"] == .5 and full["rr"] == 1
    assert full["ndcg"] < 1
    missing = review.measure("B01", ["a"], {("B01", "a"): a}, {"a", "b"}, "local", 10)
    assert missing["precision"] == .1 and missing["recall"] is None and missing["ndcg"] is None
    unknown = review.measure("B01", ["a", "b"], {("B01", "a"): a}, {"a", "b"}, "local", 10)
    assert unknown["precision"] is None and unknown["judged"] == 1
