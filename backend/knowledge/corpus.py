"""The eligible chunks of one verified destination scope ("scoped corpus"), built once and cached.

Built from accepted artifacts only: occurrence rows of the admitted pages (lexical index), then per-chunk structure
(section path, family, listing category) from the chunk store, then the content policy. Both retrieval channels receive
this exact set *before* ranking, so a relevant scoped passage can never be crowded out by out-of-scope text.
"""

import threading
from collections import Counter, OrderedDict
from dataclasses import dataclass, field

from .eligibility import Policy, content_kind, exclusion_reason
from .scope import ScopeResolution
from .store import ArtifactError, KnowledgeStore


@dataclass(frozen=True, slots=True)
class ChunkInfo:
    chunk_id: str
    input_key: str
    parent_id: str
    page_id: str
    part: int
    rowid: int
    family: str
    section_path: str
    content_kind: str
    admission: str          # reason the page was admitted


@dataclass
class ScopedCorpus:
    resolution: ScopeResolution
    chunks: dict[str, ChunkInfo] = field(default_factory=dict)          # eligible only
    by_input: dict[str, list[str]] = field(default_factory=dict)        # input key -> sorted eligible chunk ids
    excluded: Counter = field(default_factory=Counter)
    total: int = 0
    page_titles: dict[str, str] = field(default_factory=dict)

    def contains(self, chunk_id: str, page_id: str) -> bool:
        info = self.chunks.get(chunk_id)
        return info is not None and info.page_id == page_id and page_id in self.page_titles


def build_corpus(store: KnowledgeStore, resolution: ScopeResolution, policy: Policy) -> ScopedCorpus:
    import duckdb

    corpus = ScopedCorpus(resolution, page_titles={p.page_id: p.title for p in resolution.pages})
    admitted = {p.page_id: p for p in resolution.pages}
    if any(not page_id.isdigit() for page_id in admitted):
        raise ArtifactError("corrupt", "Unexpected page identifier form")
    lex = store.lexical()
    try:
        marks = ",".join("?" * len(admitted))
        occurrences = lex.execute(
            f"select rowid, chunk_id, input_key, parent_id, page_id, revision, part from occurrence "
            f"where page_id in ({marks}) order by chunk_id", list(admitted)).fetchall()
    finally:
        lex.close()
    corpus.total = len(occurrences)
    if not occurrences:
        return corpus
    for row in occurrences:
        if row["revision"] != admitted[row["page_id"]].revision:
            raise ArtifactError("corrupt", "Index revision differs from the geographic inventory")
    files = sorted({str(store.chunk_file(row["part"])) for row in occurrences})
    listing = ",".join(f"'{page_id}'" for page_id in admitted)
    con = duckdb.connect(":memory:")
    try:
        meta = {r[0]: r[1:] for r in con.execute(
            "select chunk_id, family, category, article.section_path from read_parquet(?) "
            f"where article.page_id in ({listing})", [files]).fetchall()}
    finally:
        con.close()
    by_input: dict[str, list[str]] = {}
    for row in occurrences:
        found = meta.get(row["chunk_id"])
        if found is None:
            raise ArtifactError("corrupt", "An indexed chunk is missing from the chunk store")
        family, category, section_path = found
        reason = exclusion_reason(section_path, family, category, policy)
        if reason is not None:
            corpus.excluded[reason] += 1
            continue
        corpus.chunks[row["chunk_id"]] = ChunkInfo(
            row["chunk_id"], row["input_key"], row["parent_id"], row["page_id"], row["part"], row["rowid"], family,
            section_path or "", content_kind(section_path, family), admitted[row["page_id"]].reason)
        by_input.setdefault(row["input_key"], []).append(row["chunk_id"])
    corpus.by_input = by_input
    return corpus


class CorpusCache:
    """Small thread-safe LRU of scoped corpora, keyed by (GeoNames id, country)."""

    def __init__(self, capacity: int) -> None:
        self.capacity = capacity
        self._items: OrderedDict[tuple, ScopedCorpus] = OrderedDict()
        self._lock = threading.Lock()
        self._build = threading.Lock()

    def get(self, key: tuple) -> ScopedCorpus | None:
        with self._lock:
            item = self._items.get(key)
            if item is not None:
                self._items.move_to_end(key)
            return item

    def put(self, key: tuple, corpus: ScopedCorpus) -> None:
        with self._lock:
            self._items[key] = corpus
            self._items.move_to_end(key)
            while len(self._items) > self.capacity:
                self._items.popitem(last=False)

    @property
    def build_lock(self) -> threading.Lock:
        return self._build
