"""Compare the accepted ranker and bounded learned-ranking policy on a fixed fixture."""

import json
from collections import Counter
from pathlib import Path

from backend.recommendations.learning import learn_interests
from backend.recommendations.preferences import resolve_preferences
from backend.recommendations.ranking import Constraints, prepare_candidates, rank_candidates

from .adaptation import synthetic_pool


def compare():
    cafe, market, park, garden, nightclub, far = synthetic_pool()
    shops = tuple(market.model_copy(update={
        "poi_id": f"osm:Fixture:node:{100 + index}", "osm_source_id": f"Fixture:node:{100 + index}",
        "name": f"Shop {index}", "distance_km": index / 10,
    }) for index in range(1, 7))
    candidates = (cafe, park, garden, nightclub, far, *shops)
    constraints = Constraints(radius_km=3, excluded_categories={"nightlife"})
    broad = prepare_candidates(candidates, constraints)
    focused = prepare_candidates(candidates, constraints.model_copy(update={"included_categories": frozenset({"shopping"})}))
    profiles = {poi.poi_id: profile for poi, profile in broad.candidates}
    answers = {"radius_km": constraints.radius_km, "exclusions": sorted(constraints.excluded_categories),
               "rated_shop_ids": [poi.poi_id for poi in shops[:2]], "fixed_broad_pool_size": len(broad.candidates)}
    for name, ratings, explicit, pool in (
        ("mixed", (5, 5), {"nature": 1}, broad), ("disabled", (), {"nature": 1}, broad),
        ("corrected", (1, 5), {"nature": 1}, broad), ("learned_only_broad", (5, 5), {}, broad),
        ("shopping_only", (5, 5), {}, focused),
    ):
        learned = learn_interests((rating, profiles[poi.poi_id]) for rating, poi in zip(ratings, shops))
        resolved = resolve_preferences(explicit, learned_preferences=learned)
        outputs = {}
        for flag in (False, True):
            batch = rank_candidates(pool, resolved, limit=4, moderate_learned=flag)
            results = batch.results
            outputs["after" if flag else "before"] = {
                "categories": dict(Counter(item.category for item in results)),
                "category_count": len({item.category for item in results}),
                "learned_matches": sum(any(match.preference_origin == "learned" for match in item.matched_interests)
                                       for item in results),
                "explicit_matches": sum(any(match.preference_origin == "global" for match in item.matched_interests)
                                        for item in results),
                "results": [{"rank": index, "name": item.name, "category": item.category,
                             "score": round(item.final_score, 6)} for index, item in enumerate(results, 1)],
            }
        answers[name] = {"ratings": ratings, "explicit_weights": explicit,
                         "learned": [{"interest": item.interest, "weight": item.weight,
                                      "confidence": round(item.confidence, 6)} for item in learned], **outputs}
    return answers


if __name__ == "__main__":
    Path(__file__).with_name("ranking-diversity-comparison.json").write_text(
        json.dumps(compare(), indent=2) + "\n", encoding="utf-8",
    )
