"""Bounded exact search and model-blind development evaluation."""
from collections import Counter, defaultdict
import heapq
import math
from time import perf_counter
import unicodedata

import numpy as np
import regex

from evaluation.chunking_pilot.sample import read
from ..compatibility import OUT as R2
from .storage import fingerprint


def terms(text):
    return regex.findall(r"[\p{L}\p{N}]+[\p{L}\p{M}\p{N}]*",
                         unicodedata.normalize("NFKC", text).casefold())


class BM25:
    def __init__(self, chunks):
        self.postings = defaultdict(list)
        self.lengths = {}
        for c in chunks:
            identity = c["chunk_id"]
            text = " ".join(x for x in (c["article"]["title"], c["listing_name"], c["chunk_text"]) if x)
            words = Counter(terms(text))
            self.lengths[identity] = sum(words.values())
            for term, frequency in words.items():
                self.postings[term].append((identity, frequency))
        self.average = sum(self.lengths.values()) / len(self.lengths)

    def rank(self, query, allowed, k):
        scores = defaultdict(float)
        for word in sorted(set(terms(query))):
            rows = self.postings[word]
            idf = math.log1p((len(self.lengths) - len(rows) + 0.5) / (len(rows) + 0.5))
            for identity, frequency in rows:
                if identity in allowed:
                    norm = 1.2 * (0.25 + 0.75 * self.lengths[identity] / self.average)
                    scores[identity] += idf * frequency * 2.2 / (frequency + norm)
        return top(scores.items(), k)


def top(pairs, k):
    return heapq.nsmallest(k, pairs, key=lambda pair: (-pair[1], pair[0]))


def exact(store, query, locations, allowed, k):
    hits = []
    for shard, matrix in store.blocks():
        for offset in range(0, len(matrix), 128):
            scores = matrix[offset:offset + 128] @ query
            block = ((identity, float(value)) for i, value in enumerate(scores)
                     for identity in locations.get((shard, offset + i), ()) if identity in allowed)
            hits = top((*hits, *top(block, k)), k)
    return hits


def fusion(lexical, dense, k, constant=60):
    weights = defaultdict(float)
    for ranking in (lexical, dense):
        for position, (identity, _) in enumerate(ranking, 1):
            weights[identity] += 1 / (constant + position)
    return top(weights.items(), k)


def geo_status(target, hit):
    if target["article"]["page_id"] == hit["article"]["page_id"]:
        return "same_source_page"
    left, right = target["geography"], hit["geography"]
    a, b = left["direct_geonameid"], right["direct_geonameid"]
    if (a and a == b and left["direct_disposition"] == right["direct_disposition"] == "accepted"):
        return "same_verified_settlement"
    parent = right["district_parent_settlement"] or {}
    if a and parent.get("geonameid") == a:
        return "tourism_parent_context"
    if (a and b and left["direct_disposition"] == right["direct_disposition"] == "accepted"
            and left["country_context_code"] and right["country_context_code"]
            and not left["country_conflict"] and not right["country_conflict"]
            and left["country_context_code"] != right["country_context_code"]):
        return "cross_country"
    return "unknown_or_other"


def evidence_id(c):
    return fingerprint([c["parent_occurrence_id"], c["body_start_cp"], c["body_end_cp"],
                        c["chunk_text_sha256"].hex()])


def evaluation(chunks, queries, store=None, mapping=None, qvectors=None, encoder_ms=None):
    lex = BM25(chunks)
    by_id = {x["chunk_id"]: x for x in chunks}
    by_parent = defaultdict(list)
    for c in chunks:
        by_parent[c["parent_occurrence_id"]].append(c)
    key = {x["id"]: x for x in read(R2 / "internal/evidence_key.json")["intents"] if x["id"].startswith("D")}
    ranks = []
    review = {}
    locations = defaultdict(list)
    for identity, name, index in mapping or ():
        locations[name, index].append(identity)
    for (intent, lang), query in sorted(queries.items()):
        anchor = key[intent]["anchor"]
        target = by_parent[anchor][0]
        geographic = {i: geo_status(target, c) for i, c in by_id.items()}
        for i in by_id:
            if by_id[i]["parent_occurrence_id"] == key[intent].get("wrong_location_candidate"):
                geographic[i] = "explicit_wrong_location"
        excluded = {i for i, g in geographic.items() if g in {"cross_country", "explicit_wrong_location"}}
        for mode, allowed in (("unfiltered", by_id.keys()), ("country_guard", by_id.keys() - excluded)):
            start = perf_counter()
            lexical = lex.rank(query, allowed, 40)
            search_ms = {"bm25": (perf_counter() - start) * 1000}
            lists = {"bm25": lexical}
            if store is not None:
                start = perf_counter()
                dense = exact(store, qvectors[intent, lang], locations, allowed, 40)
                search_ms["dense"] = (perf_counter() - start) * 1000
                start = perf_counter()
                lists.update(dense=dense, hybrid=fusion(lexical, dense, 40))
                search_ms["hybrid"] = search_ms["bm25"] + search_ms["dense"] + (perf_counter() - start) * 1000
            for method, ranking in lists.items():
                hits = [dict(evidence=evidence_id(by_id[i]), chunk=i, score=score,
                             geography=geographic[i]) for i, score in ranking[:10]]
                pos = next((j for j, (i, _) in enumerate(ranking[:10], 1)
                            if by_id[i]["parent_occurrence_id"] == anchor), None)
                encoding = 0 if method == "bm25" else encoder_ms.get((intent, lang))
                ranks.append(dict(intent=intent, language=lang, expected=key[intent]["expected"],
                                  method=method, mode=mode, anchor_rank=pos, encoder_ms=encoding,
                                  search_ms=search_ms[method],
                                  end_to_end_ms=encoding + search_ms[method] if encoding is not None else None,
                                  hits=hits))
                for i, _ in ranking[:10]:
                    add_review(review, intent, by_id[i], queries)
        # Include authored anchors and discovery alternatives in the shuffled judgment pool.
        extra = [anchor, *key[intent]["discovery_candidates"]]
        if key[intent].get("wrong_location_candidate"):
            extra.append(key[intent]["wrong_location_candidate"])
        for parent in extra:
            for chunk in by_parent[parent]:
                add_review(review, intent, chunk, queries)
        # Include a same-country/nearby topical candidate and a distinct cross-country hard negative.
        first_wrong = next((by_id[s["chunk"]] for r in ranks if r["intent"] == intent
                            for s in r["hits"] if s["geography"] == "cross_country"), None)
        if first_wrong:
            add_review(review, intent, first_wrong, queries)
    return ranks, list(review.values())


def add_review(rows, intent, chunk, queries):
    evidence = evidence_id(chunk)
    rows[intent, evidence] = {
        "intent_id": intent, **{f"query_{lang}": queries[intent, lang] for lang in ("en", "he", "ru")},
        "evidence_id": evidence, "passage": chunk["chunk_text"], "source_title": chunk["article"]["title"],
        "revision": chunk["article"]["revision"], "source_url": chunk["article"]["source_url"],
        **dict.fromkeys(("relevance_grade", "geography", "freshness", "supports_complete_answer", "notes"), ""),
    }


def summaries(ranks):
    groups = defaultdict(list)
    for row in ranks:
        groups[row["method"], row["mode"], row["language"]].append(row)
    out = {}
    for key, rows in sorted(groups.items()):
        local = [r for r in rows if r["expected"] == "local"]
        ranks_top = [r["anchor_rank"] for r in local]
        geo = Counter(h["geography"] for r in rows for h in r["hits"])
        timings = {}
        for metric in ("encoder_ms", "search_ms", "end_to_end_ms"):
            values = [r[metric] for r in rows if r[metric] is not None]
            timings[metric] = [round(float(np.percentile(values, q)), 4) for q in (50, 95)] if values else None
        out["/".join(key)] = dict(variants=len(rows), locally_answerable=len(local),
                                  anchor_hits_at_5=sum(x is not None and x <= 5 for x in ranks_top),
                                  anchor_hits_at_10=sum(x is not None for x in ranks_top),
                                  anchor_rr_at_10=sum(1 / x for x in ranks_top if x) / len(local),
                                  geography=geo, p50_p95=timings)
    return out
