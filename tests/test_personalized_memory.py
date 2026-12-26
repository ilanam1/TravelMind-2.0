import pytest
from pydantic import ValidationError

from backend.personalized_memory import FeedbackRequest
from backend.recommendations.features import FeatureEvidence, FeatureProfile, MappedFeature
from backend.recommendations.learning import learn_interests
from backend.recommendations.preferences import Interest, resolve_preferences


def profile(*interests, strength=0.75):
    features = tuple(MappedFeature(
        interest=interest, strength=strength,
        evidence=FeatureEvidence(provider="curated", field="curated_label", value=interest),
    ) for interest in interests)
    return FeatureProfile(features=features, status="mapped") if features else FeatureProfile()


def test_cold_start_and_missing_features():
    assert learn_interests([]) == ()
    assert learn_interests([(5, profile()), (1, profile())]) == ()
    assert all(item.origin == "unspecified" for item in resolve_preferences().interests)


def test_sparse_and_neutral_evidence():
    nature = profile(Interest.NATURE)
    single, = learn_interests([(5, nature)])
    neutral, = learn_interests([(5, nature), (3, nature)])
    assert single.weight is None and single.confidence == pytest.approx(0.75 / 2.75)
    assert neutral.weight is None and neutral.directional_count == 1 and neutral.feedback_count == 2
    assert 0 < neutral.estimate < single.estimate
    below_threshold, = learn_interests([(5, profile(Interest.NATURE, strength=0.4))] * 2)
    assert below_threshold.directional_count == 2 and below_threshold.weight is None


def test_direction_feature_strength_bounds_and_correction():
    nature = profile(Interest.NATURE)
    positive, = learn_interests([(5, nature), (5, nature)])
    corrected, = learn_interests([(5, nature), (1, nature)])
    negative, = learn_interests([(1, nature), (2, nature)])
    bounded, = learn_interests([(5, nature)] * 1000)
    assert positive.weight == 2 and positive.confidence == pytest.approx(1.5 / 3.5)
    assert corrected.weight == 0 and corrected.estimate == 0 and corrected.feedback_count == 2
    assert negative.weight == 0 and -1 < negative.estimate < 0
    assert bounded.weight == 5 and 0 <= bounded.confidence < 1
    with pytest.raises(ValueError, match="integer rating"):
        learn_interests([(100, nature)])


def test_multiple_features_and_explicit_precedence():
    mixed = profile(Interest.NATURE, Interest.FOOD)
    learned = learn_interests([(5, mixed), (4, mixed)])
    assert {item.interest for item in learned} == {Interest.NATURE, Interest.FOOD}
    assert all(item.feedback_count == 2 for item in learned)

    def effective(**kwargs):
        return {item.interest: item for item in resolve_preferences(learned_preferences=learned, **kwargs).interests}

    assert effective()["nature"].origin == "learned"
    assert effective()["nightlife"].origin == "unspecified"
    assert effective()["nature"].supporting_feedback_count == 2
    global_zero = effective(global_preferences={"nature": 0})["nature"]
    trip_zero = effective(global_preferences={"nature": 5}, trip_preferences={"nature": 0})["nature"]
    temporary_zero = effective(global_preferences={"nature": 5}, trip_preferences={"nature": 1},
                               temporary_preferences={"nature": 0})["nature"]
    assert [(item.weight, item.origin) for item in (global_zero, trip_zero, temporary_zero)] == [
        (0, "global"), (0, "trip"), (0, "temporary"),
    ]
    assert all(item.confidence is None for item in (global_zero, trip_zero, temporary_zero))


@pytest.mark.parametrize("override", [
    {"rating": 0}, {"rating": 6}, {"rating": True}, {"rating": "5"},
    {"user_id": "foreign"}, {"feature_profile": {"nature": 1}}, {"visited": True},
])
def test_feedback_rejects_invalid_ratings_and_client_provenance(override):
    with pytest.raises(ValidationError):
        FeedbackRequest.model_validate({
            "revision": "00000000-0000-0000-0000-000000000000", "poi_id": "osm:Fixture:node:1", "rating": 5,
        } | override)
