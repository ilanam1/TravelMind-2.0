"""Verify the frozen R2 handoff and print no-inference preflight totals."""
from collections import defaultdict
from hashlib import sha256

from evaluation.chunking_pilot import core, run, sample
from evaluation.corpus_full.closeout import isolation
from evaluation.corpus_full.pipeline import verify_files
from evaluation.corpus_pilot.source import digest, save_json
from .compatibility import HERE, OUT, PROFILES, pilot_receipts
from .tokenizer import OpenAITokenCounter


def component_count(members, anchors):
    """Find article/exact-text components, including indirect bridges via distractors."""
    roots = {}

    def root(key):
        roots.setdefault(key, key)
        while key != roots[key]:
            key = roots[key]
        return key

    for row in members:
        page = ("page", row["page_id"])
        text = ("text", row["exact_group"])
        roots[root(page)] = root(text)
    by_id = {row["id"]: root(("page", row["page_id"])) for row in members}
    splits = defaultdict(set)
    for occurrence, split in anchors:
        splits[by_id[occurrence]].add(split)
    sample.require(all(len(x) == 1 for x in splits.values()), "Evidence components bridge review splits")
    return len(set(by_id.values())), len(splits)


def main():
    previous, state = pilot_receipts()
    verify_files(run.SOURCE, previous["source"])
    inventory = run.SOURCE / "inventory"
    verify_files(inventory, {"source.sqlite": previous["inventory"]})
    counter = OpenAITokenCounter(HERE / "cl100k_base.tiktoken")
    chunks = sample.read(OUT / "compatibility_config.json")
    pool = sample.read(OUT / "internal/candidate_pool.json")
    key = sample.read(OUT / "internal/evidence_key.json")
    plan = sample.read(OUT / "experiment_plan.json")
    sample.require(pool["snapshot"] == key["snapshot"] == plan["snapshot"] == sample.SNAPSHOT,
                   "Handoff snapshot mismatch")
    sample.require(not plan["hosted"]["billable_execution_authorized"] and
                   not plan["local"]["model_weight_download_authorized"], "Plan unexpectedly authorizes execution")
    sample.require(chunks["sample_sha256"] == digest(OUT / "compatibility_sample.json"), "Sample changed")
    metrics = sample.read(OUT / "compatibility_metrics.json")
    for name in PROFILES:
        sample.require(chunks["configurations"][name]["tokenizer"] == run.string_hashes(counter.identity),
                       "Tokenizer mismatch")
        sample.require(metrics[name]["config_sha256"] ==
                       sha256(core.canonical(chunks["configurations"][name])).hexdigest(),
                       "Configuration fingerprint mismatch")
        verify_files(OUT, {f"{name}.parquet": metrics[name]["output_sha256"]})
    counts = {}
    prompt_split = {}
    for split in ("development", "blind"):
        rows = sample.read(OUT / f"reviewer/{split}_queries.json")
        counts[split] = len(rows)
        for row in rows:
            sample.require(set(row) == {"id", "queries"} and set(row["queries"]) == {"en", "he", "ru"}
                           and row["id"] not in prompt_split, "Reviewer query schema or uniqueness error")
            prompt_split[row["id"]] = split
    sample.require(counts == {"development": 12, "blind": 24}, "Query split changed")
    evidence = [(row["anchor"], prompt_split[row["id"]]) for row in key["intents"]]
    evidence.extend((row["wrong_location_candidate"], prompt_split[row["id"]]) for row in key["intents"]
                    if "wrong_location_candidate" in row)
    components, anchored = component_count(pool["members"], evidence)
    original = sample.read(run.SOURCE / "validated_manifest.json")
    pool_by_part = {}
    for row in pool["members"]:
        match = pool_by_part.setdefault(row["part"], row["document_sha256"])
        sample.require(match == row["document_sha256"], "Inconsistent source fingerprint")
    for part, fingerprint in pool_by_part.items():
        folder = run.SOURCE / f"partition-{part:04d}"
        sample.require(digest(folder / "checkpoint.json") == original["partitions"][folder.name],
                       "Pool source checkpoint changed")
        verify_files(folder, {"documents.parquet": fingerprint})
    previous_partitions = 0
    for cfg in previous["configurations"]:
        seen = set()
        for partition in sorted((run.OUT / cfg["id"]).glob("partition-*")):
            part = int(partition.name.split("-")[-1])
            seen.add(part)
            folder = run.SOURCE / partition.name
            source_checkpoint = sample.read(folder / "checkpoint.json")
            sample.require(digest(folder / "checkpoint.json") == original["partitions"][partition.name],
                           "Prior source checkpoint changed")
            source_hash = source_checkpoint["outputs"]["documents.parquet"]
            input_key = sha256(core.canonical(
                [state["config_sha256"], cfg["id"], part, source_hash])).hexdigest()
            run.published(partition, input_key)
            previous_partitions += 1
        sample.require(seen == set(state["completed"]), "Prior checkpoint coverage differs")
    fact = isolation()
    facts = dict(status="verified_offline", prompt_counts=counts, query_variants=3 * len(prompt_split),
                 pool_parents=len(pool["members"]), pool_components=components,
                 anchored_components=anchored, source_inventory_hash_verified=True,
                 pool_source_document_files_verified=len(pool_by_part), prior_pilot_checkpoints_verified=previous_partitions,
                 **fact)
    progress_path = OUT / "progress.json"
    files = {
        p.relative_to(OUT).as_posix(): digest(p)
        for p in OUT.rglob("*") if p.is_file() and p != progress_path
    }
    progress = dict(schema="travelmind.embedding-readiness-progress/1", snapshot=sample.SNAPSHOT,
                    completed=facts, artifacts=files,
                    pending=["owner fragment disposition", "human relevance review",
                             "hosted budget and transfer approval", "local model trial approval",
                             "embedding and retrieval experiments"])
    if progress_path.exists():
        sample.require(sample.read(progress_path) == progress, "Frozen R2 handoff differs")
    else:
        save_json(progress_path, progress)
    print(facts)


if __name__ == "__main__":
    main()
