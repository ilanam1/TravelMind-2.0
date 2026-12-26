"""Offline Stage 4C verification, technical benchmark and development retrieval."""

import argparse
from collections import Counter, defaultdict
import cProfile
import csv
from dataclasses import asdict
from pathlib import Path
from pstats import Stats
from random import Random
from statistics import median
import tempfile
from time import perf_counter

import numpy as np

from evaluation.batch_embedding import planner
from evaluation.chunking_readiness.embedding_r3 import destination_fix as prior, inputs, ranking, review
from evaluation.corpus_full.__main__ import peak_bytes
from evaluation.corpus_pilot.geographic_context import title_key
from evaluation.corpus_pilot.source import save_json
from .dense import stamp
from .geography import Context
from .retrieval import (CONFIG, DATABASE_PIN, LEXICAL_PIN, Hybrid, Query, catalog_signals, exact,
                        index, lexical, preflight, require)

HERE = Path(__file__).resolve().parent
OUT = HERE / "artifacts_v1"
BASELINE = ("D01", "D04", "D08")  # Prespecified tri-language paired subset for nine global scans.
TECHNICAL = (("selective_settlement", "settlement", "2656173", "D01", "en"),
             ("larger_settlement", "settlement", "2643743", "D04", "ru"),
             ("tourism_area", "region", "10972", "D01", "en"),
             ("broad_country", "country", "GB", "D01", "en"))
# Explicit benchmark city names from paired English wording, never evidence or answer keys.
ORACLE = dict(zip((f"D{i:02}" for i in range(1, 13)),
                  ("Bath", "Granada", "Dubrovnik", "Bruges", "Hiroshima", "Salzburg",
                   "Tromsø", "Vancouver", "Bath", "Dubrovnik", "Bruges", "Vancouver"), strict=True))


def development_inputs():
    text = inputs.development()
    require(set(text) == {(i, l) for i in review.INTENTS for l in ("en", "he", "ru")},
            "Development input is not the frozen 36-variant set")
    receipt = index.read(prior.RESULTS / f"{prior.PROFILE}-vectors.json")
    require(receipt["model_fingerprint"] == exact.MODEL, "Cached query model differs")
    root = prior.RESULTS / "vectors" / exact.MODEL
    vectors, keys, verified = {}, {}, {}
    for row in receipt["development_queries"]:
        pair = row["intent"], row["language"]
        require(pair in text and pair not in vectors and
                row["key"] == prior.input_key(exact.MODEL, "query", text[pair]), "Cached query admission failed")
        shard, offset = row["location"]
        path = root / shard / "vectors.npy"
        if shard not in verified:
            pin = index.read(path.with_name("receipt.json"))
            require(pin["model"] == exact.MODEL and index.digest(path) == pin["sha256"],
                    "Cached query shard differs")
            verified[shard] = pin
        require(verified[shard]["keys"][offset] == row["key"], "Cached query vector offset differs")
        vectors[pair] = np.load(path, mmap_mode="r", allow_pickle=False)[offset].copy()
        keys[pair] = row["key"]
    require(vectors.keys() == text.keys(), "Cached development membership differs")
    queries = {pair: Query(value, pair[1], keys[pair], text[(pair[0], "en")], "oracle_paired_english")
               for pair, value in text.items()}
    return queries, vectors


def prepared(adapter, vector):
    before = adapter.active.times.copy()
    profiler = cProfile.Profile()
    profiler.enable()
    hits, count = adapter.active.search(vector, exact.MODEL, 40)
    profiler.disable()
    stats = Stats(profiler)
    dot = sum(value[3] for (path, _, name), value in stats.stats.items()
              if name == "einsum" and path.endswith("einsumfunc.py"))
    merge = sum(value[3] for (path, _, name), value in stats.stats.items()
                if (name == "top" and path.endswith("ranking.py")) or
                (name == "partition" and path.endswith("fromnumeric.py")))
    return hits, count, dict(profiled_scan_seconds=stats.total_tt, einsum_seconds=dot,
                            top_k_seconds=merge, read_phases=dict(adapter.active.times - before))


def benchmark(hybrid, queries, vectors, init):
    result = []
    ram = exact.windows_memory()
    for name, scope, identifier, intent, language in TECHNICAL:
        pair = intent, language
        target = hybrid.geography.by_id(scope, identifier, "evaluation_oracle")
        context = Context(scope, "evaluation_oracle", (target,))
        start = perf_counter()
        hybrid.scope(context)
        setup = perf_counter() - start
        phases = dict(hybrid.active.times)
        start = perf_counter()
        baseline, base_count = hybrid.adapter.dense_hits(vectors[pair], exact.MODEL, k=40)
        original = perf_counter() - start
        current, scored, profile = prepared(hybrid, vectors[pair])
        difference = max((abs(a.score - b.score) for a, b in zip(baseline, current, strict=True)), default=0)
        require(baseline == current and base_count["vectors_scored"] == scored,
                "Prepared exact ranking differs from Stage 4B for the same scope")
        observations = []
        for _ in range(2):
            measurement = hybrid.retrieve(queries[pair], vectors[pair])
            observations.append(measurement["timings"] | {"returned": measurement["coverage"]["returned"]})
        result.append(dict(probe=name, context=asdict(context), query=list(pair), scope_seconds=setup,
            packed=hybrid.active.packed is not None, mapping_and_reads=phases, profile=profile,
            stage_4b_seconds=original, equivalent=True, maximum_score_delta=difference,
            scope_counts=hybrid.counts | {"vectors_scored": scored}, warmed=observations))
    summary = dict(init_seconds=init, runs=result, initial_available_ram_bytes=ram,
        available_ram_at_finish_bytes=exact.windows_memory(), peak_process_bytes=peak_bytes(),
        lexical_reference=index.read(index.OUT / "benchmark.json")["scoped_dense"],
        mapping_driver="drive from the allowed table and use occurrence chunk-ID index",
        sampling_note="Two warmed observations per scope. Stage 4B method measured once on the same allowed set.")
    save_json(OUT / "technical_benchmark.json", summary)
    return summary


def oracle(hybrid, intent, english):
    name = ORACLE[intent]
    require(name.casefold() in english.casefold(), "Oracle name absent from supplied English question")
    targets = hybrid.geography._targets(hybrid.adapter.db.execute(
        "select * from geo where title_key=?", [title_key(name)]), "settlement", "evaluation_oracle")
    require(len(targets) == 1, "Explicit oracle city is not unique in accepted source")
    return Context("settlement", "evaluation_oracle", tuple(targets))


def evidence_rows(result, intent, queries, union):
    rows = []
    for row in result:
        chunk = row["chunk"]
        article = chunk["article"]
        evidence_id = ranking.evidence_id(chunk)
        exact_evidence = dict(intent_id=intent,
            **{f"query_{lang}": queries[intent, lang].original for lang in ("en", "he", "ru")},
            evidence_id=evidence_id, passage=chunk["chunk_text"], source_title=article["title"],
            revision=article["revision"], source_url=article["source_url"])
        pair = review.key(exact_evidence)
        require(pair not in union or union[pair] == exact_evidence,
                "An exact evidence key has conflicting text or source provenance")
        union[pair] = exact_evidence
        channels = row["candidates"]
        rows.append(dict(evidence_id=evidence_id, chunk_id=chunk["chunk_id"],
            catalog_id=chunk["catalog_id"], fusion_score=row["fusion_score"],
            passage_location=row["passage_location"],
            article_geography=chunk["geography"], channels=[asdict(c) for c in channels]))
    return rows


def rankings_for_development(hybrid, queries, vectors):
    rows, union, contexts = [], {}, {}
    for intent in sorted(review.INTENTS):
        context = oracle(hybrid, intent, queries[intent, "en"].original)
        contexts[intent] = asdict(context)
        start = perf_counter()
        hybrid.scope(context)
        scoped_setup = perf_counter() - start
        for language in ("en", "he", "ru"):
            pair = intent, language
            channels, times, scored = hybrid.channels(queries[pair], vectors[pair])
            for policy, names in (("scoped_dense", ("dense",)), ("scoped_lexical", ("lexical",)),
                                  ("scoped_hybrid", ("lexical", "dense"))):
                evidence, cost = hybrid.results({name: channels[name] for name in names})
                local = {k: v for k, v in times.items()
                         if k in names or (k == "occurrence_expansion" and "dense" in names)}
                local.update(cost)
                rows.append(dict(intent=intent, language=language, policy=policy, context=context.scope,
                    scope_seconds=scoped_setup, coverage=hybrid.counts | {
                        "vectors_scored": scored if "dense" in names else 0,
                        "channel_hits": {n: len(channels[n]) for n in names}}, timings=local,
                    local_seconds=sum(local.values()), hits=evidence_rows(evidence, intent, queries, union)))
        if intent in BASELINE:
            hybrid.scope(Context("global", "explicit_query"))
            for language in ("en", "he", "ru"):
                pair = intent, language
                run = hybrid.retrieve(queries[pair], vectors[pair], mode="dense")
                rows.append(dict(intent=intent, language=language, policy="unfiltered_dense", context="global",
                    scope_seconds=0, coverage=run["coverage"], timings=run["timings"],
                    local_seconds=run["timings"]["total_seconds"],
                    hits=evidence_rows(run["evidence"], intent, queries, union)))
        print(f"Development {intent} complete", flush=True)
    return rows, union, contexts


def frozen_labels():
    lookup, _, _, _ = review.load()
    lock = index.read(review.REVIEW / "ai_review_progress.json")
    require(lock["status"] == "locked" and lock["ai_completed_sha256"] ==
            index.digest(review.REVIEW / "ai_completed.jsonl"), "Prior development judgment lock differs")
    ai = review.import_labels(review.REVIEW / "ai_completed.jsonl", "ai", lookup)
    human = review.import_labels(review.REVIEW / "human_completed.csv", "human", lookup)
    new = {review.key(r): r for r in index.read(prior.OUT / "unjudged_review.json")}
    supplement = prior.OUT / "additional_ai_judgments.jsonl"
    require(index.digest(supplement) ==
            index.read(prior.OUT / "judgment_coverage.json")["supplemental_review_sha256"],
            "Supplemental development judgments differ")
    extra = review.import_labels(supplement, "ai", new)
    require(not set(ai) & set(extra), "Frozen AI label overlap")
    return lookup | new, ai | extra, human


def score(rows, registered, labels):
    pool = defaultdict(set)
    for intent, evidence in registered:
        pool[intent].add(evidence)
    output = []
    local = {f"D{i:02}" for i in range(1, 9)}
    for row in rows:
        intent = row["intent"]
        hits = [h["evidence_id"] for h in row["hits"]]
        expected = "local" if intent in local else "current_verification" if intent in {"D09", "D10"} else "bounded_absence"
        measured = review.measure(intent, hits, labels, pool[intent], expected, 10)
        if intent not in local:
            measured.update(precision=None, recall=None, rr=None, ndcg=None, complete_evidence_support=None)
        known = [labels[intent, e] for e in set(hits) if (intent, e) in labels and
                 labels[intent, e]["judgment_status"] == "judged"]
        output.append(dict(intent=intent, language=row["language"], policy=row["policy"],
            applicability=expected, evidence_geography=Counter(r["geography"] for r in known),
            policy_evidence_types=Counter(h["channels"][0]["geographic_evidence_type"] for h in row["hits"]),
            independent_passage_geography=Counter(h["passage_location"] for h in row["hits"]),
            local_seconds=row["local_seconds"], **measured))
    return output


def summary(rows):
    groups = defaultdict(list)
    for row in rows:
        for language in ("all", row["language"]):
            groups[row["policy"], language, "all_executed"].append(row)
            if row["intent"] in BASELINE:
                groups[row["policy"], language, "paired_global_subset"].append(row)
    output = []
    for (policy, language, cohort), data in sorted(groups.items()):
        count = len(data)
        values = dict(policy=policy, language=language, cohort=cohort, query_count=count,
            returned=sum(r["returned"] for r in data), judged=sum(r["judged"] for r in data),
            full_top_k=sum(r["returned"] == r["judged"] for r in data),
            empty=sum(not r["returned"] for r in data), undersized=sum(r["returned"] < 10 for r in data),
            median_local_seconds=median(r["local_seconds"] for r in data),
            evidence_geography=dict(sum((Counter(r["evidence_geography"]) for r in data), Counter())),
            metadata_geography=dict(sum((Counter(r["policy_evidence_types"]) for r in data), Counter())),
            passage_geography=dict(sum((Counter(r["independent_passage_geography"]) for r in data), Counter())))
        for field in ("precision", "recall", "rr", "ndcg", "complete_evidence_support"):
            known = [r[field] for r in data if r[field] is not None]
            target_count = sum(r["applicability"] == "local" for r in data)
            values[field] = dict(value=sum(known) / len(known) if known and len(known) == target_count else None,
                                 valid_lists=len(known), applicable_lists=target_count)
        complete = all(r["returned"] == r["judged"] for r in data)
        applicable = sum(r["geography_applicable"] for r in data)
        wrong = sum(r["geography_incompatible"] for r in data)
        values["geographic_mismatch"] = dict(value=wrong / applicable if complete and applicable else None,
            scored_applicable=applicable, scored_incompatible=wrong)
        output.append(values)
    return output


def review_packet(union, ai):
    rows = [row for pair, row in sorted(union.items()) if pair not in ai or ai[pair]["judgment_status"] != "judged"]
    Random(42026).shuffle(rows)
    path = OUT / "candidate_union_review.csv"
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8-sig", newline="", dir=OUT, delete=False) as file:
        writer = csv.DictWriter(file, fieldnames=[*review.EVIDENCE, *review.BLANK])
        writer.writeheader()
        writer.writerows(row | dict.fromkeys(review.BLANK, "") for row in rows)
    Path(file.name).replace(path)
    return len(rows)


def paired_english_diagnostic(rows):
    index_by_query = {(r["policy"], r["intent"], r["language"]): r for r in rows}
    result = []
    for policy in ("scoped_lexical", "scoped_dense", "scoped_hybrid"):
        for intent in sorted(review.INTENTS):
            english = {h["evidence_id"] for h in index_by_query[policy, intent, "en"]["hits"]}
            for lang in ("he", "ru"):
                original = {h["evidence_id"] for h in index_by_query[policy, intent, lang]["hits"]}
                result.append(dict(policy=policy, intent=intent, language=lang, paired_english_count=len(english),
                    original_count=len(original), shared_evidence=len(english & original)))
    return dict(method="Compare against the identical intent's existing English run as an oracle variant",
                interpretation="Evidence overlap and counts only. Paired variants share an intent. No automatic translation.",
                comparisons=result)


def development(hybrid, queries, vectors):
    start = perf_counter()
    available = exact.windows_memory()
    rows, union, contexts = rankings_for_development(hybrid, queries, vectors)
    save_json(OUT / "development_rankings.json", rows)
    save_json(OUT / "development_oracle_contexts.json", contexts)
    save_json(OUT / "paired_english_diagnostic.json", paired_english_diagnostic(rows))
    lookup, ai, human = frozen_labels()
    for pair in union.keys() & lookup.keys():
        require(review.evidence_hash(union[pair]) == review.evidence_hash(lookup[pair]),
                "A matching development evidence ID differs from the locked evidence")
    pool = lookup | union
    ai_detail, human_detail = score(rows, pool, ai), score(rows, pool, human)
    extra = review_packet(union, ai)
    ids = {h["catalog_id"] for row in rows for h in row["hits"] if h["catalog_id"]}
    catalog = catalog_signals(ids)
    save_json(OUT / "catalog_diagnostics.json", catalog)
    summary_data = dict(queries=36, intents=12, global_reference_variants=9,
        new_query_embeddings=0, development_oracle="named destination from paired English query",
        union_pairs=len(union), prior_ai_pairs=len(ai), prior_human_pairs=len(human), new_pairs_for_review=extra,
        returned_catalog_ids=len(ids), resolved_catalog_ids=len(catalog),
        available_ram_at_start_bytes=available, available_ram_at_finish_bytes=exact.windows_memory(),
        peak_process_bytes=peak_bytes(), elapsed_seconds=perf_counter() - start,
        ai=dict(summary=summary(ai_detail), per_query=ai_detail),
        human=dict(summary=summary(human_detail), per_query=human_detail))
    save_json(OUT / "development_metrics.json", summary_data)
    return summary_data


def preservation(catalog, original_stamps):
    inv, pins = planner.verify_inputs()
    require(all(stamp(path) == value for path, value in original_stamps.items()),
            "Accepted file changed during hybrid retrieval")
    require((inv["chunk_occurrences"], inv["unique_inputs"]) == (664983, 661712) and
            index.verify()["database_sha256"] == DATABASE_PIN, "Accepted inventory differs")
    accepted = index.read(index.OUT / "preservation.json")
    require(accepted["full_closeout_pins"] == pins and index.digest(Path(exact.__file__)) ==
            accepted["accepted_exact_code_sha256"], "Accepted chunk closeout or exact baseline changed")
    save_json(OUT / "preservation.json", dict(status="verified", lexical_completion_sha256=LEXICAL_PIN,
        lexical_database_sha256=DATABASE_PIN, exact_completion_sha256=index.ACCEPTED,
        model_fingerprint=exact.MODEL, accepted_history_files=accepted["accepted_evaluation_files"],
        protected=accepted["accepted_production_files"], chunk_closeout_pins=pins,
        embedding_ledger_sha256=accepted["embedding_execution_ledger_sha256"],
        catalog_sha256={p.name: v for p, v in catalog.items()}, provider_calls=0,
        files={p.name: index.digest(p) for p in OUT.iterdir() if p.is_file() and p.name != "preservation.json"}))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("verify", "benchmark", "development", "all"))
    command = parser.parse_args().command
    catalog = preflight()
    OUT.mkdir(exist_ok=True)
    code = {p.name: index.digest(p) for p in HERE.glob("*.py")}
    if command == "verify" and (OUT / "preservation.json").exists():
        receipt = index.read(OUT / "preservation.json")
        require(all(index.digest(OUT / name) == pin for name, pin in receipt["files"].items()) and
                ("configuration.json" not in receipt["files"] or
                 index.read(OUT / "configuration.json")["code_sha256"] == code),
                "Hybrid run output or executable code differs")
    start = perf_counter()
    with exact.Store() as reader, lexical.Retrieval(reader) as adapter:
        paths = [*catalog, Path(reader.seal["ledger"]), Path(reader.seal["geographic_inventory"]),
                 exact.OUT / "lookup.sqlite", exact.OUT / "completion.json",
                 index.OUT / "completion.json", index.OUT / "lexical.sqlite"]
        before = {path: stamp(path) for path in paths}
        hybrid = Hybrid(adapter)
        init = perf_counter() - start
        if command != "verify":
            save_json(OUT / "configuration.json", CONFIG | dict(lexical_completion_sha256=LEXICAL_PIN,
                exact_completion_sha256=index.ACCEPTED, development_oracle=ORACLE, global_subset=BASELINE,
                context_version="travelmind.retrieval-context/1", layers={
                    "settlement": "direct identity and accepted district parent",
                    "region": "conflict-free resolved tourism hierarchy",
                    "country": "corroborated country or accepted settlement country",
                    "district_fallback": "explicit opt-in with no eligible district page occurrences",
                    "unresolved_or_ambiguous": "empty", "global": "explicitly destination-independent"},
                code_sha256=code))
            queries, vectors = development_inputs()
            if command in ("benchmark", "all"):
                measurement = benchmark(hybrid, queries, vectors, init)
                print(f"Verified {len(measurement['runs'])} scoped exact rankings", flush=True)
            if command in ("development", "all"):
                data = development(hybrid, queries, vectors)
                print(f"{data['queries']} variants, {data['new_pairs_for_review']} pairs to review", flush=True)
        preservation(catalog, before)
    print(f"Verified pins and wrote receipts in {OUT}")


if __name__ == "__main__":
    main()
