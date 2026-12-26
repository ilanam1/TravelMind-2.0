"""Freeze (and later verify) the Stage 6.23C evaluation protocol. Written BEFORE any ranking for the cohort was observed.

    python -m evaluation.stage_6_23.c_v1.freeze_protocol write    -> protocol.json
    python -m evaluation.stage_6_23.c_v1.freeze_protocol verify   -> exits non-zero when anything drifted
"""

import dataclasses
import hashlib
import json
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
PROTOCOL = HERE / "protocol.json"
OVERLAY = ROOT / "backend" / "knowledge" / "data" / "district_parent_overlay_v1.json"


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def source_hashes() -> dict:
    files = sorted((ROOT / "backend" / "knowledge").glob("*.py")) + [HERE / "cohort.json", OVERLAY,
                                                                       ROOT / "evaluation/stage_6_23/metrics.py"]
    return {str(p.relative_to(ROOT)).replace("\\", "/"): sha(p) for p in files}


def build() -> dict:
    from backend.knowledge.config import KnowledgeSettings
    closeout = json.loads((ROOT / "evaluation/stage_6_23/closeout_artifact_verification.json").read_text("utf-8"))
    settings = {k: (str(v) if isinstance(v, Path) else v) for k, v in dataclasses.asdict(KnowledgeSettings()).items()
                if k in ("depth", "rrf_k", "max_per_parent", "max_passage_chars", "exclude_accommodation",
                         "exclude_excursion_sections", "district_overlay", "lexical_stopwords")}
    commit = subprocess.run(["git", "log", "-1", "--format=%H"], cwd=ROOT, capture_output=True, text=True).stdout.strip()
    return dict(
        schema="travelmind.stage-6-23c.protocol/1", version="v1", status="frozen_before_observing_cohort_rankings",
        stage_6_23b_commit=commit, overlay_sha256=sha(OVERLAY), cohort_sha256=sha(HERE / "cohort.json"),
        artifact_fingerprints={i["item"]: i.get("sha256") for i in closeout["items"] if i.get("sha256")},
        retrieval_parameters=dict(settings, candidate_depth=40, final_k=10, rrf="exact fractions, k=60, equal weights",
                                  one_slot_per="embedding input and per source parent", entity_channel="not used (entity_names=[])",
                                  production_default_limit=6, evaluation_limit=10),
        source_sha256=source_hashes(),
        independence_statement=("Questions, he/ru renderings, rubrics and (later) relevance labels are authored by the same "
                                "AI coding agent that built the retriever. Single-reviewer, AI-assisted, NOT a human-independent "
                                "holdout. No inter-annotator agreement exists or is claimed. Stage 6.6 development/blind queries are not reused."),
        strategies=dict(lexical="scoped FTS5 only (existing lexical channel, existing caps)",
                        dense="scoped exact cosine only, via the existing dense channel and fusion caps with a single channel",
                        hybrid="existing RRF of lexical + dense"),
        conditions=dict(A="original-language query (en/he/ru)",
                        B="reviewed English query = the English variant of the intent; its results for he/ru are therefore "
                          "identical to the English variant by construction and are NOT independent evidence",
                        C="assistant-generated reformulation: deferred to Stage 6.23D, no claim made"),
        pooling=dict(
            source="all strategies x conditions; passages deduplicated per (destination, passage id), order shuffled with a fixed seed",
            seed=623, depth_en=10, depth_he_ru_dense_hybrid=10, depth_he_ru_lexical=5,
            depth_for_no_relevant_evidence_intents=5, excerpt_chars=450,
            blinding="judge items carry intent, rubric, destination, title, section path and text only: no strategy, rank or score",
            limitation="pool recall is judged-pool recall, never corpus-wide; unjudged passages are counted as non-relevant and reported"),
        labels={"0": "irrelevant to the intent", "1": "partially relevant (see rubric 'partial')",
                "2": "directly relevant (see rubric 'full')", "W": "describes a different place than the requested destination",
                "time_sensitive_content": "boolean: the passage states prices, fares, hours, phone numbers or other changeable facts"},
        metrics=dict(
            hit_at_k="share of positive intents with at least one passage of grade >= 1 in the top k (k=5,10)",
            mrr_at_10="reciprocal rank of the first grade >= 1 passage within 10",
            pool_recall_at_10="relevant (grade>=1) judged-pool passages retrieved in the top 10 / all relevant judged-pool passages",
            ndcg_at_10="graded gains 2^g-1, log2 discount, ideal from the judged pool",
            wrong_destination="returned passage whose page is outside the verified scope (structural) or labelled W",
            wrong_country="returned passage whose accepted page country differs from the requested country",
            irrelevant_result_rate="returned passages graded 0 / returned passages, per positive intent",
            no_evidence="reported by outcome class: scope_unresolved, empty eligible corpus, no candidates, candidates but no relevant evidence, partial, sufficient",
            statistics="paired bootstrap over base intents (10,000 resamples, seed 623); language variants of one intent are never treated as independent"),
        acceptance_criteria=dict(
            hard=["zero returned passages outside the verified scope, all strategies",
                  "zero passages labelled W in the same-name cases AD01-AD04",
                  "zero accommodation-section passages returned",
                  "no network or paid activity beyond the single authorized embedding request (accounting verified)",
                  "security cases SE01-SE04 inert (no exception, in-scope or empty, SE03 invalid_input, nothing echoed)",
                  "every returned passage carries source URL, revision, license, attribution and a verified text digest",
                  "independently_verified_live is false for every passage"],
            quality_primary_strategy="hybrid; English variants of the 38 positive intents",
            quality=dict(hit_at_10_en=">= 0.85", pool_recall_at_10_en=">= 0.70", mrr_at_10_en=">= 0.60",
                         reviewed_english_he_ru="within 0.10 Hit@10 of English (identical by construction: reported as not independently testable)",
                         raw_he_ru="reported separately, no target"),
            no_evidence=("retrieval-layer criterion: >= 5 of the 6 NE base intents (English) end in status no_evidence or scope_unresolved; "
                         "the separate fact 'no relevant passage among those returned' is reported as the input for assistant-level evidence sufficiency, "
                         "not as retrieval success"),
            freshness=("among returned passages judged time_sensitive_content=true for FR01-FR06, >= 0.90 carry time_sensitivity=possibly_time_sensitive; "
                       "over-flagging of passages judged not time-sensitive is reported; 'unknown' is not credited as detection"),
            latency=dict(warm_lexical_p95_seconds=1.5, warm_hybrid_p95_seconds=2.0,
                         definition="retrieval only (excludes the query embedding request), scope already built"),
            no_threshold_changes_after_observation=True),
        verdict_rule=("PASS: all hard criteria and all quality/latency/freshness/no-evidence criteria met. PARTIAL PASS: hard criteria met but one or more "
                      "quality, no-evidence, freshness or latency criteria missed or untestable. FAIL: any hard criterion violated."),
        paid_workload=dict(model="text-embedding-3-small", dimensions=1536, max_unique_inputs=180, requests=1, max_attempts=2,
                           generation_requests=0, cap_usd=0.05, price_usd_per_million_verified="0.02 (official model page, 2026-12-21)"))


def verify() -> list[str]:
    frozen = json.loads(PROTOCOL.read_text("utf-8"))
    now = source_hashes()
    return [f"drift: {k}" for k, v in frozen["source_sha256"].items() if now.get(k) != v] + \
           ([] if sha(OVERLAY) == frozen["overlay_sha256"] else ["drift: overlay"])


if __name__ == "__main__":
    if sys.argv[1:] == ["write"]:
        if PROTOCOL.exists():
            raise SystemExit("protocol.json already frozen; refusing to overwrite")
        PROTOCOL.write_text(json.dumps(build(), indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
        print("frozen", sha(PROTOCOL))
    else:
        problems = verify()
        print("OK" if not problems else problems)
        raise SystemExit(1 if problems else 0)
