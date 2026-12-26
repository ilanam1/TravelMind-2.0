"""Stage 6.23C scoring/evidence-integrity tests (offline; evaluation code only, no production retrieval code touched)."""
import json
from pathlib import Path

import pytest

from evaluation.stage_6_23.c_v1 import score as S

HERE = Path(S.__file__).resolve().parent
RESULTS = HERE / "results"


def test_case_metrics_graded_and_strict():
    grades = {"a": 2, "b": 1, "c": 0, "d": 1}
    m = S.case_metrics(["c", "b", "a", "x"], grades)
    assert m["hit5"] == 1.0 and m["first_rank"] == 2 and m["mrr"] == 0.5
    assert m["unjudged"] == 1 and m["returned"] == 4
    assert m["recall10"] == 2 / 3                      # 2 of 3 judged relevant retrieved (judged-pool recall)
    assert m["s_mrr"] == 1 / 3                         # strict counts grade 2 only
    assert abs(m["irrelevant"] - 0.5) < 1e-12          # c and the unjudged x are non-relevant


def test_empty_result_has_zero_hit_and_no_irrelevant_rate():
    m = S.case_metrics([], {"a": 2})
    assert m["hit10"] == 0.0 and m["empty"] == 1.0 and m["irrelevant"] is None and m["first_rank"] is None


def test_bootstrap_is_seeded_and_deterministic():
    values = [0.0, 1.0, 1.0, 0.5, 0.25]
    assert S.ci(values) == S.ci(values)
    mean_, lo, hi = S.ci(values)
    assert lo <= mean_ <= hi
    diff = S.paired([1, 1, 0], [0, 0, 0])
    assert diff[0] == 2 / 3 and diff[1] <= diff[0] <= diff[2]
    assert S.paired([], []) is None


def test_frozen_thresholds_match_protocol():
    protocol = json.loads((HERE / "protocol.json").read_text("utf-8"))
    quality = protocol["acceptance_criteria"]["quality"]
    assert quality["hit_at_10_en"] == ">= 0.85" and quality["pool_recall_at_10_en"] == ">= 0.70"
    assert quality["mrr_at_10_en"] == ">= 0.60"
    assert S.FROZEN["lexical_p95_s"] == protocol["acceptance_criteria"]["latency"]["warm_lexical_p95_seconds"]
    assert S.FROZEN["hybrid_p95_s"] == protocol["acceptance_criteria"]["latency"]["warm_hybrid_p95_seconds"]


needs_judge_view = pytest.mark.skipif(not (RESULTS / "judge_view.jsonl").exists(),
                                      reason="judge_view.jsonl is a local-only artifact (see EXCLUDED_ARTIFACTS.md)")


@needs_judge_view
def test_labels_cover_the_whole_blinded_pool_with_valid_grades():
    labels = json.loads((RESULTS / "labels.json").read_text("utf-8"))
    view = [json.loads(line) for line in (RESULTS / "judge_view.jsonl").read_text("utf-8").splitlines() if line]
    assert {v["item"] for v in view} == set(labels) and len(labels) == 1485
    assert {lab["g"] for lab in labels.values()} <= {0, 1, 2}
    assert not any("W" in lab and lab["W"] for lab in labels.values())


@needs_judge_view
def test_judge_view_is_blinded():
    forbidden = ("lexical", "dense", "hybrid", "rank", "score", "strategy", "origin")
    for line in (RESULTS / "judge_view.jsonl").read_text("utf-8").splitlines()[:200]:
        keys = set(json.loads(line))
        assert not any(any(f in key for f in forbidden) for key in keys), keys


def test_scores_file_is_consistent_with_recorded_run():
    scores = json.loads((RESULTS / "scores.json").read_text("utf-8"))
    run = json.loads((RESULTS / "run_all.json").read_text("utf-8"))
    assert scores["nondeterministic_repeats"] == run["nondeterministic_repeats"] == 0
    assert scores["safety"]["ALL"]["out_of_scope"] == 0 and scores["safety"]["ALL"]["accommodation"] == 0
    assert scores["judged"]["items"] == 1485 and scores["judged"]["intents"] == 55
    acceptance = scores["acceptance"]
    assert acceptance["verdict"] in ("PASS", "PARTIAL PASS", "FAIL")
    hard = [v for k, v in acceptance.items() if k.startswith("hard_")]
    assert (acceptance["verdict"] == "FAIL") == (not all(hard))


def test_scoring_reproduces_from_recorded_inputs(tmp_path):
    scores = json.loads((RESULTS / "scores.json").read_text("utf-8"))
    cohort, run, labels, private, _ = S.load()
    grades, wrong, ts = S.build_judgements(labels, private)
    cases = {c["case_id"]: c for c in cohort["cases"]}
    recs = {(r["case_id"], r["strategy"]): r for r in run["records"]}
    _, table = S.quality(cases, recs, grades)
    assert table["hybrid|en"]["hit10"] == scores["quality"]["hybrid|en"]["hit10"]
    assert table["hybrid|en"]["recall10"] == scores["quality"]["hybrid|en"]["recall10"]
    assert S.freshness(cases, recs, grades, ts)["hybrid|ALL"] == scores["freshness"]["hybrid|ALL"]
