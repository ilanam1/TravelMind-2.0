"""Record the available R3 checkpoints and verify the frozen handoff."""
from pathlib import Path

import pyarrow.parquet as pq

from evaluation.chunking_pilot import core, sample
from evaluation.corpus_full.closeout import isolation
from evaluation.corpus_pilot.source import digest, save_json
from ..compatibility import HERE, OUT as R2, PROFILES, REVIEW_FRAGMENTS
from ..preflight import main as r2_preflight
from .adapters import ASSETS, HostedCounter, PRICE_NANODOLLARS, windows_memory
from .inputs import OUT, authorization, development, local_assets
from .runner import batches


def hosted_plan():
    counter = HostedCounter(HERE / "cl100k_base.tiktoken")
    questions = set(development().values())
    seen = set()
    query_tokens = sum(counter.count(q) for q in questions)
    runs = []
    for p in PROFILES:
        parquet = OUT / "chunks" / f"hosted-{p}" / "chunks.parquet"
        if not parquet.exists():
            continue
        entries = []
        for c in pq.read_table(parquet, columns=["embedding_input_sha256", "input_token_count"]).to_pylist():
            key = c["embedding_input_sha256"]
            if key not in seen:
                entries.append((key, None, c["input_token_count"]))
                seen.add(key)
        runs.append(dict(profile=p, new_unique_inputs=len(entries), new_document_tokens=sum(e[2] for e in entries),
                         document_requests=sum(1 for _ in batches(entries, 128, 25_000))))
    query_requests = len(questions) if runs else 0
    tokens = sum(x["new_document_tokens"] for x in runs) + (query_tokens if runs else 0)
    requests = sum(x["document_requests"] for x in runs) + query_requests
    return dict(status="estimate_only_no_dispatch", profiles=runs, query_requests=query_requests,
                query_tokens=query_tokens, tokens=tokens, requests=requests,
                estimated_usd=tokens * PRICE_NANODOLLARS / 1e9)


def main():
    r2_preflight()
    authorization()
    expected = {x["id"] for x in sample.read(R2 / "internal/candidate_pool.json")["members"]} - REVIEW_FRAGMENTS
    checkpoints = {}
    for checkpoint in sorted((OUT / "chunks").glob("*/receipt.json")):
        data = sample.read(checkpoint)
        path = checkpoint.with_name("chunks.parquet")
        sample.require(digest(path) == data["sha256"] and pq.read_schema(path) == core.SCHEMA,
                       "R3 chunk checkpoint invalid")
        seen = set()
        count = 0
        for batch in pq.ParquetFile(path).iter_batches(batch_size=128):
            for chunk in batch.to_pylist():
                sample.require(chunk["chunk_id"] == core.chunk_id(chunk)
                               and chunk["embedding_input_sha256"] == core.hash_text(chunk["model_facing_text"])
                               and chunk["chunk_text_sha256"] == core.hash_text(chunk["chunk_text"])
                               and 0 < chunk["input_token_count"] <= 384
                               and chunk["snapshot_sha256"].hex() == sample.SNAPSHOT,
                               "R3 chunk identity or payload differs")
                seen.add(chunk["parent_occurrence_id"])
                count += 1
        sample.require(seen == expected and count == data["count"], "Frozen parent coverage differs")
        checkpoints[checkpoint.parent.name] = data["sha256"]
    assets = {p.name: {"bytes": p.stat().st_size, "sha256": digest(p)}
              for p in sorted(ASSETS.glob("*")) if p.is_file()}
    if "model.safetensors" in assets:
        local_assets(weights=True)
    phase = {p.stem.removeprefix("phase-"): sample.read(p) for p in sorted(OUT.glob("phase-*.json"))}
    save_json(OUT / "hosted_dispatch_estimate.json", hosted_plan())
    files = {p.relative_to(OUT).as_posix(): digest(p) for p in sorted(OUT.rglob("*"))
             if p.is_file() and p.name != "progress.json" and p.suffix in {".json", ".csv"}
             and "vectors" not in p.relative_to(OUT).parts}
    save_json(OUT / "progress.json", dict(
        schema="travelmind.embedding-r3-progress/1", snapshot=sample.SNAPSHOT, phases=phase,
        checkpoints=checkpoints, artifact_sha256=files, asset_receipts=assets,
        available_physical_bytes=windows_memory(), isolation=isolation(),
        pending=["human relevance and translation review", "owner approval of blind thresholds",
                 "model and policy decision"], source_files=sorted(p.name for p in Path(__file__).parent.glob("*.py"))))


if __name__ == "__main__":
    main()
