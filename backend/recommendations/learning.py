from collections import defaultdict
from collections.abc import Iterable
from math import floor, fsum

from .features import FeatureProfile
from .preferences import INTERESTS, Interest, LearnedInterest

LEARNING_VERSION = "weighted-rating-shrinkage-v1"
PRIOR_STRENGTH = 2.0
MIN_DIRECTIONAL_RATINGS = 2
MIN_FEATURE_STRENGTH = 1.0


def learn_interests(ratings: Iterable[tuple[int, FeatureProfile]]) -> tuple[LearnedInterest, ...]:
    """Project the latest explicit rating for each effective POI into interest weights."""
    evidence: dict[Interest, list[tuple[float, float]]] = defaultdict(list)
    for rating, profile in ratings:
        if type(rating) is not int or not 1 <= rating <= 5:
            raise ValueError("Use an integer rating between 1 and 5.")
        signal = (rating - 3) / 2
        for feature in profile.features:
            evidence[feature.interest].append((feature.strength, signal))

    learned = []
    for interest in INTERESTS:
        if not (observations := evidence.get(interest)):
            continue
        strength = fsum(weight for weight, _ in observations)
        signed = fsum(weight * signal for weight, signal in observations)
        directional_count = sum(signal != 0 for _, signal in observations)
        estimate = signed / (strength + PRIOR_STRENGTH)
        confidence = strength / (strength + PRIOR_STRENGTH)
        weight = None
        if directional_count >= MIN_DIRECTIONAL_RATINGS and strength >= MIN_FEATURE_STRENGTH:
            weight = floor(5 * max(0.0, estimate) + 0.5)
        learned.append(LearnedInterest(interest, weight, len(observations), directional_count,
                                       strength, confidence, estimate))
    return tuple(learned)
