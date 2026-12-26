"""Offline tests for the Stage 6.23C evaluation preparation (design arithmetic, metric math, runner contract)."""

import json
from pathlib import Path

import pytest

from evaluation.stage_6_23 import metrics, runner

DESIGN = json.loads((Path(__file__).resolve().parents[1] / "evaluation/stage_6_23/cohort_design.json").read_text("utf-8"))


def test_cohort_design_counts_are_consistent():
    base = sum(c["base_intents"] for c in DESIGN["categories"])
    assert base == DESIGN["totals"]["base_intents"] == 60
    assert base * DESIGN["variants_per_intent"] == DESIGN["totals"]["query_variants"] == 180
    for kind, counts in DESIGN["totals"]["by_kind"].items():
        total = sum(c["base_intents"] for c in DESIGN["categories"] if c["kind"] == kind)
        assert total == counts["base"] and counts["variants"] == total * 3


def test_ranking_metrics():
    grades = {"a": 2, "b": 1, "c": 0, "d": 2}
    assert metrics.hit_at_k(["c", "a"], grades, 1) == 0.0 and metrics.hit_at_k(["c", "a"], grades, 2) == 1.0
    assert metrics.reciprocal_rank(["c", "b"], grades) == 0.5 and metrics.reciprocal_rank(["c"], grades) == 0.0
    assert metrics.pool_recall_at_k(["a", "c"], grades, 2) == pytest.approx(1 / 3)
    assert metrics.pool_recall_at_k(["a"], {"x": 0}, 5) is None
    assert metrics.ndcg_at_k(["a", "d", "b"], grades, 3) == pytest.approx(1.0)
    assert metrics.ndcg_at_k(["b", "c", "a"], grades, 3) < 1.0
    assert metrics.ndcg_at_k(["d", "a"], {"a": 2, "d": 2}, 2) == pytest.approx(1.0)
    assert metrics.ndcg_at_k(["c"], {"c": 0}, 3) is None


def case(kind="positive", status="retrieved", ranked=("a",), grades=None, expected="retrieved", scope=True, ms=5.0):
    return dict(kind=kind, status=status, ranked=list(ranked), grades=grades or {"a": 2}, expected_status=expected,
                passages=[{"id": r, "in_scope": scope} for r in ranked], latency_ms=ms)


def test_summary_reports_wrong_destination_and_no_evidence():
    cases = [case(), case(ranked=(), status="no_evidence", grades={"a": 2}), case(kind="no_evidence", status="no_evidence",
             ranked=(), grades={}, expected="no_evidence"), case(scope=False, ranked=("z",), grades={})]
    summary = metrics.summarize(cases)
    assert summary["wrong_destination_rate"] == pytest.approx(1 / 2)
    assert summary["correct_no_evidence_rate"] == 1.0
    assert summary["empty_result_rate_positive"] == pytest.approx(1 / 3)
    assert summary["latency"]["n"] == 4 and metrics.destination_coverage([{"status": "scope_unresolved"}]) == 0.0


def test_runner_requires_complete_cases_and_builds_no_client(tmp_path):
    path = tmp_path / "cohort.json"
    path.write_text(json.dumps({"cases": [{"case_id": "x"}]}), encoding="utf-8")
    with pytest.raises(ValueError):
        runner.load_cases(path)
    source = Path(runner.__file__).read_text(encoding="utf-8")
    assert all(word not in source for word in ("openai", "httpx", "requests", "urllib", "socket"))


INVENTORY = Path("C:/TravelMindBuilds/wikivoyage-pinned-v1/inventory/source.sqlite")
GEONAMES = Path(__file__).resolve().parents[1] / "data/processed/geonames/geonames_clean.parquet"
FROZEN_OVERLAY_SHA256 = "4947aebcfbc5d2a7be0a20888a0f93f6fdfc0d5695024fa4caa871d10d86bff3"


def test_overlay_is_frozen_and_every_entry_passes_the_internal_review():
    import hashlib

    from evaluation.stage_6_23 import review_overlay
    assert hashlib.sha256(review_overlay.OVERLAY.read_bytes()).hexdigest() == FROZEN_OVERLAY_SHA256
    if not (INVENTORY.is_file() and GEONAMES.is_file()):
        pytest.skip("inventory or GeoNames extract not available")
    document, entries, problems = review_overlay.audit(INVENTORY, GEONAMES)
    assert len(entries) == 55 and problems == {} and all(e["verdict"] == "consistent" for e in entries)
