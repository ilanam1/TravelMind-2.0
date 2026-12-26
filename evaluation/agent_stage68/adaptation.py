"""Offline ranking comparison with fixed pools and scripted ratings."""

import argparse
import json
from collections import Counter
from pathlib import Path

from backend.config import Settings
from backend.db import DuckDBQueryService
from backend.destinations import DestinationSearchService
from backend.recommendations.catalog import RecommendationCatalog
from backend.recommendations.features import CatalogCandidate
from backend.recommendations.learning import LEARNING_VERSION, learn_interests
from backend.recommendations.preferences import Interest, resolve_preferences
from backend.recommendations.ranking import MAX_RESULT_COUNT, Constraints, prepare_candidates, rank_candidates


def synthetic_pool():
    rows = (
        ("Cafe", "food_drink", 0.25), ("Local Market", "shopping", 0.6),
        ("Park", "nature", 1.0), ("Botanical Garden", "nature", 1.8),
        ("Nightclub", "nightlife", 0.2), ("Outlying Park", "nature", 4.5),
    )
    return tuple(CatalogCandidate(
        poi_id=f"osm:Fixture:node:{index}", name=name, category=category, primary_category=category,
        latitude=48.85, longitude=2.35, distance_km=distance, country_code="FR", source_type="osm_only",
        osm_source_id=f"Fixture:node:{index}", wv_source_id=None,
    ) for index, (name, category, distance) in enumerate(rows, 1))


def compare(pool, selected_ids, limit, interest=Interest.NATURE):
    profiles = {candidate.poi_id: profile for candidate, profile in pool.candidates}
    first, second = selected_ids
    scenarios = (
        ("A_baseline", (), True), ("B_after_feedback", ((first, 5), (second, 5)), True),
        ("C_disabled", ((first, 5), (second, 5)), False), ("D_corrected", ((first, 1), (second, 5)), True),
    )
    states = {}
    for key, feedback, enabled in scenarios:
        learned = learn_interests((rating, profiles[poi_id]) for poi_id, rating in feedback)
        preferences = resolve_preferences(learned_preferences=learned if enabled else ())
        batch = rank_candidates(pool, preferences, limit=len(pool.candidates))
        ranks = [
            {"poi_id": item.poi_id, "name": item.name, "rank": rank, "score": round(item.final_score, 6),
             "matched_interests": [m.interest for m in item.matched_interests]}
            for rank, item in enumerate(batch.results, 1)
        ]
        top = Counter(feature.interest for item in batch.results[:limit]
                      for feature in item.feature_profile.features)
        states[key] = {
            "enabled": enabled, "feedback": [{"poi_id": poi_id, "rating": rating} for poi_id, rating in feedback],
            "inferred": [{"interest": item.interest, "weight": item.weight, "feedback_count": item.feedback_count,
                          "directional_count": item.directional_count, "evidence_strength": item.evidence_strength,
                          "confidence": round(item.confidence, 6), "estimate": round(item.estimate, 6)} for item in learned],
            "effective": {item.interest: {"weight": item.weight, "origin": item.origin}
                          for item in preferences.interests},
            "top_k_interest_representation": dict(sorted(top.items())), "candidates": ranks,
        }
    baseline, adapted, disabled, corrected = states.values()
    assert baseline["candidates"] == disabled["candidates"] == corrected["candidates"]
    assert adapted["top_k_interest_representation"].get(interest, 0) > 0
    assert adapted["effective"][interest]["origin"] == "learned"
    return {"candidate_count": len(profiles), "top_k": limit, "target_interest": interest,
            "constraints": pool.constraints.model_dump(mode="json"), "states": states}


def run():
    constraints = Constraints(radius_km=3, excluded_categories={"nightlife"}, country_code="FR")
    synthetic = prepare_candidates(synthetic_pool(), constraints)
    result = compare(synthetic, ("osm:Fixture:node:3", "osm:Fixture:node:4"), 2)
    assert result["states"]["A_baseline"]["candidates"][0]["name"] == "Cafe"
    assert result["states"]["B_after_feedback"]["candidates"][0]["name"] == "Park"
    settings = Settings()
    output = {"algorithm": LEARNING_VERSION, "synthetic_fixture": result, "real_catalog_sanity": None}
    if settings.pois_path.is_file() and settings.geonames_path.is_file():
        db = DuckDBQueryService()
        paris = DestinationSearchService(db, settings.geonames_path).lookup("2988507")
        catalog = RecommendationCatalog(db, settings.pois_path)
        # Freeze retrieval before any scripted ratings.
        constraints = Constraints(radius_km=10, excluded_categories={"nightlife"}, country_code="FR")
        retrieved = catalog.retrieve(paris.latitude, paris.longitude, constraints, limit=MAX_RESULT_COUNT)
        pool = prepare_candidates(retrieved.candidates, constraints)
        food_by_strength = {}
        for poi, profile in pool.candidates:
            if len(profile.features) == 1 and profile.features[0].interest == Interest.FOOD:
                food_by_strength.setdefault(profile.features[0].strength, []).append(poi.poi_id)
        rated = next(ids[:2] for _, ids in sorted(food_by_strength.items(), reverse=True) if len(ids) >= 2)
        checked = compare(pool, rated, 10, Interest.FOOD)
        # Retain the top ranks and both rated entries from the larger fixed pool.
        for stage in checked["states"].values():
            stage["candidates"] = [row for row in stage["candidates"]
                                   if row["rank"] <= 10 or row["poi_id"] in rated]
        output["real_catalog_sanity"] = {"destination": paris.name, "geonameid": paris.geonameid,
                                         "evidence": "real catalog with scripted ratings", **checked}
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.output.write_text(json.dumps(run(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
