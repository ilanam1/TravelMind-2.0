"""Scoped lexical retrieval over the accepted FTS5 index.

The explicit eligible set is installed as a temporary table and joined **inside** the FTS query, so scoping happens
before the ranking cutoff (a global top-K followed by scope filtering would lose scoped evidence). The SQL is the
accepted one from ``evaluation/lexical_index/retrieval.py`` (BM25 ascending, tie by chunk id), with the MATCH operand
passed as a bound parameter built only from literal Unicode word tokens (``text.match_expression``).
"""

from .corpus import ScopedCorpus
from .fusion import Hit
from .store import KnowledgeStore
from .text import match_expression

_SQL = """
select o.chunk_id, o.input_key, o.parent_id, bm25(search,1.0,1.0,1.0,1.0) score
  from search join occurrence o on search.rowid=o.rowid join allowed a on a.chunk_id=o.chunk_id
 where search match ? order by score, o.chunk_id
"""


def lexical_search(store: KnowledgeStore, corpus: ScopedCorpus, text: str, *, depth: int, channel: str = "lexical",
                   phrase: bool = False, max_per_input: int = 1,
                   drop_stopwords: bool = False) -> list[Hit]:
    expression = match_expression(text, phrase=phrase, drop_stopwords=drop_stopwords)
    if not expression or not corpus.chunks:
        return []
    db = store.lexical()
    try:
        db.execute("pragma temp_store=FILE")
        db.execute("create temp table allowed(chunk_id text primary key) without rowid")
        db.executemany("insert into allowed values (?)", ((chunk_id,) for chunk_id in corpus.chunks))
        seen: dict[str, int] = {}
        hits: list[Hit] = []
        for row in db.execute(_SQL, [expression]):
            if row["chunk_id"] not in corpus.chunks:      # defence in depth: the join already restricts to the scope
                continue
            if seen.get(row["input_key"], 0) >= max_per_input:
                continue
            seen[row["input_key"]] = seen.get(row["input_key"], 0) + 1
            hits.append(Hit(row["chunk_id"], row["input_key"], row["parent_id"], channel, len(hits) + 1,
                            float(row["score"])))
            if len(hits) == depth:
                break
        return hits
    finally:
        db.close()


def merge_phrase_hits(groups: list[list[Hit]], depth: int) -> list[Hit]:
    """Combine several entity-phrase result lists: best rank wins, ties by chunk id; re-ranked from 1."""
    best: dict[str, Hit] = {}
    for group in groups:
        for hit in group:
            if hit.chunk_id not in best or hit.rank < best[hit.chunk_id].rank:
                best[hit.chunk_id] = hit
    ordered = sorted(best.values(), key=lambda h: (h.rank, h.chunk_id))[:depth]
    return [Hit(h.chunk_id, h.input_key, h.parent_id, "entity", rank, h.score) for rank, h in enumerate(ordered, 1)]
