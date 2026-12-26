"""Admission and role-aware chunk preparation for the fixed R3 corpus."""
from collections import defaultdict
from importlib.metadata import version
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

from evaluation.chunking_pilot import core, run, sample
from evaluation.corpus_full.pipeline import verify_files
from evaluation.corpus_pilot.source import digest, save_json
from ..compatibility import HERE, OUT as R2, PROFILES, REVIEW_FRAGMENTS, partition_receipt
from .adapters import ASSETS, HOSTED, LOCAL, REVISION, Blocked, E5Counter, HostedCounter
from .storage import fingerprint

OUT = Path(__file__).resolve().parent / "results"


def freeze(path, data):
    if path.exists():
        sample.require(sample.read(path) == data, f"Immutable experiment input differs: {path.name}")
    else:
        save_json(path, data)


def authorization():
    OUT.mkdir(parents=True, exist_ok=True)
    accepted = sample.read(R2 / "progress.json")
    sample.require(accepted["snapshot"] == sample.SNAPSHOT, "Wrong R2 snapshot")
    verify_files(R2, accepted["artifacts"])
    pending = R2 / "fragment_disposition_v1.json"
    original = sample.read(pending)
    sample.require(original["snapshot"] == sample.SNAPSHOT and not original["effective"]
                   and {x["occurrence_id"] for x in original["occurrences"]} == REVIEW_FRAGMENTS,
                   "Fragment evidence differs")
    approval = dict(date="2026-12-12", timezone="Asia/Jerusalem",
                    authority="project owner, Stage 6.6B.2-R3 request section 1", scope="R3 pilot only",
                    holds=sorted(REVIEW_FRAGMENTS), hosted_max_usd=0.10, public_content_only=True,
                    local_download_and_cpu=LOCAL, review_methodology=True, human_judgments=False,
                    source_snapshot=sample.SNAPSHOT, r2_receipt_sha256=digest(R2 / "progress.json"))
    freeze(OUT / "authorization.json", approval)
    freeze(OUT / "fragment_disposition_v2.json", original | {
        "schema": "travelmind.fragment-disposition/2", "approval": "approved", "effective": True,
        "authorization": approval, "pending_sha256": digest(pending)})
    return approval


def development():
    rows = sample.read(R2 / "reviewer/development_queries.json")
    sample.require([x["id"] for x in rows] == [f"D{i:02}" for i in range(1, 13)]
                   and all(set(x["queries"]) == {"en", "he", "ru"} for x in rows),
                   "Development prompt identity or language differs")
    return {(r["id"], lang): query for r in rows for lang, query in r["queries"].items()}


def materialize():
    pool = sample.read(R2 / "internal/candidate_pool.json")
    verify_files(run.SOURCE, pool["source"])
    manifest = sample.read(run.SOURCE / "validated_manifest.json")
    groups = defaultdict(list)
    for row in pool["members"]:
        groups[row["part"]].append(row | {"eligibility": "index_eligible"})
    sample.require(pool["snapshot"] == sample.SNAPSHOT and
                   len({r["id"] for r in pool["members"]}) == len(pool["members"]) == 703,
                   "Frozen pool differs")
    for part, rows in sorted(groups.items()):
        check = partition_receipt(part, manifest, pool["source"]["run.json"])
        source_hash = check["outputs"]["documents.parquet"]
        sample.require(all(r["document_sha256"] == source_hash for r in rows), "Frozen source receipt differs")
        joined = sample.load_partition(run.SOURCE, part, rows)
        for row in rows:
            if row["id"] not in REVIEW_FRAGMENTS:
                yield (*joined[row["id"]], part, source_hash, manifest["inventory_sha256"])


def local_assets(*, weights=False):
    files = {name: ASSETS / name for name in ("model.safetensors", "tokenizer.json", "config.json")}
    if not weights:
        del files["model.safetensors"]
    if any(not p.is_file() for p in files.values()):
        raise Blocked("Pinned E5-small assets are incomplete")
    upstream = sample.read(Path(__file__).with_name("e5_assets.json"))
    sample.require(upstream["revision"] == REVISION, "Pinned E5 revision differs")
    hashes = {name: digest(p) for name, p in files.items()}
    sample.require(all(p.stat().st_size == upstream["bytes"][name]
                       and hashes[name] == upstream["sha256"][name] for name, p in files.items()),
                   "Pinned E5 files differ from upstream pins")
    return upstream["sha256"]


def prepare(kind, profile):
    hosted = kind == "hosted"
    if not hosted and profile != PROFILES[0]:
        raise ValueError("Only the reference profile is approved for local inference")
    hashes = local_assets() if not hosted else None
    counter = HostedCounter(HERE / "cl100k_base.tiktoken") if hosted else E5Counter(ASSETS / "tokenizer.json")
    model = dict(name=HOSTED if hosted else LOCAL, dimensions=1536 if hosted else 384,
                 tokenizer=run.string_hashes(counter.identity),
                 roles={r: counter.format("", r) for r in ("document", "query")})
    if not hosted:
        model.update(revision=REVISION, assets=hashes, pooling="masked_mean_l2",
                     packages={p: version(p) for p in ("torch", "transformers", "tokenizers", "safetensors")})
    cfg = dict(id=profile, variant=profile.split("--")[1], input_cap=384,
               narrative_overlap_max=24 if profile == PROFILES[1] else 0,
               long_listing_overlap_max=0, model=fingerprint(model), schema="travelmind.chunk/1",
               core_sha256=digest(Path(core.__file__)), source=sample.SNAPSHOT)
    base = OUT / "chunks" / f"{kind}-{profile}"
    base.mkdir(parents=True, exist_ok=True)
    path = base / "chunks.parquet"
    receipt = base / "receipt.json"
    inputs = dict(config=cfg, model=model, pool_sha256=digest(R2 / "internal/candidate_pool.json"),
                  disposition_sha256=digest(OUT / "fragment_disposition_v2.json"))
    if receipt.exists():
        check = sample.read(receipt)
        sample.require(check["inputs"] == inputs and check["sha256"] == digest(path)
                       and pq.read_schema(path) == core.SCHEMA, "Chunk checkpoint differs")
        return pq.read_table(path).to_pylist(), counter, model
    chunks = []
    for row, decision, part, source_hash, inventory_hash in materialize():
        item = dict(part=part, split="shared", strata=[])
        emitted, outcome = run.emit(item, row, decision, counter, cfg, source_hash, inventory_hash)
        sample.require(outcome["status"] == "emitted", f"Unaccounted pool parent: {row['id']}")
        for chunk in emitted:
            if not hosted:
                text = counter.format(chunk["model_facing_text"], "document")
                sample.require(len(counter.ids(text)) == chunk["input_token_count"] <= 384,
                               "E5 assembled input differs")
                chunk.update(model_facing_text=text, embedding_input_sha256=core.hash_text(text))
                chunk["chunk_id"] = core.chunk_id(chunk)
        chunks.extend(emitted)
    sample.require(len({c["parent_occurrence_id"] for c in chunks}) == 703
                   and len({c["chunk_id"] for c in chunks}) == len(chunks), "Chunk admission differs")
    temp = path.with_suffix(".tmp")
    pq.write_table(pa.Table.from_pylist(chunks, schema=core.SCHEMA), temp, compression="zstd")
    sample.require(pq.read_table(temp).to_pylist() == chunks, "Chunk storage round-trip differs")
    temp.replace(path)
    save_json(receipt, dict(inputs=inputs, sha256=digest(path), count=len(chunks),
                            tokens=sum(x["input_token_count"] for x in chunks)))
    return chunks, counter, model
