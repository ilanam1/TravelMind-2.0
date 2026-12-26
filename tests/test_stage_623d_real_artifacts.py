"""Stage 6.23D: production dense mode versus the recorded Stage 6.23C dense rankings, on the real accepted artifacts.

Read-only and offline. Skipped unless TRAVELMIND_KNOWLEDGE_ARTIFACT_ROOT points at the accepted artifacts AND the local-only
verified ``c_v1/results/vectors.npz`` exists (it is deliberately not committed, see EXCLUDED_ARTIFACTS.md). Reports the
number of compared queries; a pass means the production path reproduces the evaluation dense rankings exactly.
"""
import json
import os
import socket
from pathlib import Path

import pytest

ROOT = os.environ.get("TRAVELMIND_KNOWLEDGE_ARTIFACT_ROOT", "")
RESULTS = Path(__file__).resolve().parents[1] / "evaluation" / "stage_6_23" / "c_v1" / "results"
pytestmark = pytest.mark.skipif(not ROOT or not Path(ROOT).is_dir() or not (RESULTS / "vectors.npz").exists(),
                                reason="real artifacts or the local-only verified query vectors are not available")


def test_production_dense_reproduces_the_recorded_evaluation_rankings(monkeypatch):
    import numpy as np
    from backend.knowledge.config import KnowledgeSettings
    from backend.knowledge.retrieval import KnowledgeRetriever
    from evaluation.stage_6_23.c_v1.embed_queries import digest_of
    from evaluation.stage_6_23.c_v1.strategies import K, _request

    def refuse(*args, **kwargs):
        raise AssertionError("network access in an offline test")
    monkeypatch.setattr(socket.socket, "connect", refuse)
    here = RESULTS.parent
    cohort = json.loads((here / "cohort.json").read_text("utf-8"))
    recorded = {(r["case_id"], r["strategy"]): [p["id"] for p in r["passages"]]
                for r in json.loads((RESULTS / "run_all.json").read_text("utf-8"))["records"]}
    vectors = np.load(RESULTS / "vectors.npz")
    retriever = KnowledgeRetriever(KnowledgeSettings(enabled=True, artifact_root=Path(ROOT)))
    compared = {"dense": 0, "hybrid": 0}
    for case in cohort["cases"]:
        if not case["embed"]:
            continue
        vector = vectors[digest_of(case["query"])]
        for strategy in ("dense", "hybrid"):
            if (case["case_id"], strategy) not in recorded or recorded[(case["case_id"], strategy)] is None:
                continue
            request = _request(case, vector) | {"strategy": strategy}
            result = retriever.retrieve(request)
            assert result.mode == strategy and not result.degraded, case["case_id"]
            assert [p.passage_id for p in result.passages] == recorded[(case["case_id"], strategy)], (case["case_id"], strategy)
            compared[strategy] += 1
    assert compared["dense"] > 100 and compared["hybrid"] > 100, compared
    print("compared", compared)
