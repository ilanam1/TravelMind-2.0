"""Stage 6.23C strategy runner (evaluation-only adapter around the frozen, unmodified backend/knowledge package).

lexical = KnowledgeRetriever.retrieve without a query vector (the production lexical-only path);
hybrid  = KnowledgeRetriever.retrieve with the validated query vector (the production hybrid path);
dense   = evaluation-only: the same scope, eligible corpus, dense index, caps and final materialisation, with a single channel.
All use final K = 10. Nothing here changes the production ranking policy.
"""

import json
import socket
import sys
import time
from pathlib import Path

from backend.knowledge.contracts import DestinationIdentity
from backend.knowledge.dense import QueryVectorError, dense_search, validate_query_vector
from backend.knowledge.fusion import fuse
from backend.knowledge.retrieval import KnowledgeRetriever
from backend.knowledge.store import ArtifactError

HERE = Path(__file__).resolve().parent
K = 10


def _passage(p, in_scope, country):
    return dict(id=p.passage_id, page_id=p.page_id, title=p.article_title, section=p.section_path, family=p.family,
                admission=p.admission.reason, in_scope=in_scope, country=country,
                accommodation=p.section_path.split(" > ")[0].strip().casefold() == "sleep",
                time_sensitivity=p.freshness.time_sensitivity, verified_live=p.freshness.independently_verified_live,
                attribution_complete=bool(p.source_url and p.revision and p.license and p.attribution),
                lexical_rank=p.rank.lexical_rank, dense_rank=p.rank.dense_rank, fusion_score=p.rank.fusion_score,
                dense_score=p.rank.dense_score)


def _request(case, vector):
    request = {"destination": {"geonames_id": case["destination_geonames_id"],
                               **({"country_code": case["country_code"]} if case["country_code"] else {})},
               "query": case["query"], "entity_names": case["entity_names"], "limit": K}
    if vector is not None:
        request["query_vector"] = [float(x) for x in vector]
    return request


def _dense_only(retriever, case, vector):
    """Same scope/corpus/index/caps as production, single dense channel."""
    started = time.perf_counter()
    identity = DestinationIdentity(geonames_id=case["destination_geonames_id"],
                                   country_code=case["country_code"])
    resolution = retriever.resolver.resolve(identity)
    if not resolution.ok:
        return dict(status="scope_unresolved", passages=[], timings=dict(total_ms=(time.perf_counter() - started) * 1000))
    corpus, _ = retriever._corpus(resolution)
    if not corpus.chunks:
        return dict(status="no_evidence", passages=[], timings=dict(total_ms=(time.perf_counter() - started) * 1000))
    try:
        query = validate_query_vector(vector)
    except QueryVectorError as error:
        return dict(status="invalid_vector", reason=error.reason, passages=[], timings={})
    clock = time.perf_counter()
    index = retriever._dense_index(resolution, corpus)
    hits = dense_search(index, query, corpus, depth=retriever.settings.depth)
    dense_ms = (time.perf_counter() - clock) * 1000
    fused = fuse({"dense": hits}, rrf_k=retriever.settings.rrf_k, limit=K, max_per_parent=retriever.settings.max_per_parent)
    clock = time.perf_counter()
    passages = retriever._materialise(fused, corpus, resolution)
    materialize_ms = (time.perf_counter() - clock) * 1000
    return dict(status="retrieved", passages=passages,
                timings=dict(dense_ms=dense_ms, materialize_ms=materialize_ms, total_ms=(time.perf_counter() - started) * 1000))


class Evaluator:
    def __init__(self, retriever: KnowledgeRetriever):
        self.retriever = retriever
        self._scope = {}
        self._pagecountry = {}

    def scope_pages(self, case):
        key = case["destination_geonames_id"]
        if key not in self._scope:
            resolution = self.retriever.resolver.resolve(DestinationIdentity(geonames_id=key))
            self._scope[key] = ({p.page_id for p in resolution.pages}, resolution.country_code) if resolution.ok else (set(), None)
        return self._scope[key]

    def page_country(self, page_id):
        if page_id not in self._pagecountry:
            db = self.retriever.store.inventory()
            row = db.execute("select json_extract(payload,'$.country_context_code') c from context where id=?", [page_id]).fetchone()
            db.close()
            self._pagecountry[page_id] = row["c"] if row else None
        return self._pagecountry[page_id]

    def convert(self, case, passages):
        pages, scope_country = self.scope_pages(case)
        return [_passage(p, p.page_id in pages, self.page_country(p.page_id)) for p in passages]

    def run(self, strategy, case, vector=None):
        try:
            if strategy == "dense":
                out = _dense_only(self.retriever, case, vector)
                return dict(status=out["status"], mode="dense_only", passages=self.convert(case, out["passages"]),
                            timings=out["timings"])
            result = self.retriever.retrieve(_request(case, vector if strategy == "hybrid" else None))
        except ArtifactError as error:
            return dict(status="artifacts_unavailable", reason=error.code, mode="none", passages=[], timings={})
        d = result.diagnostics
        return dict(status=result.status, mode=result.mode, degraded_reason=d.degraded_reason, passages=self.convert(case, result.passages),
                    candidates=dict(lexical=d.lexical_candidates, dense=d.dense_candidates),
                    timings=dict(scope_ms=d.scope_ms, scope_cache_hit=d.scope_cache_hit, lexical_ms=d.lexical_ms, dense_ms=d.dense_ms,
                                 fusion_ms=d.fusion_ms, materialize_ms=d.materialize_ms, total_ms=d.total_ms))


def block_network():
    def forbidden(*args, **kwargs):
        raise RuntimeError("network access is forbidden during offline evaluation")
    socket.socket.connect = forbidden
    socket.create_connection = forbidden


def lexical_baseline(artifact_root: Path, out: Path):
    """Offline preflight: frozen protocol check, lexical-only run of all 180 cases (twice for warm timing)."""
    from backend.knowledge.config import KnowledgeSettings
    from evaluation.stage_6_23.c_v1 import freeze_protocol
    problems = freeze_protocol.verify()
    if problems:
        raise SystemExit(f"protocol drift, refusing to run: {problems}")
    block_network()
    cohort = json.loads((HERE / "cohort.json").read_text("utf-8"))
    evaluator = Evaluator(KnowledgeRetriever(KnowledgeSettings(enabled=True, artifact_root=artifact_root)))
    records = []
    for case in cohort["cases"]:
        records.append(dict(case_id=case["case_id"], lexical=evaluator.run("lexical", case)))
    warm = []
    for _ in range(2):
        for case in cohort["cases"]:
            started = time.perf_counter()
            again = evaluator.run("lexical", case)
            warm.append(dict(case_id=case["case_id"], ms=(time.perf_counter() - started) * 1000,
                             same=[p["id"] for p in again["passages"]] == [p["id"] for p in next(
                                 r for r in records if r["case_id"] == case["case_id"])["lexical"]["passages"]]))
    out.write_text(json.dumps(dict(schema="travelmind.stage-6-23c.lexical-baseline/1", records=records,
                                   warm_repeats=warm), indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    return records, warm


if __name__ == "__main__":
    results = HERE / "results"
    results.mkdir(exist_ok=True)
    records, warm = lexical_baseline(Path(sys.argv[1]), results / "lexical_baseline.json")
    print(len(records), "cases;", sum(1 for w in warm if not w["same"]), "nondeterministic repeats")
