from collections import defaultdict
from collections.abc import Mapping, Sequence
from math import log2
from statistics import mean

QUALITY_METRICS = ("precision_at_k", "ndcg_at_k", "judged_pool_recall_at_k")


def judged_metrics(ids: Sequence[str], grades: Mapping[str, int | None], k: int) -> dict:
    """Score a ranking against a declared review pool with optional independent grades."""
    if type(k) is not int or k < 1:
        raise ValueError("K must be a positive integer.")
    if len(ids) != len(set(ids)):
        raise ValueError("A ranking contains duplicate catalog IDs.")
    if any(poi_id not in grades for poi_id in ids[:k]):
        raise ValueError("Top-K catalog IDs must belong to the judged-pool definition.")
    if any(grade is not None and (type(grade) is not int or not 0 <= grade <= 3) for grade in grades.values()):
        raise ValueError("Grades must be integers from 0 through 3, or unknown.")
    values = [grades[poi_id] for poi_id in ids[:k]]
    known_top = [value for value in values if value is not None]
    known_pool = [value for value in grades.values() if value is not None]
    fully_judged = bool(known_pool) and len(known_pool) == len(grades)
    can_score_top = bool(known_pool) and len(known_top) == len(values)
    relevant = sum(grade >= 2 for grade in known_pool)
    hits = sum(grade >= 2 for grade in known_top)
    ndcg = None
    if can_score_top and fully_judged:
        def dcg(labels: Sequence[int]) -> float:
            return sum((2 ** grade - 1) / log2(rank + 1) for rank, grade in enumerate(labels, start=1))

        ideal = dcg(sorted(known_pool, reverse=True)[:k])
        ndcg = dcg(known_top) / ideal if ideal else 0.0
    return {
        "returned_at_k": len(values),
        "judged_results": len(known_top),
        "unjudged_results": len(values) - len(known_top),
        "eligible_review_pairs": len(grades),
        "judged_pool_pairs": len(known_pool),
        "relevant_judged_pool_pairs": relevant,
        "judged_pool_complete": fully_judged,
        "precision_at_k": hits / k if can_score_top else None,
        "ndcg_at_k": ndcg,
        "judged_pool_recall_at_k": hits / relevant if can_score_top and relevant else None,
    }


def summarize_quality(rows: Sequence[dict]) -> dict:
    """Macro-average available scenario metrics and publish their denominators."""
    grouped = defaultdict(list)
    for row in rows:
        groups = ["all", *(row["interests"] or ["no_positive_preferences"])]
        for group in groups:
            grouped[group, row["pipeline"], row["k"]].append(row)
    summary = {}
    for (group, pipeline, k), items in sorted(grouped.items()):
        metrics = {}
        for metric in QUALITY_METRICS:
            values = [item[metric] for item in sorted(items, key=lambda item: item["scenario_id"])
                      if item[metric] is not None]
            metrics[metric] = {"mean": mean(values) if values else None, "valid_scenarios": len(values)}
        summary.setdefault(group, {}).setdefault(pipeline, {})[str(k)] = {
            "scenarios": len(items),
            "judged_results": sum(item["judged_results"] for item in items),
            "unjudged_results": sum(item["unjudged_results"] for item in items),
            **metrics,
        }
    return summary


def compare_lists(left: Sequence[dict], right: Sequence[dict], k: int) -> dict:
    left = left[:k]
    right = right[:k]
    a = {item["poi_id"]: item for item in left}
    b = {item["poi_id"]: item for item in right}
    common = sorted(a.keys() & b.keys())
    union = a.keys() | b.keys()
    return {
        "shared": len(common),
        "jaccard": len(common) / len(union) if union else None,
        "same_order": tuple(a) == tuple(b),
        "same_positions": sum(x == y for x, y in zip(a, b)),
        "mean_abs_delta_on_shared": {
            key: mean(abs(a[poi_id][key] - b[poi_id][key]) for poi_id in common) if common else None
            for key in ("interest_score", "distance_score", "final_score")
        },
    }
