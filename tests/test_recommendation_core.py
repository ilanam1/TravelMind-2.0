from math import isfinite, log2, sqrt

import pytest
from pydantic import ValidationError

from backend.recommendations.evaluation import relevance_metrics, synthetic_evaluation
from backend.recommendations.features import (
    LEGACY_MAPPING_VERSION, MAPPING_VERSION, CatalogCandidate, FeatureEvidence, FeatureProfile, FeatureStatus,
    MappedFeature, map_features,
)
from backend.recommendations.preferences import INTERESTS, Interest, resolve_preferences
from backend.recommendations.ranking import (
    SCORING_VERSION, ComponentWeights, Constraints, RankingMethod, prepare_candidates, rank_candidates, recommend,
)


def candidate(poi_id="poi", category=None, distance=1.0, **overrides):
    return CatalogCandidate(**({
        "poi_id": poi_id, "name": poi_id, "latitude": 1.0, "longitude": 2.0, "distance_km": distance,
        "category": category, "country_code": None, "source_type": None, "osm_source_id": None, "wv_source_id": None,
    } | overrides))


def test_stable_interest_order_matches_migration():
    assert tuple(interest.value for interest in INTERESTS) == (
        "nature", "beaches", "history_culture", "museums_art", "food", "nightlife", "adventure", "shopping",
    )


@pytest.mark.parametrize("value", [-1, 6, 3.0, True, "5", None, float("nan"), float("inf"), float("-inf")])
def test_interest_weights_reject_invalid_input(value):
    with pytest.raises(ValidationError):
        resolve_preferences({"nature": value})


def test_unknown_interest_is_rejected_in_either_scope():
    with pytest.raises(ValidationError):
        resolve_preferences({"beach": 5})
    with pytest.raises(ValidationError):
        resolve_preferences({}, {"beach": 0})


@pytest.mark.parametrize(("global_values", "trip_values", "expected"), [
    (None, None, (0, "unspecified", 0, "unspecified")),
    ({"nature": 4}, None, (4, "global", 0, "unspecified")),
    (None, {"nature": 2}, (2, "trip", 0, "unspecified")),
    ({"nature": 5, "food": 2}, {"nature": 0}, (0, "trip", 2, "global")),
    ({"nature": 0}, {"food": 0}, (0, "global", 0, "trip")),
])
def test_preference_per_dimension_override_and_origin(global_values, trip_values, expected):
    resolved = resolve_preferences(global_values, trip_values)
    nature, _, _, _, food, *_ = resolved.interests
    assert (nature.weight, nature.origin, food.weight, food.origin) == expected
    assert resolved.vector == tuple(item.weight for item in resolved.interests)


@pytest.mark.parametrize("value", [-0.1, 0.0, 1.1, float("nan"), float("inf"), True])
def test_feature_strength_rejects_invalid_nonzero_evidence(value):
    with pytest.raises(ValidationError):
        MappedFeature(interest=Interest.FOOD, strength=value, evidence=FeatureEvidence(
            provider="curated", field="curated_label", value="fixture",
        ))


@pytest.mark.parametrize(("interest", "distance"), [
    (float("inf"), 0), (float("nan"), 0), (-0.1, 1.1), (0.3, 0.3), (True, 0), ("0.85", 0.15),
])
def test_invalid_component_weights(interest, distance):
    with pytest.raises(ValidationError):
        ComponentWeights(interest=interest, distance=distance)


@pytest.mark.parametrize("radius", [0, -1, float("nan"), float("inf"), 201, True])
def test_radius_must_be_finite_positive_and_within_catalog_limit(radius):
    with pytest.raises(ValidationError):
        Constraints(radius_km=radius)


@pytest.mark.parametrize(("listing", "category", "dimension"), [
    ("eat", "food_drink", Interest.FOOD), ("drink", "nightlife", Interest.NIGHTLIFE), ("buy", "shopping", Interest.SHOPPING),
])
def test_verified_catalog_listing_rules(listing, category, dimension):
    row = candidate(category=category, source_type="wikivoyage_only", wv_source_id="wv_01", listing_type=listing)
    profile = map_features(row, mapping_version=LEGACY_MAPPING_VERSION)
    assert profile.mapping_version == LEGACY_MAPPING_VERSION
    feature, = profile.features
    assert (feature.interest, feature.strength, feature.evidence.model_dump(exclude_none=True)) == (
        dimension, 0.9, {"provider": "wikivoyage", "field": "listing_type", "value": listing},
    )
    assert not profile.source_metadata_incomplete
    current = map_features(row)
    assert current.mapping_version == MAPPING_VERSION
    assert current.features == (() if listing == "drink" else profile.features)


def test_more_specific_osm_labels_combine_without_double_counting_and_conflict_is_visible():
    row = candidate(category="sightseeing", source_type="matched", osm_source_id="public_osm",
                    wv_source_id="public_wv", primary_category="nature",
                    travelmind_categories='["food_drink","nature","NATURE","food_drink"]', listing_type="drink")
    profile = map_features(row)
    assert tuple(feature.interest for feature in profile.features) == (Interest.NATURE, Interest.FOOD)
    assert [feature.evidence.field for feature in profile.features] == ["primary_category", "travelmind_categories"]
    assert profile.conflicting_sources and profile.vector[5] == 0
    agreeing = map_features(row.model_copy(update={"listing_type": "eat"}))
    assert agreeing.features == profile.features
    assert not agreeing.conflicting_sources


@pytest.mark.parametrize(("category", "listing", "status"), [
    ("sightseeing", "see", FeatureStatus.UNMAPPED),
    ("activities", "do", FeatureStatus.UNMAPPED),
    ("new_category", None, FeatureStatus.UNMAPPED),
    (None, None, FeatureStatus.INSUFFICIENT),
])
def test_unmapped_categories_and_missing_evidence_are_distinct(category, listing, status):
    row = candidate(category=category, source_type="wikivoyage_only", wv_source_id="public_wv" if listing else None,
                    listing_type=listing)
    profile = map_features(row)
    assert profile.status == status
    assert profile.vector == (0,) * 8
    assert profile.source_metadata_incomplete is (listing is None)


def test_unlinked_tags_cannot_supply_evidence_and_broad_fallback_is_distinct():
    matched = map_features(candidate(category="nature", primary_category="food_drink", listing_type="drink",
                                     source_type="matched", travelmind_categories='["food_drink"]'))
    assert matched.source_metadata_incomplete
    assert matched.features[0].interest == Interest.NATURE
    assert matched.features[0].evidence.provider == "integrated"
    assert matched.features[0].strength == 0.55
    malformed = map_features(candidate(category=None, source_type="osm_only", osm_source_id="fixture",
                                       travelmind_categories="{}"))
    assert malformed.status == FeatureStatus.INSUFFICIENT and malformed.source_metadata_incomplete


def test_cosine_exact_values_and_reconstructable_explanation():
    row = candidate(category="sightseeing", source_type="osm_only", osm_source_id="public_osm", primary_category="nature",
                    travelmind_categories='["nature","food_drink"]', distance=2)
    batch = recommend([row], Constraints(radius_km=5), global_preferences={"nature": 3, "food": 4})
    result, = batch.results
    expected = 7 / (5 * sqrt(2))
    assert result.interest_score == pytest.approx(expected)
    assert result.distance_score == pytest.approx(0.6)
    assert result.final_score == pytest.approx(100 * (0.85 * expected + 0.15 * 0.6))
    food, nature = result.matched_interests
    assert (food.interest, food.user_weight, food.feature_strength) == (Interest.FOOD, 4, 0.75)
    assert nature.contribution == pytest.approx(3 / (5 * sqrt(2)))
    assert sum(match.contribution for match in result.matched_interests) == pytest.approx(expected)
    assert result.scoring_version == SCORING_VERSION
    assert food.evidence == result.feature_profile.features[1].evidence
    assert Interest.HISTORY_CULTURE in result.unestablished_interests
    assert not result.interest_evidence_insufficient
    payload = result.model_dump_json()
    assert "public_osm" not in payload and '"osm_source_id"' not in payload
    assert all(word not in payload for word in ('"hours"', '"rating"', '"accessibility"', "tm:"))


def test_identical_orthogonal_and_unmapped_vectors_have_distinct_evidence():
    rows = [candidate("same", "nature"), candidate("orthogonal", "food_drink"), candidate("unknown", "sightseeing")]
    result = recommend(rows, Constraints(radius_km=5), global_preferences={"nature": 5}).results
    by_id = {item.poi_id: item for item in result}
    assert by_id["same"].interest_score == 1.0
    assert by_id["orthogonal"].interest_score == by_id["unknown"].interest_score == 0.0
    assert by_id["orthogonal"].feature_profile.status == FeatureStatus.MAPPED
    assert by_id["unknown"].feature_profile.status == FeatureStatus.UNMAPPED
    assert by_id["unknown"].final_score == pytest.approx(12.0)
    assert by_id["unknown"].personalized and not by_id["unknown"].matched_interests
    assert by_id["unknown"].interest_evidence_insufficient
    for item in result:
        assert isfinite(item.final_score) and 0 <= item.final_score <= 100


@pytest.mark.parametrize("weights", [None, {}, {"food": 0}])
def test_zero_vector_is_distance_only_for_every_requested_method(weights):
    for method in RankingMethod:
        batch = recommend([candidate("near", distance=0), candidate("boundary", distance=2)],
                          Constraints(radius_km=2), global_preferences=weights, method=method)
        assert batch.requested_method is method and batch.method is RankingMethod.DISTANCE
        assert [result.final_score for result in batch.results] == [100.0, 0.0]
        assert all(not result.personalized and not result.matched_interests for result in batch.results)


def test_all_methods_share_hard_filter_and_zero_weight_is_not_an_exclusion():
    rows = [
        candidate("keep", "nature", 1), candidate("unknown", distance=1), candidate("outside", distance=10.01),
        candidate("invalid_coords", latitude=float("nan")), candidate("sentinel", latitude=0, longitude=0),
        candidate("invalid_distance", distance=float("inf")), candidate("negative_distance", distance=-1),
        candidate("filtered", " FOOD_DRINK "), candidate("tm:osm:node"), candidate("border", distance=10),
    ]
    constraints = Constraints(radius_km=10, excluded_categories={"food_drink"})
    pool = prepare_candidates(rows, constraints)
    assert (pool.counts.invalid, pool.counts.outside_radius, pool.counts.excluded_category) == (5, 1, 1)
    for method in RankingMethod:
        result = rank_candidates(pool, resolve_preferences({"nature": 0, "food": 5}), method=method)
        assert {item.poi_id for item in result.results} == {"keep", "unknown", "border"}
    with pytest.raises(ValidationError):
        Constraints.model_validate({"radius_km": 10, "open_now": True})


def test_deterministic_deduplication_order_and_limits():
    same = candidate("a", "nature", 1)
    rows = [candidate("b", "nature", 1), same, same,
            candidate("conflict", "nature", 0), candidate("conflict", "food_drink", 0)]
    constraints = Constraints(radius_km=5)
    one = recommend(rows, constraints, global_preferences={"nature": 5}, limit=1)
    assert one == recommend(reversed(rows), constraints, global_preferences={"nature": 5}, limit=1)
    assert [item.poi_id for item in one.results] == ["a"]
    assert one.counts.duplicate_rows == 3 and one.counts.conflicting_ids == 1
    assert not recommend([], constraints).results
    with pytest.raises(ValueError):
        recommend(rows, constraints, limit=101)
    with pytest.raises(ValueError):
        recommend((same for _ in range(5001)), constraints)


def test_full_precision_and_configurable_weights_determine_rank():
    rows = [candidate("b-nearer", "food_drink", 1), candidate("a-farther", "nature", 1.0000000000001)]
    batch = recommend(rows, Constraints(radius_km=5), global_preferences={"nature": 5, "food": 5})
    assert [item.poi_id for item in batch.results] == ["b-nearer", "a-farther"]
    assert batch.results[0].final_score > batch.results[1].final_score
    assert round(batch.results[0].final_score, 4) == round(batch.results[1].final_score, 4)
    distance = recommend(rows, Constraints(radius_km=5), global_preferences={"nature": 5},
                        weights=ComponentWeights(interest=0, distance=1))
    assert distance.results[0].final_score == 80.0 and not distance.results[0].personalized


def test_unrounded_scores_take_precedence_over_distance_tie_break():
    evidence = FeatureEvidence(provider="curated", field="curated_label", value="fixture")

    def mapper(row):
        return FeatureProfile(status=FeatureStatus.MAPPED, features=(
            MappedFeature(interest=Interest.NATURE, strength=0.5, evidence=evidence),
            MappedFeature(interest=Interest.FOOD, strength=0.5 if row.poi_id == "far" else 0.50000001, evidence=evidence),
        ))

    pool = prepare_candidates([candidate("near", distance=1), candidate("far", distance=2)],
                              Constraints(radius_km=5), mapper=mapper)
    ranked = rank_candidates(pool, resolve_preferences({"nature": 5}),
                             weights=ComponentWeights(interest=1, distance=0)).results
    assert [item.poi_id for item in ranked] == ["far", "near"]
    assert ranked[0].final_score > ranked[1].final_score
    assert round(ranked[0].final_score, 4) == round(ranked[1].final_score, 4)


def test_nature_and_food_weights_change_personalized_but_not_binary_ranking():
    rows = [candidate("park", "nature", 2), candidate("cafe", "food_drink", 1)]
    constraints = Constraints(radius_km=5)
    pool = prepare_candidates(rows, constraints)
    nature = resolve_preferences({"nature": 5, "food": 1})
    food = resolve_preferences({"nature": 1, "food": 5})
    assert rank_candidates(pool, nature).results[0].poi_id == "park"
    assert rank_candidates(pool, food).results[0].poi_id == "cafe"
    binary = [rank_candidates(pool, profile, method=RankingMethod.UNWEIGHTED)
              for profile in (nature, food)]
    assert [[(item.poi_id, item.final_score) for item in batch.results] for batch in binary] == [
        [(item.poi_id, item.final_score) for item in binary[0].results]
    ] * 2


def test_controlled_history_and_museum_judgments_and_metric_formulas():
    outcome = synthetic_evaluation()
    assert outcome["comparisons"]["history"][RankingMethod.PERSONALIZED]["ids"][0] == "archive"
    assert outcome["comparisons"]["museums"][RankingMethod.PERSONALIZED]["ids"][0] == "gallery"
    for comparisons in outcome["comparisons"].values():
        assert len(comparisons) == 3
        assert all(row["constraint_violation_rate"] == 0 for row in comparisons.values())
    scores = relevance_metrics(["miss", "hit"], {"hit": 3}, k=2)
    assert scores["precision_at_k"] == 0.5 and scores["ndcg_at_k"] == pytest.approx(1 / log2(3))


def test_neutral_verified_highlights_stay_visible_without_overriding_preferences():
    rows = [candidate(f"food{i}", "food_drink", 0.1 * (i + 1)) for i in range(5)]
    rows += [candidate("landmark", "sightseeing", 6.0), candidate("club", "shopping", 0.05)]
    pool = prepare_candidates(rows, Constraints(radius_km=10))
    preferences = resolve_preferences({"food": 5})
    highlighted = frozenset({"landmark", "club"})
    order = [item.poi_id for item in rank_candidates(pool, preferences, limit=7, highlighted=highlighted).results]
    # Preference-matching results lead; the neutral landmark follows them; a contradicting highlight is not promoted.
    assert order[:3] == ["food0", "food1", "food2"] and order[3] == "landmark" and order.index("club") > 3
    assert [item.poi_id for item in rank_candidates(pool, preferences, limit=7).results].index("landmark") > 5
    # Without preferences verified highlights still lead.
    plain = [item.poi_id for item in rank_candidates(pool, resolve_preferences(), limit=7, highlighted=highlighted).results]
    assert set(plain[:2]) == {"landmark", "club"}
