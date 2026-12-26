"""Sealed preflight and approval-gated one-shot blind retrieval."""
import argparse
from collections import Counter, defaultdict
from contextlib import closing
from datetime import date
from importlib.metadata import version
import os
from pathlib import Path
import shutil
import sqlite3
from time import perf_counter

import pyarrow.parquet as pq

from evaluation.chunking_pilot import core, run as chunk_run
from evaluation.corpus_full.__main__ import peak_bytes, windows_memory
from evaluation.corpus_pilot.source import ROOT, digest, save_json
from ..compatibility import HERE as READINESS, OUT as R2
from . import destination_fix as fix, ranking, review
from .adapters import Blocked, HostedAdapter, HostedCounter, PRICE_NANODOLLARS
from .destination_fix_score import summaries
from .inputs import development
from .runner import batches, encode, input_key
from .storage import Ledger, VectorStore, execution_lock, fingerprint

HERE = Path(__file__).resolve().parent
OUT = HERE / "blind_evaluation"
RESULTS = HERE / "results"
LEDGER = RESULTS / "hosted-budget.sqlite"
SEALED = R2 / "reviewer/blind_queries.json"
SEALED_KEY = R2 / "internal/evidence_key.json"
IDS = {f"B{i:02}" for i in range(1, 25)}
LANGUAGES = {"en", "he", "ru"}
MIN_RAM = 512 * 1024 ** 2
MIN_DISK = 64 * 1024 ** 2
DEPTH, K = 40, 10


def require(condition, message):
    if not condition:
        raise Blocked(message)


def freeze(path, data):
    if path.exists():
        require(review.read(path) == data, f"Immutable artifact differs: {path.name}")
    else:
        save_json(path, data)


def sealed_queries(path=SEALED):
    rows = review.read(path)
    require(len(rows) == len(IDS) and {r["id"] for r in rows} == IDS and
            all(set(r["queries"]) == LANGUAGES and
                all(isinstance(q, str) and q.strip() for q in r["queries"].values()) for r in rows),
            "Sealed blind query membership or format differs")
    return {(r["id"], lang): q for r in rows for lang, q in r["queries"].items()}


def ledger_rows(path=LEDGER):
    uri = path.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.row_factory = sqlite3.Row
        rows = [dict(row) for row in db.execute("SELECT * FROM attempts ORDER BY id")]
        pin, = db.execute("SELECT pin FROM authorization WHERE id=1").fetchone()
    return rows, pin


def budget(tokens, requests, historical):
    reserved = sum(r["tokens"] for r in historical)
    attempts = len(historical)
    worst_tokens = 2 * tokens
    worst_requests = 2 * requests
    worst_total = (reserved + worst_tokens) * PRICE_NANODOLLARS
    return dict(expected_tokens=tokens, expected_requests=requests,
                expected_usd=tokens * PRICE_NANODOLLARS / 1e9, retry_inclusive_tokens=worst_tokens,
                retry_inclusive_requests=worst_requests,
                retry_inclusive_usd=worst_tokens * PRICE_NANODOLLARS / 1e9,
                cumulative_tokens_with_retries=reserved + worst_tokens,
                cumulative_requests_with_retries=attempts + worst_requests,
                cumulative_usd_with_retries=worst_total / 1e9,
                within_existing_hard_caps=worst_total <= Ledger.max_spend and
                reserved + worst_tokens <= Ledger.max_tokens and attempts + worst_requests <= Ledger.max_requests)


def query_plan(queries, counter, store):
    vectors = {}
    payloads = {}
    token_counts = {}
    for pair, text in sorted(queries.items()):
        key = input_key(store.model_pin, "query", text)
        tokens = counter.count(text)
        require(0 < tokens <= 384, "Sealed query exceeds the 384-token input gate")
        vectors[pair] = key
        token_counts[key] = tokens
        if key not in store.index:
            payloads[key] = (key, text, tokens)
    return vectors, list(batches(payloads.values(), 128, 25_000)), token_counts


def vector_inputs(receipt):
    store = VectorStore(RESULTS / "vectors" / receipt["model_fingerprint"], receipt["model_fingerprint"], 1536)
    chunks = pq.read_table(RESULTS / receipt["provenance_parquet"]).to_pylist()
    by_id = {c["chunk_id"]: c for c in chunks}
    locations = defaultdict(list)
    require(store.shards == receipt["shards"] and len(chunks) == len(by_id) == len(receipt["chunks"]),
            "Frozen chunk or shard count mismatch")
    for row in receipt["chunks"]:
        cid = row["chunk_id"]
        c = by_id[cid]
        place = row["shard"], row["vector_row"]
        require(store.index.get(row["key"]) == place and row["parent_occurrence_id"] == c["parent_occurrence_id"]
                and row["input_sha256"] == core.hash_text(c["model_facing_text"]).hex()
                and row["key"] == input_key(store.model_pin, "document", c["model_facing_text"])
                and c["chunk_id"] == core.chunk_id(c), "Frozen document vector mapping mismatch")
        locations[place].append(cid)
    require({cid for group in locations.values() for cid in group} == by_id.keys(),
            "Document vectors do not cover frozen chunks")
    return chunks, store, locations


def verify_sources(receipt, chunks):
    pool = review.read(R2 / "internal/candidate_pool.json")
    manifest = review.read(chunk_run.SOURCE / "validated_manifest.json")
    require(pool["snapshot"] == receipt["snapshot"] and
            {r["id"] for r in pool["members"]} == {c["parent_occurrence_id"] for c in chunks},
            "Blind and development document pools differ")
    for name, sha in pool["source"].items():
        require(digest(chunk_run.SOURCE / name) == sha, "Accepted source manifest changed")
    parts = {}
    for row in pool["members"]:
        parts.setdefault(row["part"], row["document_sha256"])
        require(parts[row["part"]] == row["document_sha256"], "Conflicting source document hash")
    for part, sha in parts.items():
        folder = chunk_run.SOURCE / f"partition-{part:04d}"
        checkpoint = folder / "checkpoint.json"
        require(digest(checkpoint) == manifest["partitions"][folder.name] and
                review.read(checkpoint)["outputs"]["documents.parquet"] == sha,
                "Accepted partition checkpoint differs")
        require(all((folder / n).is_file() for n in ("documents.parquet", "decisions.parquet", "pages.parquet")),
                "Required partition outputs unavailable")
    return len(parts)


def preflight():
    OUT.mkdir(exist_ok=True)
    accepted = review.read(fix.OUT / "progress.json")
    require(accepted["status"] == "scored" and accepted["accepted_hashes"] == fix.protected_hashes(),
            "Accepted development artifacts differ")
    r2 = review.read(R2 / "progress.json")
    sealed_hashes = {str(p.relative_to(ROOT)): digest(p) for p in (SEALED, SEALED_KEY)}
    for path in (SEALED, SEALED_KEY):
        require(r2["artifacts"][path.relative_to(R2).as_posix()] == sealed_hashes[str(path.relative_to(ROOT))],
                "Sealed blind artifact fingerprint mismatch")
    receipt = review.read(RESULTS / f"{fix.PROFILE}-vectors.json")
    inputs = review.read(RESULTS / f"{fix.PROFILE}-inputs.json")
    prepared = review.read((RESULTS / receipt["provenance_parquet"]).with_name("receipt.json"))
    chunks, store, locations = vector_inputs(receipt)
    partition_count = verify_sources(receipt, chunks)
    counter = HostedCounter(READINESS / "cl100k_base.tiktoken")
    tokenizer = chunk_run.string_hashes(counter.identity)
    require(tokenizer == receipt["model"]["tokenizer"] and receipt["model_fingerprint"] ==
            fingerprint(receipt["model"]) == inputs["model_fingerprint"] and
            prepared["inputs"]["config"]["variant"] == "literal_header" and
            prepared["inputs"]["config"]["input_cap"] == 384 and
            prepared["inputs"]["config"]["narrative_overlap_max"] == 0,
            "Accepted model or literal-header configuration differs")
    code = [Path(__file__), Path(fix.__file__), Path(ranking.__file__), Path(review.__file__),
            Path(core.__file__), Path(chunk_run.__file__),
            *[HERE / f for f in ("adapters.py", "storage.py", "runner.py", "inputs.py", "destination_fix_score.py")],
            READINESS / "tokenizer.py"]
    source_files = [RESULTS / f"{fix.PROFILE}-vectors.json", RESULTS / receipt["provenance_parquet"],
                    RESULTS / "fragment_disposition_v2.json", fix.OUT / "policy.json",
                    fix.OUT / "progress.json", R2 / "internal/candidate_pool.json"]
    candidate = dict(schema="travelmind.blind-candidate/1", model=receipt["model"],
        model_fingerprint=store.model_pin, chunk_config=prepared["inputs"]["config"],
        chunk_config_fingerprint=inputs["config_fingerprint"], original_query_language=True,
        automatically_translate=False, e5="deferred_insufficient_ram", snapshot=receipt["snapshot"],
        vector_storage="local immutable checksummed float32 shards; blind queries stored separately",
        hybrid=dict(dense="exact cosine", lexical="BM25 k1=1.2 b=0.75 with accepted Unicode tokenization",
                    candidate_depth_per_channel_per_tier=DEPTH, top_k=K, rrf_constant=60, equal_weights=True,
                    tie_break="ascending chunk ID", evidence_unit="parent occurrence, exact code-point span and body hash",
                    duplicate_unit_handling="retain score order, collapse exact evidence IDs at scoring"),
        geography=dict(scope="accepted direct settlement or resolved district parent",
                       fallback="broader corroborated regional context and uncertain or conflicting candidates if fewer than ten direct chunks",
                       drop="known other settlements and countries; no incompatible padding",
                       context="explicit benchmark-provided settlement ID validated against frozen catalog geography"),
        code_sha256={p.relative_to(ROOT).as_posix(): digest(p) for p in code},
        artifact_sha256={p.relative_to(ROOT).as_posix(): digest(p) for p in source_files},
        runtime={p: version(p) for p in ("tiktoken", "numpy", "pyarrow", "regex")})
    freeze(OUT / "frozen_candidate.json", candidate)
    thresholds = review.read(review.REVIEW / "threshold_contract.json") | {
        "scoring": "accepted review.measure v1; evaluate separately per origin, language and paired overall",
        "geography": "Report ambiguous, unknown and not applicable hit counts separately; include all intents and expose empty lists.",
        "answer_stage_status": "not_implemented_not_scored",
        "coverage_failure": "A null required metric, incomplete pool or insufficient judgments does not pass the gate."}
    freeze(OUT / "proposed_threshold_contract.json", thresholds)
    queries = sealed_queries()
    require(not IDS & review.INTENTS and not set(queries) & development().keys(), "Development ID leaked")
    keys, requests, token_counts = query_plan(queries, counter, store)
    historical, ledger_pin = ledger_rows()
    require(len(historical) == 52 and all(r["status"] == "succeeded" for r in historical)
            and sum(r["tokens"] for r in historical) == sum(r["usage"] for r in historical) == 177142,
            "Historical hosted reservations differ")
    accounting = budget(sum(row[2] for batch in requests for row in batch), len(requests), historical)
    resources = dict(documents=len({c["parent_occurrence_id"] for c in chunks}), chunks=len(chunks),
        reusable_doc_vectors=sum(len(v) for v in locations.values()), missing_doc_vectors=0,
        source_partitions=partition_count, required_query_vectors=len(keys), unique_query_payloads=len(set(keys.values())),
        exact_reusable_query_vectors=sum(key in store.index for key in keys.values()),
        requests=len(requests), all_variant_input_tokens=sum(token_counts[k] for k in keys.values()),
        query_vectors_new=len(token_counts)-len(set(token_counts) & store.index.keys()),
        new_raw_float32_bytes=sum(len(b) for b in requests)*1536*4,
        existing_vector_store_bytes=sum(p.stat().st_size for p in store.root.rglob("*") if p.is_file()),
        minimum_available_ram_bytes=MIN_RAM, minimum_free_disk_bytes=MIN_DISK,
        historic_requests=52, historic_tokens=177142, historic_cost_usd=.00354284,
        planning_rate_usd_per_million=.02, **accounting)
    freeze(OUT / "cost_and_resource_preflight.json", resources)
    freeze(OUT / "integrity_receipt.json", dict(sealed_sha256=sealed_hashes,
        source_partitions=partition_count, accepted_dev_files=len(accepted["accepted_hashes"]),
        dev_receipt_sha256=digest(fix.OUT / "progress.json"), ledger_sha256=digest(LEDGER),
        ledger_prefix_sha256=fingerprint(historical), ledger_authorization_pin=ledger_pin,
        model_pool_sha256=digest(RESULTS / f"{fix.PROFILE}-vectors.json")))
    save_json(OUT / "progress.json", dict(status="blocked_pending_owner_approval", ranked=False, dispatched=False,
        peak_preflight_working_set_bytes=peak_bytes(), physical_ram_available_bytes=windows_memory(),
        disk_free_bytes=shutil.disk_usage(OUT).free,
        pending=["approve candidate and thresholds", "approve additional blind budget",
                 "supply oracle settlement context and independent evidence registry"]))
    print(resources)


def approved(path, context, independent):
    require(path is not None and context is not None and independent is not None,
            "Explicit owner approval, oracle context and independent evidence registry are required")
    approval = review.read(path)
    costs = review.read(OUT / "cost_and_resource_preflight.json")
    expected = dict(scope="travelmind-r3-bounded-blind", candidate_sha256=digest(OUT / "frozen_candidate.json"),
        threshold_sha256=digest(OUT / "proposed_threshold_contract.json"),
        protocol_sha256=digest(OUT / "execution_protocol.json"),
        preflight_sha256=digest(OUT / "cost_and_resource_preflight.json"),
        context_sha256=digest(context), independent_pool_sha256=digest(independent),
        max_additional_usd=costs["retry_inclusive_usd"], max_additional_requests=costs["retry_inclusive_requests"],
        max_additional_tokens=costs["retry_inclusive_tokens"])
    require(approval.get("owner_approved") is True and all(approval.get(k) == v for k, v in expected.items()),
            "Owner approval pins or approved budget differ")
    return approval


def verify_execution_pins(candidate):
    for family in ("code_sha256", "artifact_sha256"):
        for filename, sha in candidate[family].items():
            require(digest(ROOT / filename) == sha, "Frozen candidate implementation or input differs")
    for package, pinned in candidate["runtime"].items():
        require(version(package) == pinned, "Frozen offline runtime differs")
    integrity = review.read(OUT / "integrity_receipt.json")
    for filename, sha in integrity["sealed_sha256"].items():
        require(digest(ROOT / filename) == sha, "Sealed blind material changed")
    prior = review.read(fix.OUT / "progress.json")["accepted_hashes"]
    current = fix.protected_hashes()
    ledger_rel = str(LEDGER.relative_to(HERE.parent))
    require({k: v for k, v in prior.items() if k != ledger_rel} ==
            {k: v for k, v in current.items() if k != ledger_rel},
            "Accepted development artifacts differ")
    return integrity


def context_map(path, chunks):
    ids = review.read(path)
    require(set(ids) == IDS and all(isinstance(value, str) for value in ids.values()),
            "Each blind intent needs exactly one explicit settlement ID")
    eligible = defaultdict(dict)
    for c in chunks:
        geo = c["geography"]
        identifier = fix.identity(geo)
        if identifier:
            eligible[identifier][geo["country_context_code"]] = geo
    require(all(identifier in eligible and len(eligible[identifier]) == 1 for identifier in ids.values()),
            "Oracle settlement is unavailable or has conflicting country context")
    return {intent: next(iter(eligible[identifier].values())) for intent, identifier in ids.items()}


def registered_pool(path, evidence_ids):
    registry = review.read(path)
    require(set(registry) == IDS and all(isinstance(v, list) and v
            and all(isinstance(e, str) for e in v) and len(set(v)) == len(v)
            and set(v) <= evidence_ids for v in registry.values()),
            "Independent review registry needs distinct catalog evidence IDs for every blind intent")
    return registry


def rank_one(query, vector, target, chunks, docs, locations, lexical):
    tags = {c["chunk_id"]: fix.compatibility(target, c["geography"]) for c in chunks}
    local, fallback = fix.scoped_tracks(tags)
    def hybrid(scope):
        return ranking.fusion(lexical.rank(query, scope, DEPTH),
                              ranking.exact(docs, vector, locations, scope, DEPTH), DEPTH) if scope else []
    first = hybrid(local)
    rest = hybrid(fallback) if len(local) < K else []
    return fix.concatenate((cid for cid, _ in first), (cid for cid, _ in rest), K), tags


def execute(args):
    approval = approved(args.approval, args.context, args.independent_pool)
    state = OUT / "run"
    require(not (state / "rankings.json").exists(), "One-shot rankings already exist; use review or score")
    costs = review.read(OUT / "cost_and_resource_preflight.json")
    require(costs["within_existing_hard_caps"], "Blind run would exceed cumulative ledger caps")
    require(windows_memory() >= MIN_RAM and shutil.disk_usage(OUT).free >= MIN_DISK,
            "Blind run does not meet resource floors")
    require(args.price_verified_on == date.today().isoformat(),
            "Verify standard price is still USD 0.02 per million before dispatch")
    key = os.getenv("OPENAI_API_KEY")
    require(key, "OPENAI_API_KEY is absent from the process environment")
    with execution_lock(RESULTS / "execution-lock.sqlite"):
        require(not (state / "rankings.json").exists(), "One-shot rankings already exist; use review or score")
        candidate = review.read(OUT / "frozen_candidate.json")
        integrity = verify_execution_pins(candidate)
        receipt = review.read(RESULTS / f"{fix.PROFILE}-vectors.json")
        chunks, docs, locations = vector_inputs(receipt)
        contexts = context_map(args.context, chunks)
        registered_pool(args.independent_pool, {ranking.evidence_id(c) for c in chunks})
        counter = HostedCounter(READINESS / "cl100k_base.tiktoken")
        require(chunk_run.string_hashes(counter.identity) == candidate["model"]["tokenizer"],
                "Frozen tokenizer identity differs")
        queries = sealed_queries()
        keys, requests, counts = query_plan(queries, counter, docs)
        require(sum(r[2] for batch in requests for r in batch) == costs["expected_tokens"]
                and len(requests) == costs["expected_requests"], "Approved dispatch plan differs")
        state.mkdir(exist_ok=True)
        request_pin = fingerprint([[r[0] for r in batch] for batch in requests])
        freeze(state / "lock.json", dict(approval_sha256=digest(args.approval), plan=request_pin))
        historical, pin = ledger_rows()
        allowed_batches = {fingerprint([docs.model_pin, [r[0] for r in batch]]) for batch in requests}
        require(pin == integrity["ledger_authorization_pin"]
                and fingerprint(historical[:52]) == integrity["ledger_prefix_sha256"]
                and all(r["batch"] in allowed_batches and r["status"] in {"succeeded", "rate_limited"}
                        for r in historical[52:]),
                "Ledger history differs or a previous dispatch requires reconciliation")
        query_store = VectorStore(state / "query_vectors", docs.model_pin, 1536)
        require(set(query_store.index) <= set(counts) - docs.index.keys(),
                "Blind cache contains unexpected vectors")
        ledger = Ledger(LEDGER, pin)
        # The same historical ledger continues to enforce all global and retry limits.
        ledger.max_tokens = min(Ledger.max_tokens, costs["cumulative_tokens_with_retries"])
        ledger.max_requests = min(Ledger.max_requests, costs["cumulative_requests_with_retries"])
        ledger.max_spend = min(Ledger.max_spend, ledger.max_tokens * PRICE_NANODOLLARS)
        adapter = HostedAdapter(key)
        for batch in requests:
            encode(query_store, adapter, batch, ledger)
        lexical = ranking.BM25(chunks)
        by_id = {c["chunk_id"]: c for c in chunks}
        ranks = []
        for pair, query in sorted(queries.items()):
            key = keys[pair]
            vector = (docs if key in docs.index else query_store).vector(key)
            start = perf_counter()
            hits, tags = rank_one(query, vector, contexts[pair[0]], chunks, docs, locations, lexical)
            ranks.append(dict(intent=pair[0], language=pair[1], search_ms=(perf_counter()-start)*1000,
                hits=[dict(chunk=c, evidence=ranking.evidence_id(by_id[c]), geographic_signal=tags[c]) for c in hits]))
        freeze(state / "rankings.json", ranks)
        freeze(state / "sealed_ranking_receipt.json", dict(sha256=digest(state / "rankings.json"),
            lock_sha256=digest(state / "lock.json"), execution_scope=approval["scope"],
            blind_attempts=ledger_rows()[0][52:]))


def reviewer_packet(approval_path, context_path, independent_path):
    approved(approval_path, context_path, independent_path)
    verify_execution_pins(review.read(OUT / "frozen_candidate.json"))
    state = OUT / "run"
    path = state / "rankings.json"
    sealed = review.read(state / "sealed_ranking_receipt.json")
    require(digest(path) == sealed["sha256"] and digest(state / "lock.json") == sealed["lock_sha256"]
            and review.read(state / "lock.json")["approval_sha256"] == digest(approval_path),
            "Sealed blind rankings changed")
    ranks = review.read(path)
    require(len(ranks) == 72 and {(r["intent"], r["language"]) for r in ranks} ==
            {(i, l) for i in IDS for l in LANGUAGES}, "Blind rankings do not cover frozen queries")
    receipt = review.read(RESULTS / f"{fix.PROFILE}-vectors.json")
    chunks = pq.read_table(RESULTS / receipt["provenance_parquet"]).to_pylist()
    by_evidence = {ranking.evidence_id(c): c for c in chunks}
    independent = registered_pool(independent_path, by_evidence.keys())
    queries = sealed_queries()
    packet = {}
    pairs = {(i, e) for i, evidence_ids in independent.items() for e in evidence_ids}
    pairs.update((r["intent"], hit["evidence"]) for r in ranks for hit in r["hits"])
    for intent, item in sorted(pairs, key=lambda p: fingerprint(["blind-review/1", *p])):
        ranking.add_review(packet, intent, by_evidence[item], queries)
    rows = [r | {"evidence_hash": review.evidence_hash(r)} for r in packet.values()]
    freeze(state / "reviewer_packet.json", rows)
    return state, ranks, packet


def score(args):
    state, ranks, packet = reviewer_packet(args.approval, args.context, args.independent_pool)
    require(args.ai or args.human, "Supply distinct AI and/or independent human judgment files")
    intent_types = {r["id"]: r["expected"] for r in review.read(SEALED_KEY)["intents"] if r["id"] in IDS}
    require(Counter(intent_types.values()) == {"local": 16, "current": 4, "absent": 4},
            "Sealed intent class counts differ")
    pool = defaultdict(set)
    for i, e in packet:
        pool[i].add(e)
    for origin, file in (("ai", args.ai), ("human", args.human)):
        if not file:
            continue
        labels = review.import_labels(file, origin, packet)
        details = []
        for row in ranks:
            i = row["intent"]
            values = [h["evidence"] for h in row["hits"]]
            for k in (5, K):
                ids = list(dict.fromkeys(values))[:k]
                measured = review.measure(i, values, labels, pool[i], intent_types[i], k)
                geo = Counter(labels.get((i, e), {}).get("geography") or "unrated" for e in ids)
                details.append(dict(policy="scope_original", language=row["language"], intent=i, cutoff=k,
                    search_ms=row["search_ms"], empty_result=not ids, geography_counts=geo,
                    unknown_geography=geo["unknown"]+geo["unrated"], **measured))
        result = summaries(details)
        for k, value in result.items():
            if not k.endswith("/10"):
                continue
            language = k.split("/")[1]
            selected = [r for r in details if r["cutoff"] == K and language in (r["language"], "all")]
            # A missing geography classification cannot silently drop a difficult list from the gate.
            complete_geo = all(not r["unknown_geography"] for r in selected)
            value["gates_at_10"]["geographic_mismatch"] &= complete_geo and value["gates_at_10"]["complete_top_k"]
            value["geography_counts"] = dict(sum((r["geography_counts"] for r in selected), Counter()))
        freeze(state / f"scores_{origin}.json", dict(origin=origin, judgment_sha256=digest(file),
            aggregate=result, by_intent=details, answer_stage="not_implemented_not_scored"))


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("command", choices=("preflight", "execute", "review", "score"))
    for field in ("approval", "context", "independent-pool", "ai", "human"):
        p.add_argument("--" + field, type=Path)
    p.add_argument("--price-verified-on")
    args = p.parse_args()
    try:
        if args.command == "preflight":
            preflight()
        elif args.command == "execute":
            execute(args)
        elif args.command == "review":
            reviewer_packet(args.approval, args.context, args.independent_pool)
        else:
            score(args)
    except Blocked as err:
        p.exit(2, f"{err}\n")


if __name__ == "__main__":
    main()
