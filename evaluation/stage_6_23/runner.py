"""Stage 6.23C runner structure (NOT executed in Stage 6.23B).

Offline by construction: it never builds a network or embedding client. Query vectors, when evaluated, are read from a
pre-computed ``.npz`` produced by a separately authorized embedding step (see STAGE_6_23B_RETRIEVAL_EVALUATION_PLAN.md);
without it the run is explicitly lexical-only. The cohort file is authored independently of retrieval output.

    python -m evaluation.stage_6_23.runner --cohort cohort.json --judgements judgements.json --out results.json
        [--vectors vectors.npz] [--artifact-root C:\\path]
"""

import argparse
import json
import sys
from pathlib import Path

from backend.knowledge.config import KnowledgeSettings
from backend.knowledge.retrieval import KnowledgeRetriever
from evaluation.stage_6_23.metrics import summarize

CASE_FIELDS = ("case_id", "intent_id", "language", "kind", "destination_geonames_id", "country_code", "query",
               "entity_names", "expected_status")


def load_cases(path: Path) -> list[dict]:
    cases = json.loads(path.read_text(encoding="utf-8"))["cases"]
    for case in cases:
        missing = [f for f in CASE_FIELDS if f not in case]
        if missing:
            raise ValueError(f"cohort case lacks {missing}")
    return cases


def run(cases, grades, retriever, vectors=None) -> list[dict]:
    allowed = {}
    out = []
    for case in cases:
        request = {"destination": {"geonames_id": case["destination_geonames_id"],
                                   **({"country_code": case["country_code"]} if case["country_code"] else {})},
                   "query": case["query"], "entity_names": case["entity_names"], "limit": 10}
        if vectors is not None and case["case_id"] in vectors:
            request["query_vector"] = vectors[case["case_id"]].tolist()
        result = retriever.retrieve(request)
        key = case["destination_geonames_id"]
        if key not in allowed:
            from backend.knowledge.contracts import DestinationIdentity
            resolution = retriever.resolver.resolve(DestinationIdentity(geonames_id=key))
            allowed[key] = {p.page_id for p in resolution.pages} if resolution.ok else set()
        passages = [{"id": p.passage_id, "in_scope": p.page_id in allowed[key]} for p in result.passages]
        out.append({**{f: case[f] for f in CASE_FIELDS}, "status": result.status, "mode": result.mode,
                    "ranked": [p["id"] for p in passages], "passages": passages,
                    "grades": grades.get(case["case_id"], {}), "latency_ms": result.diagnostics.total_ms})
    return out


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cohort", type=Path, required=True)
    parser.add_argument("--judgements", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--vectors", type=Path)
    parser.add_argument("--artifact-root", type=Path)
    args = parser.parse_args(argv)
    settings = KnowledgeSettings.from_env()
    if args.artifact_root:
        import dataclasses
        settings = dataclasses.replace(settings, enabled=True, artifact_root=args.artifact_root)
    vectors = None
    if args.vectors:
        import numpy as np
        archive = np.load(args.vectors)
        vectors = {name: archive[name] for name in archive.files}
    grades = json.loads(args.judgements.read_text(encoding="utf-8"))
    results = run(load_cases(args.cohort), grades, KnowledgeRetriever(settings), vectors)
    args.out.write_text(json.dumps({"summary": summarize(results), "cases": results}, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
