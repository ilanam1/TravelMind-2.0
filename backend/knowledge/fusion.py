"""Reciprocal Rank Fusion, adapted from ``evaluation/geographic_hybrid/retrieval.py::fuse`` (accepted Stage 6.6C.4C).

Preserved: exact rational RRF arithmetic (``weight / (k + rank)`` summed over channels), ascending chunk id as the
tie-break, one evidence slot per distinct embedding input (exact-duplicate text) and per source parent. New and
documented: the per-parent cap is configurable (default 1, the historical value) and an optional ``entity`` channel.

The fusion score is a rank-based heuristic, not a calibrated relevance probability: it must not be thresholded as one.
"""

from dataclasses import dataclass, field
from fractions import Fraction

WEIGHTS = {"lexical": 1, "dense": 1, "entity": 1}


@dataclass(frozen=True)
class Hit:
    chunk_id: str
    input_key: str
    parent_id: str
    channel: str
    rank: int
    score: float


@dataclass(frozen=True)
class Fused:
    chunk_id: str
    input_key: str
    parent_id: str
    score: float
    channels: dict[str, tuple[int, float]] = field(default_factory=dict)   # channel -> (rank, raw score)


def fuse(channels: dict[str, list[Hit]], *, rrf_k: int, limit: int, max_per_parent: int = 1,
         max_per_input: int = 1) -> list[Fused]:
    if rrf_k < 1 or limit < 1 or max_per_parent < 1 or max_per_input < 1:
        raise ValueError("Invalid fusion limits")
    grouped: dict[str, list[Hit]] = {}
    for name, hits in channels.items():
        if name not in WEIGHTS:
            raise ValueError("Unknown fusion channel")
        seen: set[str] = set()
        for hit in hits:
            if hit.channel != name or hit.rank < 1 or hit.chunk_id in seen:
                raise ValueError("Invalid channel ranking")
            seen.add(hit.chunk_id)
            grouped.setdefault(hit.chunk_id, []).append(hit)
    scored = []
    for chunk_id, hits in grouped.items():
        first = hits[0]
        if any((h.input_key, h.parent_id) != (first.input_key, first.parent_id) for h in hits):
            raise ValueError("Channels disagree on occurrence identity")
        total = sum(Fraction(WEIGHTS[h.channel], rrf_k + h.rank) for h in hits)
        scored.append((-total, chunk_id, hits))
    inputs: dict[str, int] = {}
    parents: dict[str, int] = {}
    selected: list[Fused] = []
    for negative, chunk_id, hits in sorted(scored, key=lambda item: (item[0], item[1])):
        key, parent = hits[0].input_key, hits[0].parent_id
        if inputs.get(key, 0) >= max_per_input or parents.get(parent, 0) >= max_per_parent:
            continue
        inputs[key] = inputs.get(key, 0) + 1
        parents[parent] = parents.get(parent, 0) + 1
        selected.append(Fused(chunk_id, key, parent, float(-negative), {h.channel: (h.rank, h.score) for h in hits}))
        if len(selected) == limit:
            break
    return selected
