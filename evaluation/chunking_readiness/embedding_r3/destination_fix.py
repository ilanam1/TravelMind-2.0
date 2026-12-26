"""Offline development-only experiment with cached literal-header embeddings."""
from collections import Counter, defaultdict
from pathlib import Path
import re
from time import perf_counter

import pyarrow.parquet as pq

from evaluation.chunking_pilot.sample import read
from evaluation.corpus_pilot.source import digest, save_json
from . import ranking, review
from .inputs import development
from .runner import input_key
from .storage import VectorStore, fingerprint

HERE = Path(__file__).resolve().parent
OUT = HERE / "destination_fix"
RESULTS = HERE / "results"
PROFILE = "hosted-structure-384-0--literal_header"
POLICIES = ("country_original", "soft_original", "scope_original", "country_english",
            "scope_english", "scope_fusion")
D02 = ("D02", "754e288db405a18235d0573b3f9faa2bf14ba8d908e33acc008288c8d5411190")


def identity(g):
    if g["country_conflict"]:
        return None
    if g["direct_disposition"] == "accepted" and g["scope"] == "settlement":
        return g["direct_geonameid"]
    return None


def compatibility(target, hit):
    if target["country_conflict"] or hit["country_conflict"]:
        return "conflict"
    a, b = identity(target), identity(hit)
    parent = hit["district_parent_settlement"] or {}
    if a and a == b:
        return "local"
    if a and hit["scope"] == "district" and parent.get("geonameid") == a:
        return "parent_context"
    ca, cb = target["country_context_code"], hit["country_context_code"]
    if a and b:
        if ca and cb and ca != cb:
            return "different_country"
        return "different_settlement"
    if (ca and ca == cb and hit["scope"] in {"country", "region", "island", "geographic_area"}
            and hit["country_context_disposition"] == "corroborated_claim"):
        return "broader_context"
    return "unknown"


def scoped_tracks(tags):
    local = {key for key, value in tags.items() if value in {"local", "parent_context"}}
    fallback = {key for key, value in tags.items() if value in {"broader_context", "conflict", "unknown"}}
    return local, fallback


def concatenate(local, fallback, limit=10):
    from itertools import chain, islice
    return list(islice(dict.fromkeys(chain(local, fallback)), limit))


def query_vector(store, row, queries):
    pair = row["intent"], row["language"]
    if pair not in queries:
        raise ValueError("Unexpected query outside frozen development set")
    key = input_key(store.model_pin, "query", queries[pair])
    if key != row["key"] or list(store.index[key]) != row["location"]:
        raise ValueError("Cached query vector identity differs")
    return pair, store.vector(key)


def protected_hashes():
    paths = list(RESULTS.rglob("*"))
    paths.extend(p for p in review.REVIEW.rglob("*") if p.is_file())
    development_queries = HERE.parent / "r2" / "reviewer" / "development_queries.json"
    return {str(p.relative_to(HERE.parent)): digest(p) for p in sorted({*paths, development_queries})
            if p.is_file() and "__pycache__" not in p.parts}


def oracle_context(chunks, queries):
    """Use the explicitly named city in the paired English prompt, without answer keys."""
    cities = {r["article"]["title"]: r["geography"] for r in chunks if identity(r["geography"])}
    result = {}
    for (intent, language), query in queries.items():
        if language != "en":
            continue
        matches = [title for title in cities if re.search(r"(?<!\w)" + re.escape(title) + r"(?!\w)",
                                                         query, flags=re.IGNORECASE)]
        if len(matches) != 1:
            raise ValueError(f"Expected one benchmark city mention: {intent}")
        result[intent] = (matches[0], cities[matches[0]])
    return result


def run():
    OUT.mkdir(exist_ok=True)
    begin = perf_counter()
    before = protected_hashes()
    lookup, rankings, _, _ = review.load()
    lock = read(review.REVIEW / "ai_review_progress.json")
    if lock["status"] != "locked" or digest(review.REVIEW / "ai_completed.jsonl") != lock["ai_completed_sha256"]:
        raise ValueError("Frozen AI input changed")
    queries = development()
    receipt = read(RESULTS / f"{PROFILE}-vectors.json")
    store = VectorStore(RESULTS / "vectors" / receipt["model_fingerprint"], receipt["model_fingerprint"], 1536)
    if receipt["shards"] != store.shards:
        raise ValueError("Vector shard manifest differs")
    qvectors = dict(query_vector(store, r, queries) for r in receipt["development_queries"])
    if qvectors.keys() != queries.keys():
        raise ValueError("Missing development query vector")
    chunks = pq.read_table(RESULTS / receipt["provenance_parquet"]).to_pylist()
    by_id = {c["chunk_id"]: c for c in chunks}
    positions = defaultdict(list)
    for row in receipt["chunks"]:
        cid = row["chunk_id"]
        position = row["shard"], row["vector_row"]
        c = by_id[cid]
        if (row["parent_occurrence_id"] != c["parent_occurrence_id"]
                or row["input_sha256"] != c["embedding_input_sha256"].hex()
                or input_key(store.model_pin, "document", c["model_facing_text"]) != row["key"]
                or store.index[row["key"]] != position):
            raise ValueError("Document vector mapping differs")
        positions[position].append(cid)
    if len(chunks) != 787 or sum(map(len, positions.values())) != len(chunks):
        raise ValueError("Unexpected bounded chunk pool")
    lex = ranking.BM25(chunks)
    contexts = oracle_context(chunks, queries)
    baseline = {(r["intent"], r["language"]): r for r in rankings[PROFILE]
                if r["method"] == "hybrid" and r["mode"] == "country_guard"}
    results = []
    diagnostics = {}
    missing = {}
    boosts = dict(local=.012, parent_context=.008, broader_context=.002,
                  different_settlement=-.008, different_country=-.016)
    for intent, (city, context) in sorted(contexts.items()):
        tags = {cid: compatibility(context, c["geography"]) for cid, c in by_id.items()}
        local, fallback = scoped_tracks(tags)
        allowed = {cid for cid, value in tags.items() if value != "different_country"}
        picks = {}
        times = {}
        for lang in ("en", "he", "ru"):
            t = perf_counter()
            query, vector = queries[intent, lang], qvectors[intent, lang]
            def hybrid(scope, depth=40):
                return ranking.fusion(lex.rank(query, scope, 40),
                                      ranking.exact(store, vector, positions, scope, depth), depth)
            all_rank = hybrid(by_id.keys(), len(chunks))
            soft = ranking.top(((cid, score + boosts.get(tags[cid], 0)) for cid, score in all_rank), 10)
            times["soft", lang] = (perf_counter() - t) * 1000
            t = perf_counter()
            scoped = (hybrid(local) if local else [], hybrid(fallback) if len(local) < 10 and fallback else [])
            times["scope", lang] = (perf_counter() - t) * 1000
            picks[lang] = (list(cid for cid, _ in soft), scoped)
        for lang in ("en", "he", "ru"):
            def scope_ids(language):
                loc, back = picks[language][1]
                return concatenate((c for c, _ in loc), (c for c, _ in back))
            t = perf_counter()
            local_a, fall_a = picks[lang][1]
            local_b, fall_b = picks["en"][1]
            fused = concatenate((c for c, _ in ranking.fusion(local_a, local_b, 10)),
                                (c for c, _ in ranking.fusion(fall_a, fall_b, 10)))
            fusion_ms = (perf_counter() - t) * 1000
            variants = dict(country_original=[h["chunk"] for h in baseline[intent, lang]["hits"]],
                            soft_original=picks[lang][0], scope_original=scope_ids(lang),
                            country_english=[h["chunk"] for h in baseline[intent, "en"]["hits"]],
                            scope_english=scope_ids("en"), scope_fusion=fused)
            for policy, ids in variants.items():
                source = baseline[intent, lang]
                elapsed = {"country_original": source["search_ms"],
                           "country_english": baseline[intent, "en"]["search_ms"],
                           "soft_original": times["soft", lang], "scope_original": times["scope", lang],
                           "scope_english": times["scope", "en"],
                           "scope_fusion": times["scope", lang] + (times["scope", "en"] if lang != "en" else 0)
                           + fusion_ms}[policy]
                hits = []
                for cid in ids:
                    c = by_id[cid]
                    eid = ranking.evidence_id(c)
                    if (intent, eid) not in lookup:
                        ranking.add_review(missing, intent, c, queries)
                    hits.append(dict(chunk=cid, evidence=eid, geographic_signal=tags[cid]))
                results.append(dict(policy=policy, intent=intent, language=lang, expected=source["expected"],
                                    city=city, search_ms=elapsed, hits=hits))
        diagnostics[intent] = dict(city=city, geography=context, counts=Counter(tags.values()),
                                   local=len(local), fallback=len(fallback), country_allowed=len(allowed))
    save_json(OUT / "rankings.json", results)
    rows = [dict((field, row[field]) for field in review.EVIDENCE) for _, row in sorted(missing.items())]
    save_json(OUT / "unjudged_review.json", rows)
    save_json(OUT / "policy.json", dict(context="explicit city from paired English benchmark query",
        provenance="pinned settlement metadata, no anchor passage or evidence keys",
        policies=POLICIES, boosts=boosts, dense="existing exact cosine", fusion="equal RRF k=60",
        scope="local and resolved district first; safe broader or uncertain fallback; no known incompatible padding",
        pairs="12 development intents, EN is paired oracle, not an independent sample"))
    after = protected_hashes()
    if before != after:
        raise ValueError("Accepted artifact changed during retrieval")
    save_json(OUT / "progress.json", dict(status="ranked", accepted_hashes=before,
        unjudged_pairs=len(rows), rank_file_sha256=digest(OUT / "rankings.json"),
        review_file_sha256=digest(OUT / "unjudged_review.json"), elapsed_seconds=perf_counter()-begin,
        queries_reused=len(qvectors), documents=len(chunks), context_diagnostics=diagnostics))


if __name__ == "__main__":
    run()
