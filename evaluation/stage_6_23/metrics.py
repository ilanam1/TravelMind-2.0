"""Offline metrics for the Stage 6.23C retrieval-quality evaluation (pure functions; no I/O, no network, no embeddings).

Inputs are plain structures so the same code can score synthetic fixtures today and a judged cohort later.
``ranked`` is the ordered list of returned passage ids; ``grades`` maps passage id -> graded relevance (0 irrelevant,
1 partially relevant, 2 relevant); ``pool`` is the set of judged ids (recall on a judged pool is NOT corpus-wide recall).
"""

import math
from statistics import median


def hit_at_k(ranked, grades, k: int) -> float:
    return float(any(grades.get(p, 0) >= 1 for p in ranked[:k]))


def reciprocal_rank(ranked, grades, k: int = 10) -> float:
    for index, passage in enumerate(ranked[:k], 1):
        if grades.get(passage, 0) >= 1:
            return 1.0 / index
    return 0.0


def pool_recall_at_k(ranked, grades, k: int) -> float | None:
    """Fraction of the judged relevant (grade >= 1) passages retrieved in the top k; None without judged positives."""
    relevant = {p for p, g in grades.items() if g >= 1}
    return len(relevant & set(ranked[:k])) / len(relevant) if relevant else None


def ndcg_at_k(ranked, grades, k: int) -> float | None:
    gains = [grades.get(p, 0) for p in ranked[:k]]
    ideal = sorted(grades.values(), reverse=True)[:k]
    discount = lambda values: sum((2 ** g - 1) / math.log2(i + 2) for i, g in enumerate(values))  # noqa: E731
    best = discount(ideal)
    return discount(gains) / best if best else None


def wrong_destination_rate(results) -> float:
    """Share of returned passages outside the verified scope; a hard zero for the scoped retriever."""
    total = sum(len(r["passages"]) for r in results)
    wrong = sum(1 for r in results for p in r["passages"] if not p["in_scope"])
    return wrong / total if total else 0.0


def empty_result_rate(results) -> float:
    return sum(1 for r in results if not r["passages"]) / len(results) if results else 0.0


def destination_coverage(results) -> float:
    """Share of requested destinations whose scope resolved (status is not scope_unresolved)."""
    return sum(1 for r in results if r["status"] != "scope_unresolved") / len(results) if results else 0.0


def latency_summary(milliseconds) -> dict:
    values = sorted(milliseconds)
    if not values:
        return {}
    pick = lambda q: values[min(len(values) - 1, math.ceil(q * len(values)) - 1)]  # noqa: E731
    return {"n": len(values), "median_ms": median(values), "p95_ms": pick(0.95), "max_ms": values[-1]}


def summarize(cases) -> dict:
    """``cases``: dicts with ranked, grades, status, passages (+in_scope), expected_status, latency_ms, kind."""
    positives = [c for c in cases if c["kind"] == "positive"]
    quality = lambda fn: [v for v in (fn(c) for c in positives) if v is not None]  # noqa: E731
    mean = lambda values: sum(values) / len(values) if values else None  # noqa: E731
    expected_empty = [c for c in cases if c["expected_status"] == "no_evidence"]
    return {
        "positive_intents": len(positives),
        "hit_at_5": mean([hit_at_k(c["ranked"], c["grades"], 5) for c in positives]),
        "hit_at_10": mean([hit_at_k(c["ranked"], c["grades"], 10) for c in positives]),
        "mrr_at_10": mean([reciprocal_rank(c["ranked"], c["grades"]) for c in positives]),
        "pool_recall_at_10": mean(quality(lambda c: pool_recall_at_k(c["ranked"], c["grades"], 10))),
        "ndcg_at_10": mean(quality(lambda c: ndcg_at_k(c["ranked"], c["grades"], 10))),
        "wrong_destination_rate": wrong_destination_rate(cases),
        "empty_result_rate_positive": empty_result_rate(positives),
        "correct_no_evidence_rate": (sum(1 for c in expected_empty if c["status"] == "no_evidence") / len(expected_empty)
                                     if expected_empty else None),
        "destination_coverage": destination_coverage(cases),
        "latency": latency_summary([c["latency_ms"] for c in cases]),
    }
