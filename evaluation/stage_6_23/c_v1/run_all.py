"""Stage 6.23C: lexical / dense / hybrid over the frozen cohort with the verified query vectors (offline, network blocked).

Per destination: pass 0 (cold scope, rankings kept) then two warm passes (timings; rankings must be identical).
Usage: python -m evaluation.stage_6_23.c_v1.run_all <artifact_root>
"""
import collections
import json
import sys
import time
from pathlib import Path

import numpy as np

from backend.knowledge.config import KnowledgeSettings
from backend.knowledge.dense import validate_query_vector
from backend.knowledge.retrieval import KnowledgeRetriever
from evaluation.stage_6_23.c_v1 import freeze_protocol
from evaluation.stage_6_23.c_v1.embed_queries import digest_of
from evaluation.stage_6_23.c_v1.strategies import Evaluator, block_network

HERE = Path(__file__).resolve().parent
STRATEGIES = ("lexical", "dense", "hybrid")


def main(root):
    problems = freeze_protocol.verify()
    if problems:
        raise SystemExit(f"protocol drift: {problems}")
    block_network()
    cohort = json.loads((HERE / "cohort.json").read_text("utf-8"))
    vectors = np.load(HERE / "results" / "vectors.npz")
    evaluator = Evaluator(KnowledgeRetriever(KnowledgeSettings(enabled=True, artifact_root=Path(root))))
    by_dest = collections.OrderedDict()
    for case in cohort["cases"]:
        by_dest.setdefault(case["destination_geonames_id"], []).append(case)
    records, timings, mismatches = {}, [], 0
    for dest, cases in by_dest.items():
        for pass_no in range(3):
            for case in cases:
                vector = vectors[digest_of(case["query"])] if case["embed"] else None
                for strategy in STRATEGIES:
                    if strategy != "lexical" and vector is None:
                        continue
                    started = time.perf_counter()
                    out = evaluator.run(strategy, case, vector)
                    wall = (time.perf_counter() - started) * 1000
                    key = f"{case['case_id']}|{strategy}"
                    ranking = [p["id"] for p in out["passages"]]
                    timings.append(dict(case_id=case["case_id"], strategy=strategy, language=case["language"], category=case["category"],
                                        pass_no=pass_no, destination=dest, wall_ms=wall, status=out["status"], n=len(ranking),
                                        parts={k: v for k, v in out["timings"].items() if k != "scope_cache_hit"},
                                        scope_cache_hit=out["timings"].get("scope_cache_hit")))
                    if pass_no == 0:
                        records[key] = dict(case_id=case["case_id"], strategy=strategy, **out)
                    elif ranking != [p["id"] for p in records[key]["passages"]]:
                        mismatches += 1
        print("done", dest, flush=True)
    out = HERE / "results" / "run_all.json"
    out.write_text(json.dumps(dict(schema="travelmind.stage-6-23c.run-all/1", nondeterministic_repeats=mismatches,
                                   records=list(records.values()), timings=timings), ensure_ascii=False) + "\n", encoding="utf-8")
    print("records", len(records), "nondeterministic", mismatches)


if __name__ == "__main__":
    main(sys.argv[1])
