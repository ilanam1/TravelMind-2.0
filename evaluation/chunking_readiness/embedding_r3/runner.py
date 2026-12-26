"""CLI for the approved bounded development embedding and retrieval experiment."""
import argparse
from collections import Counter, defaultdict
import csv
from datetime import date
from hashlib import sha256
import os
from time import perf_counter

from evaluation.chunking_pilot import sample
from evaluation.corpus_full.__main__ import peak_bytes, windows_memory
from evaluation.corpus_pilot.source import save_json
from ..compatibility import PROFILES
from .adapters import ASSETS, Blocked, HostedAdapter, LocalAdapter, RequestFailure, memory_gate
from .inputs import OUT, authorization, development, local_assets, prepare
from .ranking import evaluation, summaries
from .storage import Ledger, VectorStore, execution_lock, fingerprint


def input_key(model, role, text):
    return fingerprint([model, role, sha256(text.encode()).hexdigest()])


def batches(inputs, max_items, max_tokens, *, padded=False):
    batch = []
    used = 0
    largest = 0
    for entry in inputs:
        count = entry[2]
        next_count = max(largest, count) * (len(batch) + 1) if padded else used + count
        if batch and (len(batch) >= max_items or next_count > max_tokens):
            yield batch
            batch, used, largest = [], 0, 0
        if not 1 <= count <= max_tokens:
            raise ValueError("Individual encoded input exceeds the batch bound")
        batch.append(entry)
        used += count
        largest = max(largest, count)
    if batch:
        yield batch


def encode(store, adapter, batch, ledger=None):
    keys, payloads, counts = map(list, zip(*batch, strict=True))
    name = fingerprint([store.model_pin, keys])
    # An existing key comes from a verified immutable shard.
    if all(key in store.index for key in keys):
        return None
    if any(key in store.index for key in keys):
        raise ValueError("Partial batch reuse is unsafe")
    for _ in range(2 if ledger else 1):
        attempted = ledger.reserve(name, len(keys), sum(counts)) if ledger else None
        start = perf_counter()
        try:
            matrix, usage = adapter.encode(payloads, sum(counts))
        except RequestFailure as err:
            ledger.finish(attempted, "rate_limited" if err.retryable else "unknown")
            if err.retryable:
                continue
            raise
        milliseconds = (perf_counter() - start) * 1000
        store.publish(keys, matrix, milliseconds / 1000)
        if ledger:
            ledger.finish(attempted, "succeeded", usage)
        return milliseconds
    raise Blocked("Hosted batch reached its two-attempt limit")


def profile_summary(chunks, kind, profile, model):
    report = dict(model=model, model_fingerprint=fingerprint(model),
                  configuration=profile, parents=len({c["parent_occurrence_id"] for c in chunks}),
                  chunks=len(chunks), input_tokens=sum(c["input_token_count"] for c in chunks),
                  unique_document_inputs=len({c["embedding_input_sha256"] for c in chunks}),
                  config_fingerprint=chunks[0]["policy"]["config_sha256"].hex(),
                  chunk_path=f"chunks/{kind}-{profile}/chunks.parquet")
    hosted_path = OUT / "chunks" / f"hosted-{PROFILES[0]}" / "chunks.parquet"
    if kind == "local" and hosted_path.exists():
        import pyarrow.parquet as pq
        hosted = pq.read_table(hosted_path, columns=["parent_occurrence_id", "body_start_cp", "body_end_cp"])
        old = defaultdict(set)
        new = defaultdict(set)
        for c in hosted.to_pylist():
            old[c["parent_occurrence_id"]].add((c["body_start_cp"], c["body_end_cp"]))
        for c in chunks:
            new[c["parent_occurrence_id"]].add((c["body_start_cp"], c["body_end_cp"]))
        report["matched_span_count"] = sum(len(old[p] & new[p]) for p in new)
        report["changed_boundary_parents"] = sum(old[p] != new[p] for p in new)
    return report


def publish_rankings(chunks, queries, label, **options):
    ranks, review = evaluation(chunks, queries, **options)
    save_json(OUT / f"{label}-rankings.json", ranks)
    save_json(OUT / f"{label}-metrics.json", summaries(ranks))
    save_json(OUT / f"{label}-review_rows.json", review)


def lexical(queries):
    chunks, _, model = prepare("hosted", PROFILES[0])
    publish_rankings(chunks, queries, "lexical")
    save_json(OUT / "lexical-inputs.json", profile_summary(chunks, "hosted", PROFILES[0], model))


def csv_packet(path, rows):
    # Prefix formula-looking cells for spreadsheet-safe display. Exact bodies remain in frozen chunks.
    temp = path.with_suffix(".tmp")
    with temp.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, list(rows[0]))
        writer.writeheader()
        for row in rows:
            writer.writerow({k: "'" + v if v and v.lstrip().startswith(("=", "+", "-", "@")) else v
                             for k, v in row.items()})
    temp.replace(path)


def review_packet(queries):
    rows = {}
    sources = sorted(OUT.glob("*-review_rows.json"))
    for file in sources:
        for row in sample.read(file):
            rows[row["intent_id"], row["evidence_id"]] = row
    if not rows:
        raise Blocked("Run the BM25 baseline before making the review packet")
    ordered = [rows[key] for key in sorted(rows, key=lambda key: fingerprint(["r3-review/1", *key]))]
    folders = OUT / "reviewer"
    folders.mkdir(exist_ok=True)
    proof = [dict(intent_id=i, english=queries[i, "en"], hebrew=queries[i, "he"], russian=queries[i, "ru"],
                  locale_or_meaning_issue="", notes="") for i in sorted({i for i, _ in queries})]
    for name, batch in (("development_passages.csv", ordered), ("translation_proofreading.csv", proof)):
        path = folders / name
        # Preserve reviewed sheets when new model outputs extend the unjudged source pool.
        if path.exists():
            with path.open(encoding="utf-8-sig", newline="") as stream:
                previous = list(csv.DictReader(stream))
            review_columns = ("relevance_grade", "geography", "freshness", "supports_complete_answer",
                              "notes", "locale_or_meaning_issue")
            if any(row.get(key) for row in previous for key in review_columns):
                path = path.with_stem(path.stem + "_" + fingerprint(batch)[:12])
                if path.exists():
                    continue
        csv_packet(path, batch)
    save_json(OUT / "review_coverage.json", dict(pairs=len(ordered), intents=len(proof), queries=len(queries),
                                               pairs_by_intent=Counter(r["intent_id"] for r in ordered),
                                               pools_with_all_reported_top_10=len(sources), human_judgments=None))


def evaluate_model(kind, profile, queries, approval, price_date):
    is_hosted = kind == "hosted"
    chunks, counter, model = prepare(kind, profile)
    label = f"{kind}-{profile}"
    details = profile_summary(chunks, kind, profile, model)
    save_json(OUT / f"{label}-inputs.json", details)
    ledger = None
    model_pin = fingerprint(model)
    store_path = OUT / "vectors" / model_pin
    if is_hosted:
        adapter = HostedAdapter(os.getenv("OPENAI_API_KEY"))
        if price_date != date.today().isoformat():
            raise Blocked("Confirm current official standard pricing before hosted execution")
        ledger_path = OUT / "hosted-budget.sqlite"
        if not ledger_path.exists() and store_path.exists() and any(store_path.glob("shard-*")):
            raise Blocked("Hosted budget ledger missing for existing vectors")
        ledger = Ledger(ledger_path, fingerprint(approval))
    else:
        local_assets(weights=True)
        adapter = LocalAdapter(ASSETS, counter)
        details.update(load_seconds=adapter.load_seconds, available_before_bytes=adapter.available_before)
    store = VectorStore(store_path, model_pin, model["dimensions"])
    docs = {}
    chunk_keys = {}
    for c in chunks:
        payload = c["model_facing_text"]
        key = input_key(model_pin, "document", payload)
        value = (key, payload, c["input_token_count"])
        if docs.setdefault(key, value) != value:
            raise ValueError("Exact input fingerprint collision")
        chunk_keys[c["chunk_id"]] = key
    query_keys = {}
    query_ms = {}
    query_vectors = {}
    initial = len(store.index)
    clock = perf_counter()
    try:
        for batch in batches(docs.values(), 128 if is_hosted else 8, 25000 if is_hosted else 4096,
                             padded=not is_hosted):
            remaining = [entry for entry in batch if entry[0] not in store.index]
            if remaining:
                encode(store, adapter, remaining, ledger)
        for item, query in sorted(queries.items()):
            payload = counter.format(query, "query")
            count = counter.count(payload) if is_hosted else len(counter.ids(payload))
            sample.require(1 <= count <= 384, "Frozen query exceeds the development trial input cap")
            key = input_key(model_pin, "query", payload)
            query_keys[item] = key
            query_ms[item] = encode(store, adapter, [(key, payload, count)], ledger)
            if query_ms[item] is None:
                name, _ = store.index[key]
                query_ms[item] = 1000 * store.shards[name]["seconds"]
            query_vectors[item] = store.vector(key)
        mapping = [(chunk_id, *store.index[key]) for chunk_id, key in chunk_keys.items()]
        published = dict(model=model, model_fingerprint=model_pin, snapshot=sample.SNAPSHOT,
                         shards=store.shards, chunks=[
                             dict(chunk_id=i, parent_occurrence_id=c["parent_occurrence_id"],
                                  input_sha256=c["embedding_input_sha256"].hex(), key=chunk_keys[i],
                                  shard=s, vector_row=j)
                             for (i, s, j), c in zip(mapping, chunks, strict=True)],
                         development_queries=[dict(intent=i, language=l, key=k, location=store.index[k])
                                              for (i, l), k in query_keys.items()],
                         provenance_parquet=details["chunk_path"])
        save_json(OUT / f"{label}-vectors.json", published)
        publish_rankings(chunks, queries, label, store=store, mapping=mapping,
                         qvectors=query_vectors, encoder_ms=query_ms)
    finally:
        elapsed = perf_counter() - clock
        details.update(total_seconds=elapsed, new_vectors=len(store.index) - initial,
                       exact_document_reuse=len(chunks) - len(docs),
                       vectors_per_second=(len(store.index) - initial) / elapsed,
                       total_batch_encode_seconds=sum(r["seconds"] for r in store.shards.values()),
                       peak_process_working_set_bytes=peak_bytes(),
                       available_after_bytes=windows_memory(),
                       storage_bytes=sum(p.stat().st_size for p in store_path.rglob("*") if p.is_file()))
        if not is_hosted:
            details["asset_storage_bytes"] = sum(p.stat().st_size for p in ASSETS.iterdir() if p.is_file())
        save_json(OUT / f"{label}-resources.json", details)
        if ledger:
            save_json(OUT / "hosted_budget_receipt.json", ledger.receipt())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("prepare", "prepare-local", "lexical", "hosted", "local", "review"))
    parser.add_argument("--price-verified-on", help="ISO date of verification of standard USD 0.02/M pricing")
    parser.add_argument("--profile", choices=PROFILES, default=PROFILES[0])
    args = parser.parse_args()
    approval = authorization()
    queries = development()
    label = args.phase + ("-" + args.profile if args.phase in {"hosted", "local"} else "")
    progress = OUT / f"phase-{label}.json"
    try:
        if args.phase == "prepare":
            for profile in PROFILES:
                chunks, _, model = prepare("hosted", profile)
                save_json(OUT / f"hosted-{profile}-inputs.json", profile_summary(chunks, "hosted", profile, model))
        elif args.phase == "prepare-local":
            chunks, _, model = prepare("local", PROFILES[0])
            save_json(OUT / f"local-{PROFILES[0]}-inputs.json", profile_summary(chunks, "local", PROFILES[0], model))
        elif args.phase == "lexical":
            lexical(queries)
        elif args.phase == "review":
            review_packet(queries)
        else:
            with execution_lock(OUT / "execution-lock.sqlite"):
                if args.phase == "local":
                    memory_gate()
                evaluate_model(args.phase, args.profile, queries, approval, args.price_verified_on)
        save_json(progress, dict(status="complete", snapshot=sample.SNAPSHOT))
    except Blocked as err:
        if args.phase == "hosted" and not (OUT / "hosted-budget.sqlite").exists():
            save_json(OUT / "hosted_budget_receipt.json",
                      dict(attempts=[], reserved_tokens=0, provider_tokens=0, provider_cost_usd=0,
                           reserved_cost_usd=0, status="no_dispatch"))
        save_json(progress, dict(status="blocked", snapshot=sample.SNAPSHOT, reason=str(err)))
        print(str(err))
        raise SystemExit(2) from None


if __name__ == "__main__":
    main()
