"""Run the three approved profiles against a frozen 40-parent compatibility set."""
from collections import Counter, defaultdict
from hashlib import sha256
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

from evaluation.chunking_pilot import core, run, sample
from evaluation.corpus_full.pipeline import verify_files
from evaluation.corpus_pilot.source import digest, save_json
from .tokenizer import ASSET_URL, OpenAITokenCounter

HERE = Path(__file__).resolve().parent
OUT = HERE / "r2"
PROFILES = ("structure-384-0--body_only", "structure-384-24--body_only",
            "structure-384-0--literal_header")
REVIEW_FRAGMENTS = frozenset({
    "wvprep1/enwikivoyage/19228/5408445/11",
    "wvprep1/enwikivoyage/7921/5400320/5",
    "wvprep1/enwikivoyage/29686/4816265/22",
})


def select(records, header_outcomes):
    suitable = sorted((r for r in records if r["eligibility"] == "index_eligible"
                       and r["id"] not in REVIEW_FRAGMENTS),
                      key=lambda r: core.hash_text("r2/compat/1/" + r["id"]))
    selected = {}
    quotas = {
        "narrative": ("typical_narrative", "maximum_narrative", "multilingual",
                      "geographic_ambiguity", "freshness"),
        "listing": ("short_listing", "maximum_listing", "multilingual", "freshness"),
    }
    for family, strata in quotas.items():
        group = [r for r in suitable if r["family"] == family]
        for stratum in (*strata, "header_boundary"):
            options = [
                r for r in group if r["id"] not in selected and (
                    r["id"] in header_outcomes if stratum == "header_boundary"
                    else stratum in r["strata"])
            ]
            if stratum.startswith("maximum"):
                options.sort(key=lambda r: -r["characters"])
            for r in options[:2]:
                selected[r["id"]] = r | {"r2_selection": stratum}
        reserved = sum(r["family"] == family for r in selected.values())
        for r in [r for r in group if r["id"] not in selected][:20 - reserved]:
            selected[r["id"]] = r | {"r2_selection": "seeded_fill"}
    return sorted(selected.values(), key=lambda r: (r["part"], r["id"]))


def pilot_receipts():
    old = sample.read(run.OUT / "effective_config.json")
    state = sample.read(run.OUT / "progress.json")
    receipt = sample.read(run.REPO / "verification.json")
    for name, key in (("effective_config", "effective_config_sha256"),
                      ("sample", "sample_sha256"), ("progress", "results_progress_sha256")):
        sample.require(digest(run.OUT / f"{name}.json") == receipt[key], "Prior pilot changed")
    verify_files(run.OUT, state["outputs"])
    return old, state


def partition_receipt(part, manifest, run_hash):
    from evaluation.corpus_full.pipeline import validate_partition

    folder = run.SOURCE / f"partition-{part:04d}"
    sample.require(digest(folder / "checkpoint.json") == manifest["partitions"][folder.name],
                   "Source partition checkpoint changed")
    return validate_partition(folder, run_hash, manifest["inventory_sha256"], part)


def main():
    old, state = pilot_receipts()
    OUT.mkdir(exist_ok=True)
    counter = OpenAITokenCounter(HERE / "cl100k_base.tiktoken")
    records = sample.read(run.OUT / "sample.json")["records"]
    prior = defaultdict(dict)
    for profile in PROFILES:
        for folder in sorted((run.OUT / profile).glob("partition-*")):
            for row in sample.read(folder / "outcomes.json"):
                prior[profile][row["id"]] = row
    headers = {key for key, row in prior[PROFILES[-1]].items() if any(
        "input_cap" in c["prefix_omissions"] or c["input_tokens"] >= 376
        for c in row["chunks"])}
    frozen = dict(schema="travelmind.compatibility-sample/1", snapshot=sample.SNAPSHOT,
                  previous_sample_sha256=old["sample_sha256"], records=select(records, headers))
    sample.require(len(frozen["records"]) == 40, "Expected 40 parents")
    freeze_path = OUT / "compatibility_sample.json"
    if freeze_path.exists():
        sample.require(sample.read(freeze_path) == frozen, "Frozen compatibility sample changed")
    else:
        save_json(freeze_path, frozen)

    manifest = sample.read(run.SOURCE / "validated_manifest.json")
    verify_files(run.SOURCE, old["source"])
    sample.require(old["inventory"] == manifest["inventory_sha256"], "Inventory mismatch")
    configs = {cfg["id"]: cfg | {
        "tokenizer": run.string_hashes(counter.identity),
        "input_format": "final assembled string, no document role marker",
        "adapter_code_sha256": digest(HERE / "tokenizer.py")}
        for cfg in old["configurations"] if cfg["id"] in PROFILES}
    save_json(OUT / "compatibility_config.json", dict(
        sample_sha256=digest(freeze_path), tokenizer_asset_source=ASSET_URL,
        tokenizer_options=counter.options, configurations=configs,
        prior_run_sha256=state["config_sha256"], source=old["source"]))
    by_part = defaultdict(list)
    for item in frozen["records"]:
        by_part[item["part"]].append(item)
    metrics = {}
    for profile, cfg in configs.items():
        chunks, comparisons, outcomes = [], [], []
        for part, items in by_part.items():
            check = partition_receipt(part, manifest, old["source"]["run.json"])
            source_hash = check["outputs"]["documents.parquet"]
            folder = run.OUT / profile / f"partition-{part:04d}"
            old_key = sha256(core.canonical([state["config_sha256"], profile, part, source_hash])).hexdigest()
            run.published(folder, old_key)
            serialized = defaultdict(list)
            for chunk in pq.read_table(folder / "chunks.parquet", filters=[
                ("parent_occurrence_id", "in", [item["id"] for item in items])
            ]).to_pylist():
                serialized[chunk["parent_occurrence_id"]].append(chunk)
            rows = sample.load_partition(run.SOURCE, part, items)
            for item in items:
                row, decision = rows[item["id"]]
                output, outcome = run.emit(item, row, decision, counter, cfg, source_hash, old["inventory"])
                sample.require(outcome["status"] == "emitted", f"Compatibility exception: {outcome}")
                historical = prior[profile][row["id"]]["chunks"]
                old_spans = {(r["start"], r["end"]) for r in historical}
                new_spans = {(r["start"], r["end"]) for r in outcome["chunks"]}
                prior_chunks = serialized[row["id"]]
                sample.require({c["chunk_id"] for c in prior_chunks} == {m["id"] for m in historical},
                               "Historical serialized chunks and outcomes differ")
                body_fit = sum(counter.count(c["chunk_text"]) <= cfg["input_cap"] for c in prior_chunks)
                input_fit = sum(counter.count(c["model_facing_text"]) <= cfg["input_cap"] for c in prior_chunks)
                sample.require(not {c["chunk_id"] for c in output} & {m["id"] for m in historical},
                               "IDs must change for the candidate tokenizer")
                comparisons.append(dict(id=row["id"], changed_boundaries=old_spans != new_spans,
                                        prior_spans=len(old_spans), prior_body_spans_fit=body_fit,
                                        prior_assembled_inputs_fit=input_fit,
                                        prior_assembled_candidate_tokens=sum(
                                            counter.count(c["model_facing_text"]) for c in prior_chunks),
                                        reused_spans=len(old_spans & new_spans),
                                        prior_input_tokens=sum(r["input_tokens"] for r in historical),
                                        candidate_input_tokens=sum(c["input_token_count"] for c in output)))
                chunks.extend(output)
                outcomes.append(outcome)
        path = OUT / f"{profile}.parquet"
        staging = path.with_suffix(".tmp")
        pq.write_table(pa.Table.from_pylist(chunks, schema=core.SCHEMA), staging, compression="zstd")
        sample.require(pq.read_table(staging).to_pylist() == chunks, "Chunk round-trip changed records")
        staging.replace(path)
        save_json(OUT / f"{profile}.json", dict(comparisons=comparisons, outcomes=outcomes))
        metrics[profile] = run.metrics(outcomes) | {
            "prior_chunks": sum(r["prior_spans"] for r in comparisons),
            "prior_body_spans_fit": sum(r["prior_body_spans_fit"] for r in comparisons),
            "prior_assembled_inputs_fit": sum(r["prior_assembled_inputs_fit"] for r in comparisons),
            "prior_assembled_candidate_tokens": sum(r["prior_assembled_candidate_tokens"] for r in comparisons),
            "reused_spans": sum(r["reused_spans"] for r in comparisons),
            "changed_boundary_parents": sum(r["changed_boundaries"] for r in comparisons),
            "prior_input_tokens": sum(r["prior_input_tokens"] for r in comparisons),
            "source_coverage_failures": 0, "provenance_failures": 0, "budget_violations": 0,
            "config_sha256": sha256(core.canonical(cfg)).hexdigest(),
            "output_sha256": digest(path),
        }
    save_json(OUT / "compatibility_metrics.json", metrics)
    print(dict(parents=len(frozen["records"]), profiles=len(metrics),
               strata=Counter(r["r2_selection"] for r in frozen["records"])))


if __name__ == "__main__":
    main()
