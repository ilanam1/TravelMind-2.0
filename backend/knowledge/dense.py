"""Scoped dense retrieval over the accepted, unit-normalised ``text-embedding-3-small`` vectors (1536 float32).

Only the vectors of the verified scope's unique embedding inputs are read (memory-mapped shards, fancy-indexed rows),
validated, and cached per destination under a byte cap. The full 4 GB store is never loaded. Ranking is exact cosine
(float64 accumulation), descending, with ascending input key as the deterministic tie-break.

Adapted from ``evaluation/geographic_hybrid/dense.py`` (``ExactScope``) and ``evaluation/exact_retrieval/store.py``
(``exact``). No query embedding is created here: callers pass a validated vector (see ``validate_query_vector``).
"""

import math
import threading
from collections import OrderedDict
from dataclasses import dataclass
from itertools import groupby

import numpy as np

from .config import DIMENSIONS
from .corpus import ScopedCorpus
from .fusion import Hit
from .store import UNIT_TOLERANCE, ArtifactError, KnowledgeStore

BATCH = 400
QUERY_NORM_TOLERANCE = 1e-3     # raw provider vectors deviate from unit norm by up to ~6e-4 (accepted importer bound)


class QueryVectorError(ValueError):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def validate_query_vector(values) -> np.ndarray:
    """A float64 unit vector, or ``QueryVectorError``. Never fabricates or pads a vector."""
    try:
        vector = np.asarray(values, dtype=np.float64)
    except (TypeError, ValueError) as error:
        raise QueryVectorError("not_numeric") from error
    if vector.shape != (DIMENSIONS,):
        raise QueryVectorError("dimension_mismatch")
    if not np.isfinite(vector).all():
        raise QueryVectorError("non_finite")
    norm = float(np.linalg.norm(vector))
    if norm == 0.0 or not math.isfinite(norm):
        raise QueryVectorError("zero_vector")
    if abs(norm - 1.0) > QUERY_NORM_TOLERANCE:
        raise QueryVectorError("not_unit_norm")
    return vector / norm


@dataclass(frozen=True)
class DenseIndex:
    keys: tuple[str, ...]
    matrix: np.ndarray            # (n, 1536) float32, read-only

    @property
    def nbytes(self) -> int:
        return int(self.matrix.nbytes)


def build_dense(store: KnowledgeStore, corpus: ScopedCorpus, *, max_bytes: int) -> DenseIndex:
    keys = sorted(corpus.by_input)
    if not keys:
        return DenseIndex((), np.empty((0, DIMENSIONS), dtype="<f4"))
    if len(keys) * DIMENSIONS * 4 > max_bytes:
        raise ArtifactError("too_large", "The scope's vectors exceed the configured memory bound")
    db = store.lookup()
    try:
        located: list[tuple[str, str, str, int]] = []
        for start in range(0, len(keys), BATCH):
            batch = keys[start:start + BATCH]
            marks = ",".join("?" * len(batch))
            located.extend((r["key"], r["job"], r["shard"], r["vrow"]) for r in db.execute(
                f"""select i.key key, coalesce(v.job,'pilot') job, coalesce(v.shard,i.pilot_shard) shard,
                           coalesce(v.vector_row,i.pilot_row) vrow
                      from inputs i left join ledger.vectors v on v.input_key=i.key where i.key in ({marks})""", batch))
    finally:
        db.close()
    if len(located) != len(keys) or any(row[3] is None or row[2] is None for row in located):
        raise ArtifactError("corrupt", "An eligible embedding input has no accepted vector location")
    position = {key: index for index, key in enumerate(keys)}
    matrix = np.empty((len(keys), DIMENSIONS), dtype="<f4")
    registry = store.shards()
    located.sort(key=lambda row: (row[1], row[2], row[3]))
    for (job, shard_id), group in groupby(located, key=lambda row: (row[1], row[2])):
        rows = list(group)
        shard = registry.get((job, shard_id))
        if shard is None:
            raise ArtifactError("corrupt", "A vector location references an unknown shard")
        ordered = store.shard_keys(shard)
        data = store.shard_matrix(shard)
        if any(not 0 <= row[3] < len(ordered) or ordered[row[3]] != row[0] for row in rows):
            raise ArtifactError("corrupt", "A vector offset disagrees with its shard mapping")
        block = np.asarray(data[[row[3] for row in rows]])
        matrix[[position[row[0]] for row in rows]] = block
        del data
    norms = np.sqrt(np.einsum("ij,ij->i", matrix, matrix, dtype=np.float64))
    if not np.isfinite(matrix).all() or np.any(np.abs(norms - 1.0) > UNIT_TOLERANCE):
        raise ArtifactError("corrupt", "Stored vectors violate the unit-norm contract")
    matrix.flags.writeable = False
    return DenseIndex(tuple(keys), matrix)


def dense_search(index: DenseIndex, query: np.ndarray, corpus: ScopedCorpus, *, depth: int) -> list[Hit]:
    """Exact cosine over the scope; each ranked embedding input expands to its first eligible chunk id."""
    if not index.keys:
        return []
    scores = np.empty(len(index.keys), dtype=np.float64)
    for start in range(0, len(index.keys), 2048):
        block = index.matrix[start:start + 2048].astype(np.float64)
        scores[start:start + 2048] = block @ query
    scores = np.clip(scores, -1.0, 1.0)
    order = sorted(range(len(index.keys)), key=lambda i: (-scores[i], index.keys[i]))[:depth]
    hits: list[Hit] = []
    for rank, i in enumerate(order, 1):
        chunk_id = corpus.by_input[index.keys[i]][0]
        info = corpus.chunks[chunk_id]
        hits.append(Hit(chunk_id, info.input_key, info.parent_id, "dense", rank, float(scores[i])))
    return hits


class DenseCache:
    """Thread-safe LRU of scoped vector matrices under a total byte cap."""

    def __init__(self, max_bytes: int) -> None:
        self.max_bytes = max_bytes
        self._items: OrderedDict[tuple, DenseIndex] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: tuple) -> DenseIndex | None:
        with self._lock:
            item = self._items.get(key)
            if item is not None:
                self._items.move_to_end(key)
            return item

    def put(self, key: tuple, index: DenseIndex) -> None:
        with self._lock:
            self._items[key] = index
            self._items.move_to_end(key)
            while len(self._items) > 1 and sum(i.nbytes for i in self._items.values()) > self.max_bytes:
                self._items.popitem(last=False)
