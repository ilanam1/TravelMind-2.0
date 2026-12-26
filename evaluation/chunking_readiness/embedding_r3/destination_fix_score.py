"""Score fixed development rankings against locked and supplemental evidence."""
from collections import Counter, defaultdict
from statistics import mean

import numpy as np
import pyarrow.parquet as pq

from evaluation.chunking_pilot.sample import read
from evaluation.corpus_full.__main__ import peak_bytes, windows_memory
from evaluation.corpus_pilot.source import digest, save_json
from .destination_fix import (D02, OUT, PROFILE, RESULTS, compatibility, oracle_context,
                              protected_hashes)
from . import ranking, review
from .review_closeout.ai_development_review import atomic_rows
from .inputs import development


def evaluate(rows, labels, pool, removed, origins):
    scored = []
    for row in rows:
        hits = [h["evidence"] for h in row["hits"]]
        intent = row["intent"]
        for k in (5, 10):
            keys = list(dict.fromkeys(hits))[:k]
            tags = {hit["evidence"]: hit["geographic_signal"] for hit in row["hits"]}
            values = review.measure(intent, hits, labels, pool[intent], row["expected"], k)
            unknown = sum(tags[key] in {"unknown", "conflict"} for key in keys)
            scoped = row["policy"].startswith("scope")
            relevant = {e for e in pool[intent] if (intent, e) in labels
                        and labels[intent, e]["judgment_status"] == "judged"
                        and int(labels[intent, e]["relevance_grade"]) >= 2}
            scored.append(dict(policy=row["policy"], language=row["language"], intent=intent, cutoff=k,
                search_ms=row["search_ms"], unknown_geography=unknown, metadata_counts=Counter(tags[e] for e in keys),
                relevant_excluded_by_scope=sorted(relevant & removed[intent]) if scoped else [],
                baseline_relevant_missing=sorted(relevant & (origins[intent, row["language"], k] - set(keys))),
                empty_result=not keys, **values))
    return scored


def summaries(scored):
    grouped = defaultdict(list)
    for row in scored:
        for language in (row["language"], "all"):
            grouped[row["policy"], language, row["cutoff"]].append(row)
    result = {}
    for (policy, lang, k), rows in grouped.items():
        metrics = {}
        subset = [r for r in rows if r["expected"] == "local"]
        for field in ("recall", "precision", "rr", "ndcg", "complete_evidence_support"):
            extended = [r[field] for r in subset if r[field] is not None]
            metrics[field] = dict(value=mean(extended) if extended else None, valid=len(extended))
        total = sum(r["returned"] for r in rows)
        n = sum(r["geography_applicable"] for r in rows)
        mismatches = sum(r["geography_incompatible"] for r in rows)
        unknown = sum(r["unknown_geography"] for r in rows)
        judged = sum(r["judged"] for r in rows)
        recall = metrics["recall"]["value"]
        metrics.update(wrong_geography=mismatches, geography_applicable=n,
            mismatch_rate=mismatches/n if n else None, unknown_geography=unknown,
            unknown_rate=unknown/total if total else None, returned=total, judged=judged,
            empty=sum(r["empty_result"] for r in rows), lists=len(rows),
            search_p50_p95_ms=[float(np.percentile([r["search_ms"] for r in rows], q)) for q in (50, 95)],
            missing_current=[dict(intent=r["intent"], language=r["language"], expected=r["expected"],
                                  answer_support="not_evaluated", returned=r["returned"])
                             for r in rows if r["expected"] != "local"],
            gates_at_10=(
                dict(recall=recall is not None and metrics["recall"]["valid"] == len(subset) and recall >= .75,
                     geographic_mismatch=n > 0 and mismatches/n <= .05,
                     complete_top_k=judged == total) if k == 10 else None))
        result[f"{policy}/{lang}/{k}"] = metrics
    return result


def main():
    receipt = read(OUT / "progress.json")
    if (digest(OUT / "rankings.json") != receipt["rank_file_sha256"]
            or digest(OUT / "unjudged_review.json") != receipt["review_file_sha256"]
            or protected_hashes() != receipt["accepted_hashes"]):
        raise ValueError("Input changed after ranking")
    lookup, _, _, _ = review.load()
    labels = review.import_labels(review.REVIEW / "ai_completed.jsonl", "ai", lookup)
    original = labels.copy()
    new = read(OUT / "unjudged_review.json")
    decision_file = OUT / "semantic_addendum.txt"
    decisions = [line.split("|", 5) for line in decision_file.read_text(encoding="utf-8").splitlines()
                 if line.strip() and not line.startswith("#")] if decision_file.exists() else []
    supplement = OUT / "additional_ai_judgments.jsonl"
    if decisions:
        rows = []
        for i, (item, decision) in enumerate(zip(new, decisions, strict=True), 1):
            number, grade, geo, fresh, support, notes = (x.strip() for x in decision)
            if int(number) != i:
                raise ValueError("Semantic addendum ordinal differs")
            rows.append(dict(intent_id=item["intent_id"], evidence_id=item["evidence_id"], relevance_grade=int(grade),
                geography=geo, freshness=fresh, supports_complete_answer=support, notes=notes,
                judgment_origin="ai", reviewer_identifier="codex-r3-fix-semantic-addendum-01",
                rubric_version=review.RUBRIC, evidence_hash=review.evidence_hash(item), judgment_status="judged"))
        if not supplement.exists():
            atomic_rows(supplement, rows)
        pending = {review.key(r): r for r in new}
        additional = review.import_labels(supplement, "ai", pending)
        if list(additional.values()) != rows or additional.keys() & labels.keys():
            raise ValueError("Supplement differs or overlaps locked labels")
        labels.update(additional)
    pool = defaultdict(set)
    for i, e in [*lookup, *map(review.key, new)]:
        pool[i].add(e)
    ranks = read(OUT / "rankings.json")
    baseline = {(r["intent"], r["language"], k): {x["evidence"] for x in r["hits"][:k]}
                for r in ranks if r["policy"] == "country_original" for k in (5, 10)}
    path = read(RESULTS / f"{PROFILE}-vectors.json")["provenance_parquet"]
    chunks = pq.read_table(RESULTS / path).to_pylist()
    contexts = oracle_context(chunks, development())
    removed = {intent: {ranking.evidence_id(c) for c in chunks if
                        compatibility(context, c["geography"]) in {"different_country", "different_settlement"}}
               for intent, (_, context) in contexts.items()}
    detail = evaluate(ranks, labels, pool, removed, baseline)
    metrics = summaries(detail)
    save_json(OUT / "metrics_by_intent.json", detail)
    save_json(OUT / "comparison.json", metrics)
    strict = labels | {D02: labels[D02] | {"relevance_grade": 0}}
    strict_metrics = summaries(evaluate(ranks, strict, pool, removed, baseline))
    save_json(OUT / "d02_rubric_sensitivity.json", dict(
        pair=D02, locked_grade=labels[D02]["relevance_grade"], alternate_grade=0,
        reason="Sacromonte is explicitly east of the requested Albayzín district",
        original_pool=metrics, strict_wrong_destination=strict_metrics))
    show = {c["chunk_id"]: c for c in chunks}
    root = {}
    for intent in ("D02", "D03", "D08"):
        root[intent] = {}
        for row in ranks:
            if row["intent"] == intent and row["language"] == "he":
                root[intent][row["policy"]] = [
                    dict(rank=i, title=show[h["chunk"]]["article"]["title"],
                         entity=show[h["chunk"]]["listing_name"], signal=h["geographic_signal"],
                         evidence_id=h["evidence"], excerpt=show[h["chunk"]]["chunk_text"][:220],
                         grade=labels.get((intent, h["evidence"]), {}).get("relevance_grade"),
                         geography=labels.get((intent, h["evidence"]), {}).get("geography"))
                    for i, h in enumerate(row["hits"], 1)]
    save_json(OUT / "failure_cases.json", root)
    save_json(OUT / "judgment_coverage.json", dict(
        original=len(original), additional=len(labels)-len(original), total=len(labels),
        missing=sorted({(r["intent"], h["evidence"]) for r in ranks for h in r["hits"]} - labels.keys()),
        supplemental_review_sha256=digest(supplement) if supplement.exists() else None))
    save_json(OUT / "normalization_oracle.json", dict(
        scope="same 12 intents, paired English text and cached vectors only",
        policies={k:v for k,v in metrics.items() if "_english/" in k or "_fusion/" in k},
        translation_notes=read(review.REVIEW / "translation_observations.json")))
    save_json(OUT / "resources.json", dict(ranking_elapsed_seconds=receipt["elapsed_seconds"],
        scorer_peak_working_set_bytes=peak_bytes(), available_ram_bytes=windows_memory(),
        reuse_queries=36, new_embeddings=0, provider_requests=0,
        timing_note="Country baseline uses saved search timings. Alternatives are fresh controlled local measurements."))
    if protected_hashes() != receipt["accepted_hashes"]:
        raise ValueError("Accepted artifact changed during scoring")
    save_json(OUT / "progress.json", receipt | dict(status="scored",
        output_hashes={p.name:digest(p) for p in OUT.iterdir() if p.is_file() and p.name != "progress.json"}))


if __name__ == "__main__":
    main()
