import json

import pytest

from evaluation.chunking_readiness.embedding_r3 import review


def label(row, grade=2, origin="ai", status="judged"):
    return dict.fromkeys(review.FIELDS, "") | dict(
        intent_id=row["intent_id"], evidence_id=row["evidence_id"], relevance_grade=grade,
        judgment_origin=origin, reviewer_identifier="fixture", rubric_version=review.RUBRIC,
        evidence_hash=review.evidence_hash(row), judgment_status=status,
        geography="compatible", freshness="snapshot_context", supports_complete_answer="yes")


@pytest.fixture(scope="module")
def frozen():
    return review.load()


def test_coverage_and_sampling(frozen):
    lookup, ranks, _, coverage = frozen
    selected = review.human_sample(lookup, ranks)
    assert selected == review.human_sample(dict(reversed(list(lookup.items()))), ranks)
    assert len(selected) == 72
    assert set(i for i, _ in selected) == review.INTENTS
    assert sum(c["ranking_lists"] for c in coverage.values()) == 720
    assert "wrong_location_signal" in selected.values()


@pytest.mark.parametrize("updates", [
    {"relevance_grade": 4}, {"relevance_grade": True}, {"evidence_hash": "tampered"},
    {"intent_id": "B01"}, {"judgment_origin": "human"}, {"geography": "near"},
    {"freshness": "live_verified"}, {"judgment_status": "unknown"},
])
def test_rejects_invalid_judgment(frozen, tmp_path, updates):
    lookup = frozen[0]
    row = label(next(iter(lookup.values()))) | updates
    path = tmp_path / "labels.jsonl"
    path.write_text(json.dumps(row), encoding="utf-8")
    with pytest.raises(ValueError):
        review.import_labels(path, "ai", lookup)


def test_unknown_and_duplicate(frozen, tmp_path):
    lookup = frozen[0]
    row = label(next(iter(lookup.values())), "", status="unknown")
    path = tmp_path / "labels.jsonl"
    path.write_text(json.dumps(row), encoding="utf-8")
    assert next(iter(review.import_labels(path, "ai", lookup).values()))["judgment_status"] == "unknown"
    path.write_text("\n".join([json.dumps(row)] * 2), encoding="utf-8")
    with pytest.raises(ValueError, match="Duplicate"):
        review.import_labels(path, "ai", lookup)


def test_metrics_and_incomplete_pool(frozen):
    lookup = frozen[0]
    picks = [k for k in lookup if k[0] == "D01"][:3]
    a, b, c = [e for _, e in picks]
    labels = {k: label(lookup[k], grade) for k, grade in zip(picks, (0, 3, 2), strict=True)}
    full = review.measure("D01", [a, a, b], labels, {a, b, c}, "local", 5)
    assert full["precision"] == 0.2 and full["recall"] == 0.5 and full["rr"] == 0.5
    assert 0 < full["ndcg"] < 1 and full["complete_evidence_support"]
    incomplete = review.measure("D01", [b], {picks[1]: labels[picks[1]]}, {a, b, c}, "local", 5)
    assert incomplete["precision"] == 0.2 and incomplete["recall"] is None and incomplete["ndcg"] is None
    missing = review.measure("D01", [b, c], {picks[1]: labels[picks[1]]}, {a, b, c}, "local", 5)
    assert missing["precision"] is None and missing["judged"] == 1


def test_agreement_uses_only_paired_numeric_sample_rows(frozen):
    lookup = frozen[0]
    keys = list(lookup)[:3]
    ai = {k: label(lookup[k], i) for i, k in enumerate(keys)}
    human = {k: label(lookup[k], i, "human") for i, k in enumerate(keys[:2])}
    assert review.agreement(ai, human, keys) == {"paired": 2, "exact": 2, "quadratic_weighted_kappa": 1}
    assert review.agreement(ai, {}, keys)["quadratic_weighted_kappa"] is None
