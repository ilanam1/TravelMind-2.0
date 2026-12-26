"""Offline readiness and approval-gated execution of the amended blind protocol."""

import argparse
from collections import Counter, defaultdict
from contextlib import closing, contextmanager
from datetime import date
from functools import lru_cache
import json
import os
from pathlib import Path
import shutil
import sqlite3
from time import perf_counter

from . import blind_evaluation as base, blind_geography as geography
from .blind_evaluation import digest, fingerprint, freeze, require, review

OUT = base.OUT / "context_v2"
REGISTRY = base.OUT / "independent_evidence_registry.json"
THRESHOLDS = base.OUT / "proposed_threshold_contract.json"
STATE = OUT / "run"
SCOPE = "travelmind-r3-bounded-blind-context-v2"
CANDIDATE = OUT / "frozen_candidate_lock_fix.json"
APPROVAL_TEMPLATE = OUT / "owner_approval_lock_fix_template.json"


@contextmanager
def dispatch_lock(path):
    """Acquire the shared SQLite lock without a disk rollback journal."""
    with closing(sqlite3.connect(path, timeout=0)) as db:
        try:
            mode, = db.execute("PRAGMA journal_mode=MEMORY").fetchone()
            require(mode == "memory", "Pilot execution lock could not use an in-memory journal")
            db.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError:
            raise base.Blocked("Pilot execution lock unavailable") from None
        # This connection takes a lock only. The durable budget uses its own database.
        yield


def preservation():
    prior = review.read(OUT / "original_preservation.json")
    require(all(digest(base.OUT / name) == sha for name, sha in prior["original_files"].items()),
            "An original blind artifact differs")
    return prior


def inventory_contexts(chunks, path):
    @lru_cache(maxsize=4096)
    def lookup(page_id):
        row = db.execute("SELECT payload FROM context WHERE id = ?", (page_id,)).fetchone()
        return json.loads(row[0]) if row else None

    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        contexts = geography.admit(review.read(OUT / "oracle_contexts.json"), chunks, lookup, base.IDS)
        # Cache only the frozen pool's page ancestry for ranking, including resolved regional targets.
        pending = [str(c["article"]["page_id"]) for c in chunks]
        pages = {}
        while pending:
            page = pending.pop()
            if page in pages:
                continue
            pages[page] = lookup(page)
            if pages[page]:
                pending.extend(geography.parent_ids(pages[page]))
    return contexts, pages


def prepare():
    """Verify frozen inputs and calculate an aggregate offline dispatch plan."""
    prior = preservation()
    original = review.read(base.OUT / "frozen_candidate.json")
    integrity = base.verify_execution_pins(original)
    require(digest(base.LEDGER) == prior["ledger_sha256"], "The historical ledger differs")
    require(not (base.OUT / "run").exists() and not STATE.exists(), "A blind run already exists")
    inventory = base.chunk_run.SOURCE / "inventory" / "source.sqlite"
    source_manifest = review.read(base.chunk_run.SOURCE / "validated_manifest.json")
    inventory_sha = digest(inventory)
    require(inventory_sha == source_manifest["inventory_sha256"], "Pinned inventory differs")
    receipt = review.read(base.RESULTS / f"{base.fix.PROFILE}-vectors.json")
    chunks, docs, locations = base.vector_inputs(receipt)
    partition_count = base.verify_sources(receipt, chunks)
    contexts, _ = inventory_contexts(chunks, inventory)
    registry = base.registered_pool(REGISTRY, {base.ranking.evidence_id(c) for c in chunks})
    counter = base.HostedCounter(base.READINESS / "cl100k_base.tiktoken")
    require(base.chunk_run.string_hashes(counter.identity) == original["model"]["tokenizer"],
            "Frozen tokenizer differs")
    queries = base.sealed_queries()
    require(not set(queries) & base.development().keys(), "Development query membership leaked")
    keys, batches, counts = base.query_plan(queries, counter, docs)
    historic, pin = base.ledger_rows()
    require(len(historic) == 52 and pin == integrity["ledger_authorization_pin"]
            and fingerprint(historic) == integrity["ledger_prefix_sha256"], "Historical attempts differ")
    cost = base.budget(sum(r[2] for batch in batches for r in batch), len(batches), historic)
    previous = review.read(base.OUT / "cost_and_resource_preflight.json")
    require(all(previous[k] == v for k, v in cost.items())
            and (len(keys), len(counts), sum(counts.values()), partition_count, len(chunks),
                 len({c["parent_occurrence_id"] for c in chunks}), sum(map(len, locations.values()))) ==
                (72, 72, 2851, 39, 787, 703, 787)
            and not counts.keys() & docs.index.keys(), "Successor dispatch scope differs")
    freeze(OUT / "cost_and_resource_preflight.json", previous | cost | {
        "schema": "travelmind.blind-cost-preflight/2",
        "price_status": "accepted planning rate; verify current standard provider price before dispatch",
        "request_plan_sha256": fingerprint([[row[0] for row in batch] for batch in batches]),
    })
    add = [OUT / n for n in ("geographic_context_contract.json", "oracle_contexts.json",
                             "original_preservation.json", "execution_protocol.json", "frozen_candidate.json")]
    candidate = original | {
        "schema": "travelmind.blind-candidate/2",
        "geography": {"contract": geography.SCHEMA, "scope": "typed oracle context",
                      "settlement": original["geography"], "region": "pinned resolved tourism hierarchy",
                      "country": "exclude known cross-country passages",
                      "unresolved": "unscoped hybrid; no verified geographic compatibility"},
        "code_sha256": original["code_sha256"] | {
            Path(p).relative_to(base.ROOT).as_posix(): digest(Path(p))
            for p in (__file__, geography.__file__)},
        "artifact_sha256": original["artifact_sha256"] | {
            p.relative_to(base.ROOT).as_posix(): digest(p) for p in add},
        "original_candidate_sha256": digest(base.OUT / "frozen_candidate.json"),
        "inventory_sha256": inventory_sha,
        "implementation_revision": "shared-sqlite-lock-memory-journal-v1",
    }
    freeze(CANDIDATE, candidate)
    freeze(APPROVAL_TEMPLATE, approval_bindings() | {"owner_approved": False})
    freeze(OUT / "input_validation.json", {
        "status": "ready_pending_explicit_owner_authorization",
        "context_counts": dict(Counter(c["scope"] for c in contexts.values())),
        "registry_pairs": sum(map(len, registry.values())), "registry_distinct": len(set().union(*map(set, registry.values()))),
        "variants": len(keys), "ranked": False, "dispatched": False,
    })
    return len(contexts)


def approval_bindings():
    costs = review.read(OUT / "cost_and_resource_preflight.json")
    return dict(scope=SCOPE, candidate_sha256=digest(CANDIDATE),
                threshold_sha256=digest(THRESHOLDS), protocol_sha256=digest(OUT / "execution_protocol.json"),
                preflight_sha256=digest(OUT / "cost_and_resource_preflight.json"),
                context_sha256=digest(OUT / "oracle_contexts.json"), independent_pool_sha256=digest(REGISTRY),
                max_additional_usd=costs["retry_inclusive_usd"],
                max_additional_requests=costs["retry_inclusive_requests"],
                max_additional_tokens=costs["retry_inclusive_tokens"])


def approved(path):
    require(path is not None, "Explicit successor owner approval is required")
    approval = review.read(path)
    require(approval == approval_bindings() | {"owner_approved": True}
            and approval.get("owner_approved") is True, "Successor owner approval or pins differ")
    preservation()
    candidate = review.read(CANDIDATE)
    integrity = base.verify_execution_pins(candidate)
    require(not (base.OUT / "run").exists(), "Original blind runner already has state")
    return candidate, integrity


def execute(args):
    candidate, integrity = approved(args.approval)
    costs = review.read(OUT / "cost_and_resource_preflight.json")
    require(costs["within_existing_hard_caps"], "Blind run would exceed cumulative caps")
    require(base.windows_memory() >= base.MIN_RAM and shutil.disk_usage(OUT).free >= base.MIN_DISK,
            "Blind run does not meet resource floors")
    require(args.price_verified_on == date.today().isoformat(),
            "Verify standard price is still USD 0.02 per million before dispatch")
    key = os.getenv("OPENAI_API_KEY")
    require(key, "OPENAI_API_KEY is absent from the process environment")
    with dispatch_lock(base.RESULTS / "execution-lock.sqlite"):
        require(approved(args.approval) == (candidate, integrity), "Approved successor inputs changed")
        require(not (STATE / "rankings.json").exists(), "One-shot rankings already exist")
        receipt = review.read(base.RESULTS / f"{base.fix.PROFILE}-vectors.json")
        chunks, docs, locations = base.vector_inputs(receipt)
        base.verify_sources(receipt, chunks)
        inventory = base.chunk_run.SOURCE / "inventory" / "source.sqlite"
        require(digest(inventory) == candidate["inventory_sha256"], "Approved inventory differs")
        contexts, pages = inventory_contexts(chunks, inventory)
        base.registered_pool(REGISTRY, {base.ranking.evidence_id(c) for c in chunks})
        counter = base.HostedCounter(base.READINESS / "cl100k_base.tiktoken")
        require(base.chunk_run.string_hashes(counter.identity) == candidate["model"]["tokenizer"],
                "Approved tokenizer differs")
        queries = base.sealed_queries()
        keys, batches, counts = base.query_plan(queries, counter, docs)
        plan = fingerprint([[r[0] for r in batch] for batch in batches])
        require(plan == costs["request_plan_sha256"] and len(batches) == costs["expected_requests"]
                and sum(r[2] for batch in batches for r in batch) == costs["expected_tokens"],
                "Approved dispatch plan differs")
        STATE.mkdir(exist_ok=True)
        freeze(STATE / "lock.json", dict(approval_sha256=digest(args.approval), plan=plan))
        historic, pin = base.ledger_rows()
        allowed = {fingerprint([docs.model_pin, [r[0] for r in batch]]) for batch in batches}
        require(pin == integrity["ledger_authorization_pin"]
                and fingerprint(historic[:52]) == integrity["ledger_prefix_sha256"]
                and all(r["batch"] in allowed and r["status"] in ("succeeded", "rate_limited") for r in historic[52:]),
                "Ledger history differs or needs reconciliation")
        query_store = base.VectorStore(STATE / "query_vectors", docs.model_pin, 1536)
        require(set(query_store.index) <= counts.keys() - docs.index.keys(), "Unexpected blind cached vectors")
        ledger = base.Ledger(base.LEDGER, pin)
        ledger.max_tokens = min(base.Ledger.max_tokens, costs["cumulative_tokens_with_retries"])
        ledger.max_requests = min(base.Ledger.max_requests, costs["cumulative_requests_with_retries"])
        ledger.max_spend = min(base.Ledger.max_spend, ledger.max_tokens * base.PRICE_NANODOLLARS)
        adapter = base.HostedAdapter(key)
        for batch in batches:
            base.encode(query_store, adapter, batch, ledger)
        lexical = base.ranking.BM25(chunks)
        by_id = {c["chunk_id"]: c for c in chunks}
        ranks = []
        for (intent, lang), query in sorted(queries.items()):
            vector = query_store.vector(keys[intent, lang])
            start = perf_counter()
            hits, signals = geography.rank_one(query, vector, contexts[intent], chunks, docs, locations, lexical, pages.get)
            ranks.append(dict(intent=intent, language=lang, context_type=contexts[intent]["scope"],
                search_ms=(perf_counter()-start)*1000, hits=[
                    dict(evidence=base.ranking.evidence_id(by_id[c]), chunk=c, geographic_signal=signals[c])
                    for c in hits]))
        freeze(STATE / "rankings.json", ranks)
        freeze(STATE / "sealed_ranking_receipt.json", dict(sha256=digest(STATE / "rankings.json"),
            lock_sha256=digest(STATE / "lock.json"), execution_scope=SCOPE, blind_attempts=base.ledger_rows()[0][52:]))


def reviewer_packet(approval_path):
    approved(approval_path)
    ranks_file = STATE / "rankings.json"
    seal_path = STATE / "sealed_ranking_receipt.json"
    lock = STATE / "lock.json"
    require(all(path.is_file() for path in (ranks_file, seal_path, lock)),
            "Review requires a completed execution with sealed rankings. Run execute successfully before review.")
    seal = review.read(seal_path)
    require(seal["execution_scope"] == SCOPE and digest(ranks_file) == seal["sha256"]
            and digest(lock) == seal["lock_sha256"]
            and review.read(lock)["approval_sha256"] == digest(approval_path), "Sealed rankings or approval differ")
    ranks = review.read(ranks_file)
    queries = base.sealed_queries()
    require(len(ranks) == 72 and {(r["intent"], r["language"]) for r in ranks} == queries.keys(),
            "Rankings do not cover every frozen variant")
    receipt = review.read(base.RESULTS / f"{base.fix.PROFILE}-vectors.json")
    chunks = base.pq.read_table(base.RESULTS / receipt["provenance_parquet"]).to_pylist()
    by_evidence = {base.ranking.evidence_id(c): c for c in chunks}
    independent = base.registered_pool(REGISTRY, by_evidence.keys())
    pairs = {(i, e) for i, items in independent.items() for e in items}
    pairs.update((r["intent"], h["evidence"]) for r in ranks for h in r["hits"])
    packet = {}
    for intent, item in sorted(pairs, key=lambda p: fingerprint(["blind-review/1", *p])):
        base.ranking.add_review(packet, intent, by_evidence[item], queries)
    freeze(STATE / "reviewer_packet.json", [row | {"evidence_hash": review.evidence_hash(row)}
                                           for row in packet.values()])
    return ranks, packet


def grouped_scores(details):
    groups = {"overall": details}
    for field in ("context_type", "previous_context"):
        for value in {r[field] for r in details}:
            groups[f"{field}/{value}"] = [r for r in details if r[field] == value]
    result = {}
    for group, rows in sorted(groups.items()):
        values = base.summaries(rows)
        for key, value in values.items():
            _, lang, cutoff = key.split("/")
            selected = [r for r in rows if r["cutoff"] == int(cutoff) and lang in (r["language"], "all")]
            counts = Counter()
            for row in selected:
                counts.update(row["geography_counts"])
            value["geography_counts"] = dict(counts)
            value["empty_rate"] = value["empty"] / value["lists"]
            if cutoff == "10":
                gates = value["gates_at_10"]
                gates["geographic_mismatch"] &= gates["complete_top_k"] and all(
                    not r["unknown_geography"] for r in selected)
        result[group] = values
    return result


def score(args):
    require(args.ai or args.human, "Supply AI and/or independent human judgments")
    ranks, packet = reviewer_packet(args.approval)
    intent_types = {r["id"]: r["expected"] for r in review.read(base.SEALED_KEY)["intents"] if r["id"] in base.IDS}
    require(intent_types.keys() == base.IDS and Counter(intent_types.values()) == {"local": 16, "current": 4, "absent": 4},
            "Sealed intent classes differ")
    prior = review.read(base.OUT / "oracle_settlements.json")
    pool = defaultdict(set)
    for intent, evidence in packet:
        pool[intent].add(evidence)
    for origin, path in (("ai", args.ai), ("human", args.human)):
        if not path:
            continue
        labels = review.import_labels(path, origin, packet)
        details = []
        for row in ranks:
            intent = row["intent"]
            hits = [h["evidence"] for h in row["hits"]]
            for k in (5, base.K):
                unique = list(dict.fromkeys(hits))[:k]
                geo = Counter(labels.get((intent, e), {}).get("geography") or "unrated" for e in unique)
                details.append(dict(intent=intent, language=row["language"], policy="scope_original_v2",
                    context_type=row["context_type"], previous_context="admissible" if intent in prior else "blocked",
                    search_ms=row["search_ms"], cutoff=k, empty_result=not unique, geography_counts=geo,
                    unknown_geography=geo["unknown"] + geo["unrated"],
                    **review.measure(intent, hits, labels, pool[intent], intent_types[intent], k)))
        freeze(STATE / f"scores_{origin}.json", dict(origin=origin, judgment_sha256=digest(path),
               aggregate=grouped_scores(details), by_intent=details, answer_stage="not_implemented_not_scored"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("preflight", "execute", "review", "score"))
    for field in ("approval", "ai", "human"):
        parser.add_argument("--" + field, type=Path)
    parser.add_argument("--price-verified-on")
    args = parser.parse_args()
    try:
        if args.command == "preflight":
            print(f"{prepare()} contexts admitted. Explicit owner authorization is pending.")
        elif args.command == "execute":
            execute(args)
        elif args.command == "review":
            reviewer_packet(args.approval)
        else:
            score(args)
    except base.Blocked as err:
        parser.exit(2, f"{err}\n")


if __name__ == "__main__":
    main()
