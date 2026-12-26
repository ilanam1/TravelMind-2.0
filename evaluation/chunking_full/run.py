"""Sequential offline chunk preparation from the accepted Wikivoyage corpus."""

import argparse
from collections import Counter
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from time import perf_counter

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq

from evaluation.chunking_pilot import core, run as pilot, sample
from evaluation.chunking_readiness.embedding_r3 import blind_context_v2 as frozen
from evaluation.chunking_readiness.embedding_r3.adapters import HostedCounter
from evaluation.chunking_readiness.embedding_r3.storage import execution_lock
from evaluation.corpus_full.inventory import partition
from evaluation.corpus_pilot.source import ROOT, digest, save_json

SOURCE = pilot.SOURCE
GIB = 1024 ** 3
BATCH = 128
TRIAL = tuple(range(0, 64, 8))
ELIGIBLE = 643_672
TOTAL = 1_106_046
OUTCOMES = pa.schema([
    ("id", pa.string()), ("page_id", pa.string()), ("revision", pa.string()),
    ("family", pa.string()), ("eligibility", pa.string()), ("status", pa.string()),
    ("reason", pa.string()), ("characters", pa.int32()), ("chunks", pa.int32()),
    ("prepared_sha256", pa.string()),
])
SCHEMAS = {"chunks.parquet": core.SCHEMA, "outcomes.parquet": OUTCOMES}
require = sample.require


def pin(path, data):
    if path.exists():
        require(sample.read(path) == data, f"Run fingerprint differs: {path.name}")
    else:
        save_json(path, data)


def history():
    """Fingerprint evaluation bytes without loading rankings, labels or vector contents."""
    b = frozen.base
    final = sample.read(frozen.OUT / "final_evaluation/integrity_receipt.json")
    candidate, _ = frozen.approved(frozen.OUT / "owner_approval_lock_fix.json")
    require(digest(b.LEDGER) == final["ledger_sha256"] and
            all(digest(frozen.STATE / n) == h for n, h in final["frozen_execution"].items()),
            "Accepted blind results or provider ledger differ")
    paths = [p for p in b.HERE.rglob("*") if p.is_file() and "__pycache__" not in p.parts
             and p.suffix in {".json", ".jsonl", ".parquet", ".npy", ".csv", ".sqlite"}]
    paths.extend([b.SEALED, b.SEALED_KEY, b.R2 / "reviewer/development_queries.json"])
    return candidate, {p.relative_to(ROOT).as_posix(): digest(p) for p in sorted(set(paths))}


def inputs(source, out, scope):
    candidate, evaluation = history()
    pin(out / "evaluation_fingerprints.json", evaluation)
    source_pin = sample.source_receipt(source)
    manifest = sample.read(source / "validated_manifest.json")
    require(sum(manifest["eligibility"].values()) == TOTAL and
            sum(p["rows"]["documents.parquet"] for p in source_pin["partitions"].values()) == TOTAL,
            "Source occurrence counts differ")
    disposition = next(ROOT / name for name in candidate["artifact_sha256"] if name.endswith("/fragment_disposition_v2.json"))
    artifact = sample.read(disposition)
    holds = {r["occurrence_id"]: r for r in artifact["occurrences"]}
    require(artifact["effective"] is True and artifact["approval"] == "approved"
            and artifact["snapshot"] == sample.SNAPSHOT and not artifact["upstream_eligibility_changed"]
            and len(holds) == 3 and set(holds) == set(artifact["authorization"]["holds"]),
            "Accepted fragment disposition differs")
    parts = sorted(set(TRIAL) | {r["partition"] for r in holds.values()}) if scope == "trial" else list(range(64))
    pins = source_pin | {"partitions": {str(k): v for k, v in source_pin["partitions"].items()},
                        "eligibility": manifest["eligibility"], "total_occurrences": TOTAL,
                        "effective_eligible": ELIGIBLE-len(holds)}
    pin(out / "source_fingerprints.json", pins)
    cfg = candidate["chunk_config"]
    counter = HostedCounter(frozen.base.READINESS / "cl100k_base.tiktoken")
    require((cfg["schema"], cfg["source"], cfg["input_cap"], cfg["narrative_overlap_max"],
             cfg["long_listing_overlap_max"], cfg["variant"]) ==
            ("travelmind.chunk/1", sample.SNAPSHOT, 384, 0, 0, "literal_header") and
            cfg["core_sha256"] == digest(Path(core.__file__)) and
            sha256(core.canonical(cfg)).hexdigest() == candidate["chunk_config_fingerprint"] and
            candidate["model"]["name"] == "text-embedding-3-small" and candidate["model"]["dimensions"] == 1536
            and pilot.string_hashes(counter.identity) == candidate["model"]["tokenizer"],
            "Frozen chunk policy or tokenizer differs")
    config = dict(version="travelmind.chunk-build/1", source=str(source), destination=str(out), scope=scope,
                  workers=1, batch_rows=BATCH, partitions=parts, policy=cfg, model=candidate["model"],
                  source_fingerprints_sha256=digest(out / "source_fingerprints.json"),
                  holds_sha256=digest(disposition), runner_sha256=digest(Path(__file__)),
                  sampling="SHA256(id) first eight bytes mod 101 on partitions 0,8,...56; all three holds")
    return config, pins, holds, counter, evaluation


def resources(out, scope, *, enforce=True):
    ram = pilot.resource(pilot.windows_memory)
    disk = shutil.disk_usage(out).free
    floors = (GIB, 8 * GIB) if scope == "full" else (GIB // 2, GIB)
    if enforce:
        require(ram is not None and ram >= floors[0] and disk >= floors[1], "Available RAM or free disk below run floor")
    return dict(available_ram_bytes=ram, free_disk_bytes=disk, minimum_ram_bytes=floors[0],
                minimum_disk_bytes=floors[1], process_peak_bytes=pilot.resource(pilot.peak_bytes))


def records(path):
    for batch in pq.ParquetFile(path).iter_batches(batch_size=BATCH, use_threads=False):
        yield from batch.to_pylist()


def selected(identifier, part, scope, holds):
    return (scope == "full" or identifier in holds or
            (part in TRIAL and int.from_bytes(sha256(identifier.encode()).digest()[:8], "big") % 101 == 0))


def parents(folder, part, scope, holds):
    pages = {p["page_id"]: p for p in records(folder / "pages.parquet")}
    seen = Counter()
    for row, decision in zip(records(folder / "documents.parquet"), records(folder / "decisions.parquet"), strict=True):
        require(row["id"] == decision["id"] and row["page_id"] in pages and partition(row["page_id"], 64) == part,
                "Source ordering, page or partition differs")
        seen[row["page_id"]] += 1
        if selected(row["id"], part, scope, holds):
            yield sample.admit([row], [decision], [pages[row["page_id"]]], sample.SNAPSHOT)[row["id"]]
    require(all(seen[k] == p["documents"] for k, p in pages.items()), "Page document counts differ")


def prepare_parent(row, decision, part, holds, counter, config, source_hash, inventory):
    ident = row["id"]
    held = holds.get(ident)
    if held:
        require((part, row["text"], row["revision"], row["source_url"], row["raw_sha256"],
                 decision["eligibility"], row["family"]) ==
                (held["partition"], held["prepared_character"], held["revision"], held["pinned_source_url"],
                 held["section_sha256"], "index_eligible", "narrative"), "Held source evidence differs")
        chunks, result = [], {"status": "held", "reason": "approved_exact_fragment_hold", "chunks": []}
    else:
        chunks, result = pilot.emit({"part": part, "split": config["scope"], "strata": []},
                                    row, decision, counter, config["policy"], source_hash, inventory)
    require(result["status"] in {"held", "emitted", "not_admitted"},
            f"Unexpected parent outcome {ident}: {result['status']} ({result['reason']})")
    for chunk in chunks:
        require(chunk["geography"] == {key: decision["geography"][key] for key in chunk["geography"]
                    if key != "evidence_ref"} | {"evidence_ref": f"sqlite:sha256:{inventory}:context:{row['page_id']}"},
                "Chunk geographic fields differ")
    outcome = {k: row[k] for k in ("id", "page_id", "revision", "family")} | {
        "eligibility": decision["eligibility"], "status": result["status"], "reason": result["reason"],
        "characters": len(row["text"]), "chunks": len(chunks), "prepared_sha256": row["exact_group"],
    }
    return chunks, outcome, sum(c["input_tokens"] - c["body_with_specials"] for c in result["chunks"])


def hash_row(checksum, row):
    checksum.update(json.dumps(row, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
                               default=bytes.hex).encode("utf-8") + b"\n")


def checkpoint(folder, key):
    data = sample.read(folder / "checkpoint.json")
    require(data["input_sha256"] == key and set(data["outputs"]) == SCHEMAS.keys() and
            set(p.name for p in folder.iterdir()) == {*SCHEMAS, "checkpoint.json"},
            f"Checkpoint pin or file inventory differs: {folder.name}")
    for name, schema in SCHEMAS.items():
        file = folder / name
        parquet = pq.ParquetFile(file)
        require(digest(file) == data["outputs"][name] and parquet.schema_arrow == schema
                and parquet.metadata.num_rows == data["rows"][name], f"Corrupt partition output: {file}")
    return data


def publish(target, key, rows):
    start = perf_counter()
    with TemporaryDirectory(prefix=".staging-", dir=target.parent) as tmp:
        stage = Path(tmp) / "part"
        stage.mkdir()
        sums = Counter()
        counts = Counter()
        checksums = {name: sha256() for name in SCHEMAS}
        with pq.ParquetWriter(stage / "chunks.parquet", core.SCHEMA, compression="zstd") as cw, \
             pq.ParquetWriter(stage / "outcomes.parquet", OUTCOMES, compression="zstd") as ow:
            pending = {"chunks.parquet": [], "outcomes.parquet": []}
            streams = (("chunks.parquet", cw), ("outcomes.parquet", ow))
            for chunks, outcome, overhead in rows:
                counts[outcome["eligibility"]] += 1
                sums[outcome["status"]] += 1
                sums[f"{outcome['status']}_{outcome['family']}"] += 1
                sums["covered_characters"] += outcome["characters"] if chunks else 0
                sums["header_overhead_tokens"] += overhead
                sums["chunks"] += len(chunks)
                sums["tokens"] += sum(c["input_token_count"] for c in chunks)
                sums["max_input_tokens"] = max(sums["max_input_tokens"], *(c["input_token_count"] for c in chunks), 0)
                pending["chunks.parquet"].extend(chunks)
                pending["outcomes.parquet"].append(outcome)
                for name, writer in streams:
                    if len(pending[name]) >= BATCH:
                        writer.write_table(pa.Table.from_pylist(pending[name], schema=SCHEMAS[name]), row_group_size=BATCH)
                        for row in pending[name]:
                            hash_row(checksums[name], row)
                        pending[name].clear()
            for name, writer in streams:
                if pending[name]:
                    writer.write_table(pa.Table.from_pylist(pending[name], schema=SCHEMAS[name]))
                    for row in pending[name]:
                        hash_row(checksums[name], row)
        for name, checksum in checksums.items():
            actual = sha256()
            for row in records(stage / name):
                hash_row(actual, row)
            require(actual.digest() == checksum.digest(), f"Serialized data differs: {name}")
        data = dict(input_sha256=key, rows={"chunks.parquet": sums["chunks"], "outcomes.parquet": sum(counts.values())},
                    upstream=dict(counts), metrics=dict(sums), seconds=perf_counter()-start,
                    outputs={name: digest(stage / name) for name in SCHEMAS},
                    logical_sha256={name: h.hexdigest() for name, h in checksums.items()},
                    bytes=sum((stage / n).stat().st_size for n in SCHEMAS))
        save_json(stage / "checkpoint.json", data)
        checkpoint(stage, key)
        for file in stage.iterdir():
            with file.open("rb+") as handle:
                os.fsync(handle.fileno())
        os.rename(stage, target)
    return data


def summarize(out, config, completed):
    chunks = [str(out / name / "chunks.parquet") for name in completed]
    outcomes = [str(out / name / "outcomes.parquet") for name in completed]
    upstream, metrics = Counter(), Counter()
    for receipt in completed.values():
        upstream.update(receipt["upstream"])
        metrics.update({k: v for k, v in receipt["metrics"].items() if k != "max_input_tokens"})
    metrics["max_input_tokens"] = max(r["metrics"]["max_input_tokens"] for r in completed.values())
    with TemporaryDirectory(prefix=".validation-", dir=out) as scratch, duckdb.connect(config={
        "threads": 1, "memory_limit": "128MB", "temp_directory": scratch, "preserve_insertion_order": "false",
    }) as db:
        n, maximum = db.execute("select count(*), max(input_token_count) from read_parquet(?)", [chunks]).fetchone()
        parents_n, emitted, held, covered, output_count, leaked = db.execute("""select count(*),
            count(*) filter (where status='emitted'),count(*) filter (where status='held'),
            sum(characters) filter (where status='emitted'),sum(chunks),
            count(*) filter (where (status='emitted') != (chunks>0) or
              (eligibility='index_eligible') != (status in ('emitted','held')))
            from read_parquet(?)""", [outcomes]).fetchone()
        # Use one spillable grouping at a time rather than simultaneous distinct hash tables.
        def distinct_count(column, paths, where=""):
            return db.execute(f"select count(*) from (select {column} from read_parquet(?) {where} group by 1)",
                              [paths]).fetchone()[0]

        distinct, body, inputs = (distinct_count(col, chunks) for col in
                                  ("chunk_id", "chunk_text_sha256", "embedding_input_sha256"))
        unique = distinct_count("id", outcomes)
        source_text = distinct_count("prepared_sha256", outcomes, "where status='emitted'")
    require(n == distinct == output_count == metrics["chunks"] and parents_n == unique == sum(upstream.values())
            and upstream["index_eligible"] == emitted+held and held == 3 and not leaked
            and covered == metrics["covered_characters"] and maximum == metrics["max_input_tokens"] <= 384,
            "Global chunk, outcome, hold, or accounting checks failed")
    if config["scope"] == "full":
        require(parents_n == TOTAL and upstream["index_eligible"] == ELIGIBLE, "Full eligible accounting differs")
    return dict(status="validated", scope=config["scope"], partitions=len(completed), parents=parents_n,
                upstream_eligibility=dict(upstream), metrics=dict(metrics), held=held,
                exact_repeated_parent_text=emitted-source_text, exact_repeated_chunk_bodies=n-body,
                exact_reusable_inputs=n-inputs, independent_chunk_ids=distinct,
                parquet_bytes=sum(r["bytes"] for r in completed.values()),
                preparation_seconds=sum(r["seconds"] for r in completed.values()))


def build(mode, out):
    start = perf_counter()
    source = SOURCE.resolve()
    require(out != source and source not in out.parents and out not in source.parents,
            "Output directory overlaps the accepted source corpus")
    require(mode != "full-build" or ROOT.resolve() not in (out, *out.parents),
            "Full outputs require a separate directory outside the Git repository")
    if mode in {"resume", "validate"}:
        saved = sample.read(out / "run.json")
        scope = saved["scope"]
    else:
        scope = "full" if mode == "full-build" else "trial"
    require(scope in {"trial", "full"} and (scope != "full" or ROOT.resolve() not in (out, *out.parents)),
            "Unexpected scope or full output location")
    out.mkdir(parents=True, exist_ok=True)
    with execution_lock(out / "execution-lock.sqlite"):
        preflight = resources(out, scope, enforce=mode != "validate")
        config, pins, holds, counter, before = inputs(source, out, scope)
        pin(out / "run.json", config)
        config_sha = digest(out / "run.json")
        keys = {f"partition-{i:04d}": (i, sha256(core.canonical([config_sha, pins["partitions"][str(i)]])).hexdigest())
                for i in config["partitions"]}
        require({p.name for p in out.glob("partition-*")} <= keys.keys(), "Unexpected output partitions")
        prior = out / "progress.json"
        if prior.exists():
            ledger = sample.read(prior)
            require(ledger["run_sha256"] == config_sha and ledger["completed"].keys() <= keys.keys(),
                    "Progress receipt differs")
            for name, expected in ledger["completed"].items():
                receipt = out / name / "checkpoint.json"
                require(receipt.is_file() and digest(receipt) == expected, f"Published checkpoint changed: {name}")
        completed = {name: checkpoint(out / name, key) for name, (_, key) in keys.items() if (out / name).exists()}
        reused = len(completed)
        save_json(out / "resource_preflight.json", preflight)

        def progress(status):
            save_json(out / "progress.json", dict(status=status, run_sha256=config_sha, expected=len(keys),
                completed={name: digest(out / name / "checkpoint.json") for name in completed}))

        if mode != "validate":
            progress("in_progress")
            for name, (part, key) in keys.items():
                if name in completed:
                    continue
                resources(out, scope)
                verify_source = pins["partitions"][str(part)]["outputs"]["documents.parquet"]
                rows = (prepare_parent(row, decision, part, holds, counter, config, verify_source, pins["inventory"])
                        for row, decision in parents(source / name, part, scope, holds))
                completed[name] = publish(out / name, key, rows)
                progress("in_progress")
        require(completed.keys() == keys.keys(), "Some expected partitions are incomplete. Resume before validation.")
        report = summarize(out, config, completed)
        require(history()[1] == before, "Evaluation artifact changed during chunk build")
        pin(out / "validation.json", report | {"run_sha256": config_sha,
            "validation": "accepted source admission, exact per-parent chunk validation and field round trip, checksums and global counts"})
        progress("validated")
        runtime = dict(mode=mode, elapsed_seconds=perf_counter()-start, partitions_reused=reused,
                       **resources(out, scope, enforce=False),
                       output_file_bytes=sum(p.stat().st_size for p in out.rglob("*") if p.is_file()))
        save_json(out / f"{mode}_resources.json", runtime)
        print(json.dumps(report | runtime, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("trial", "full-build", "resume", "validate"))
    parser.add_argument("--run-dir", required=True, type=Path)
    args = parser.parse_args()
    build(args.mode, args.run_dir.resolve())


if __name__ == "__main__":
    main()
