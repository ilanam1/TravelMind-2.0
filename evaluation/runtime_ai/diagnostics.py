"""Compare fixed oracle channel variants over sealed development evidence."""

from pathlib import Path
import csv
from collections import Counter
from tempfile import NamedTemporaryFile

from evaluation.evidence_validation import adjudication as a, scoring, routing
from evaluation.geographic_hybrid import __main__ as g
from .service import Plan, retrieve

OUT = Path(__file__).resolve().parent / "artifacts_v1"


def run(engine, queries, vectors):
    original = [r for r in a.review.read(a.INPUTS/"development_rankings.json") if r["policy"]=="scoped_hybrid"]
    rows = [r | {"policy":"original_hybrid"} for r in original]
    union = {}
    lookup, older, _ = g.frozen_labels()
    packet = a.packet()
    labels = older | scoring.locked(packet)
    pool = lookup | {a.review.key(r):r for r in packet}
    a.require(len(labels)==len(pool)==817,"Accepted development judgments differ")
    for intent in sorted(a.review.INTENTS):
        english = queries[intent,"en"]
        scope = g.oracle(engine,intent,english.original)
        engine.scope(scope)
        def vector_for(language):
            return lambda text: (queries[intent,language].vector_key,vectors[intent,language])
        for language in ("en","he","ru"):
            row = next(r for r in original if (r["intent"],r["language"]) == (intent,language))
            english_row = next(r for r in original if (r["intent"],r["language"]) == (intent,"en"))
            rows.append(english_row | {"policy":"english_dense_english_lexical","language":language})
            if language=="en":
                rows.append(row | {"policy":"original_dense_english_lexical"})
                continue
            q = queries[intent,language]
            plan = Plan(routing.UnderstoodQuery(q.original,language,canonical_english=english.original,
                       transformation_origin="oracle_paired_english"),scope,())
            result = retrieve(engine,plan,vector_for(language))
            evidence = g.evidence_rows(result["evidence"],intent,queries,union)
            rows.append(row | dict(policy="original_dense_english_lexical",hits=evidence,
                channel_plan=result["channel_plan"],local_seconds=sum(result["timings"].values())))
        print(f"Oracle diagnostic {intent} complete",flush=True)
    for key in union.keys() & pool.keys():
        a.require(a.review.evidence_hash(union[key])==a.review.evidence_hash(pool[key]),
                  "Reused development evidence differs")
    missing = sorted(union.keys()-labels.keys())
    expanded = pool | union
    details = scoring.adjudicated_scores(rows,expanded,labels)
    # Baseline and new variants are scored against the same expanded registry.
    summary = [r for r in g.summary(details) if r["cohort"]=="all_executed"]
    coverage = Counter(key[0] for key in missing)
    OUT.mkdir(exist_ok=True)
    a.save_json(OUT/"oracle_metrics.json",dict(intents=12,paired_variants=36,existing_pool=len(pool),
        expanded_pool=len(expanded),new_unjudged_pairs=len(missing),missing_by_intent=coverage,
        translation="paired English oracle; English-only ranking reused for the other languages",
        summary=summary,per_query=details))
    a.save_json(OUT/"oracle_rankings.json", rows)
    if missing:
        # Keep method, rank and expected answers out of the reviewer-facing packet.
        with NamedTemporaryFile(dir=OUT, delete=False, mode="w", encoding="utf-8-sig",newline="") as f:
            writer=csv.DictWriter(f,fieldnames=(*a.review.EVIDENCE,*a.review.BLANK))
            writer.writeheader()
            writer.writerows(union[k] | dict.fromkeys(a.review.BLANK,"") for k in missing)
        Path(f.name).replace(OUT/"oracle_review.csv")
