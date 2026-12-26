from collections.abc import Callable, Iterable, Mapping
from collections import Counter
from dataclasses import dataclass
from enum import StrEnum
import re
from math import fsum, hypot, isclose, isfinite
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .features import CatalogCandidate, FeatureEvidence, FeatureProfile, category_key, map_features
from .preferences import INTERESTS, Interest, PreferenceOrigin, ResolvedPreferences, resolve_preferences


SCORING_VERSION = "interest-cosine-distance-v1"
DEFAULT_CANDIDATE_COUNT = 1_000
MAX_CANDIDATE_COUNT = 5_000
NEUTRAL_HIGHLIGHT_LIMIT = 3
NEUTRAL_HIGHLIGHT_ANCHOR = 3
DEFAULT_RESULT_COUNT = 20
MAX_RESULT_COUNT = 100
# Prominence is derived only from evidence already in the catalog snapshot: a Wikidata identifier (a public notability
# link) and a visit-oriented catalog category. It never changes the reported scores; it only orders results.
VISIT_CATEGORIES = frozenset({"sightseeing", "activities", "nature"})
BROWSING_PROMINENCE_POINTS = 110.0  # no stated interests: notable places lead, distance still orders within a level
PERSONALIZED_PROMINENCE_POINTS = 6.0  # stated interests: prominence only breaks near-ties


def _identifier(candidate: CatalogCandidate) -> str | None:
    value = (candidate.wikidata or "").strip()
    return value if re.fullmatch(r"Q[0-9]{1,12}", value) else None


def prominence_scores(candidates: Iterable[CatalogCandidate]) -> dict[str, float]:
    """0..1 per candidate from catalog evidence only, never from invented popularity numbers:
    0.2 visit-oriented category, 0.4 Wikidata identifier (public notability link), 0.2 the same entity is listed more than once
    in the pool (several Wikivoyage articles), 0.2 a listing of that entity carries opening hours or a price.
    A snapshot without a Wikidata column carries no notability evidence, so nothing is reordered for it."""
    pool = tuple(candidates)
    listings: dict[str, int] = Counter(identifier for item in pool if (identifier := _identifier(item)))
    informed = {identifier for item in pool if item.visit_info and (identifier := _identifier(item))}
    scores = {}
    for item in pool:
        identifier = _identifier(item)
        if item.wikidata is None:
            scores[item.poi_id] = 0.0
            continue
        scores[item.poi_id] = (0.2 * (category_key(item.category) in VISIT_CATEGORIES) + 0.4 * (identifier is not None)
                               + 0.2 * (identifier is not None and listings[identifier] > 1)
                               + 0.2 * bool(item.visit_info or (identifier in informed)))
    return scores


class Constraints(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    radius_km: float = Field(strict=True, gt=0, le=200, allow_inf_nan=False)
    excluded_categories: frozenset[str] = frozenset()
    included_categories: frozenset[str] = frozenset()
    country_code: str | None = Field(default=None, pattern=r"^[A-Z]{2}$")

    @field_validator("excluded_categories", "included_categories")
    @classmethod
    def normalize_categories(cls, values: frozenset[str]) -> frozenset[str]:
        normalized = frozenset(category_key(item) for item in values)
        if "" in normalized:
            raise ValueError("Category filters must name a catalog category.")
        return normalized


class ComponentWeights(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    interest: float = Field(0.85, strict=True, ge=0, le=1, allow_inf_nan=False)
    distance: float = Field(0.15, strict=True, ge=0, le=1, allow_inf_nan=False)

    @model_validator(mode="after")
    def check_sum(self) -> Self:
        if not isclose(fsum((self.interest, self.distance)), 1, rel_tol=0, abs_tol=1e-12):
            raise ValueError("Ranking weights must sum to one.")
        return self


class RankingMethod(StrEnum):
    DISTANCE = "distance"
    UNWEIGHTED = "unweighted"
    PERSONALIZED = "personalized"


@dataclass(frozen=True)
class FilterCounts:
    input_count: int
    invalid: int
    outside_radius: int
    excluded_category: int
    duplicate_rows: int
    conflicting_ids: int


def filter_candidates(
    candidates: Iterable[CatalogCandidate], constraints: Constraints,
) -> tuple[tuple[CatalogCandidate, ...], FilterCounts]:
    kept: dict[str, CatalogCandidate] = {}
    conflicts: set[str] = set()
    count = invalid = outside = excluded = duplicates = 0
    for candidate in candidates:
        count += 1
        if count > MAX_CANDIDATE_COUNT:
            raise ValueError(f"Rank at most {MAX_CANDIDATE_COUNT} candidates at a time.")
        if (
            not candidate.poi_id.strip() or candidate.poi_id.strip().lower().startswith("tm:")
            or not candidate.name.strip()
            or not valid_coordinates(candidate.latitude, candidate.longitude)
            or not isfinite(candidate.distance_km) or candidate.distance_km < 0
        ):
            invalid += 1
        elif candidate.distance_km > constraints.radius_km:
            outside += 1
        elif constraints.country_code is not None and candidate.country_code != constraints.country_code:
            outside += 1
        elif (category_key(candidate.category) in constraints.excluded_categories
              or (constraints.included_categories and category_key(candidate.category) not in constraints.included_categories)):
            excluded += 1
        elif candidate.poi_id in conflicts:
            duplicates += 1
        elif candidate.poi_id not in kept:
            kept[candidate.poi_id] = candidate
        elif kept[candidate.poi_id] == candidate:
            duplicates += 1
        else:
            # Drop all remaining eligible versions of a conflicting ID. Never merge metadata.
            del kept[candidate.poi_id]
            conflicts.add(candidate.poi_id)
            duplicates += 2
    return tuple(kept.values()), FilterCounts(count, invalid, outside, excluded, duplicates, len(conflicts))


def valid_coordinates(latitude: float, longitude: float) -> bool:
    return (
        isfinite(latitude) and isfinite(longitude) and -90 <= latitude <= 90
        and -180 <= longitude <= 180 and (latitude, longitude) != (0, 0)
    )


@dataclass(frozen=True)
class PreparedPool:
    candidates: tuple[tuple[CatalogCandidate, FeatureProfile], ...]
    constraints: Constraints
    counts: FilterCounts


def prepare_candidates(
    candidates: Iterable[CatalogCandidate], constraints: Constraints,
    *, mapper: Callable[[CatalogCandidate], FeatureProfile] = map_features,
) -> PreparedPool:
    filtered, counts = filter_candidates(candidates, constraints)
    return PreparedPool(tuple((candidate, mapper(candidate)) for candidate in filtered), constraints, counts)


class MatchedInterest(BaseModel):
    model_config = ConfigDict(frozen=True)
    interest: Interest
    user_weight: int
    feature_strength: float
    contribution: float
    evidence: FeatureEvidence
    preference_origin: PreferenceOrigin | None = None


class Recommendation(BaseModel):
    model_config = ConfigDict(frozen=True)
    poi_id: str
    name: str
    latitude: float
    longitude: float
    distance_km: float
    category: str | None
    country_code: str | None
    final_score: float
    interest_score: float
    distance_score: float
    ranking_method: RankingMethod
    personalized: bool
    matched_interests: tuple[MatchedInterest, ...]
    feature_profile: FeatureProfile
    unestablished_interests: tuple[Interest, ...]
    interest_evidence_insufficient: bool
    local_name: str | None = None
    merged_poi_ids: tuple[str, ...] = ()
    aliases: tuple[str, ...] = ()
    scoring_version: str = SCORING_VERSION


@dataclass(frozen=True)
class RecommendationBatch:
    preferences: ResolvedPreferences
    counts: FilterCounts
    requested_method: RankingMethod
    method: RankingMethod
    applied_weights: ComponentWeights
    results: tuple[Recommendation, ...]
    interest_coverage: tuple[tuple[Interest, int], ...]
    unsupported_interests: tuple[Interest, ...]
    personalization_available: bool
    learned_ranking_adjusted: bool = False


def _cosine_contributions(
    user_vector: tuple[int, ...], poi_vector: tuple[float, ...],
) -> tuple[float, ...]:
    user_norm, poi_norm = hypot(*user_vector), hypot(*poi_vector)
    if not user_norm or not poi_norm:
        return (0.0,) * len(INTERESTS)
    return tuple(
        (user / user_norm) * (feature / poi_norm) for user, feature in zip(user_vector, poi_vector, strict=True)
    )


def rank_candidates(
    pool: PreparedPool, preferences: ResolvedPreferences, *,
    method: RankingMethod = RankingMethod.PERSONALIZED,
    weights: ComponentWeights = ComponentWeights(),
    limit: int = DEFAULT_RESULT_COUNT,
    moderate_learned: bool = False,
    highlighted: frozenset[str] = frozenset(),
) -> RecommendationBatch:
    if type(limit) is not int or not 1 <= limit <= MAX_RESULT_COUNT:
        raise ValueError(f"Return between 1 and {MAX_RESULT_COUNT} recommendations.")
    requested = RankingMethod(method)
    user = preferences.vector
    requested_interests = tuple(interest for interest, weight in zip(INTERESTS, user, strict=True) if weight)
    found = Counter(feature.interest for _, profile in pool.candidates for feature in profile.features)
    interest_coverage = tuple((interest, found[interest]) for interest in requested_interests)
    unsupported = tuple(interest for interest, count in interest_coverage if not count)
    personalization_available = any(count for _, count in interest_coverage)
    effective = requested if any(user) else RankingMethod.DISTANCE
    if effective == RankingMethod.DISTANCE:
        applied = ComponentWeights(interest=0, distance=1)
    elif effective == RankingMethod.UNWEIGHTED:
        applied = ComponentWeights(interest=1, distance=0)
    else:
        applied = weights

    similarity_user = tuple(int(value > 0) for value in user) if effective == RankingMethod.UNWEIGHTED else user
    adjusted = moderate_learned and effective == RankingMethod.PERSONALIZED and any(
        item.origin == "learned" and item.weight > 0 and found[item.interest] for item in preferences.interests
    )
    learned_confidence = tuple(
        (item.confidence or 0.0) if item.origin == "learned" and item.weight > 0 and found[item.interest] else 0.0
        for item in preferences.interests
    )
    explicit = tuple(item.weight if item.origin != "learned" else 0 for item in preferences.interests)
    learned = tuple(item.weight if confidence else 0
                    for item, confidence in zip(preferences.interests, learned_confidence, strict=True))
    learned_share = 0.35 if any(explicit) else 1.0
    explicit_share = 1.0 - learned_share * max(learned_confidence)
    ranked = []
    for candidate, profile in pool.candidates:
        vector = profile.vector
        if effective == RankingMethod.UNWEIGHTED:
            contributions = _cosine_contributions(similarity_user, tuple(float(value > 0) for value in vector))
        elif adjusted:
            contributions = tuple(
                explicit_share * stated + learned_share * confidence * inferred
                for stated, inferred, confidence in zip(
                    _cosine_contributions(explicit, vector),
                    _cosine_contributions(learned, vector), learned_confidence, strict=True,
                )
            )
        elif effective == RankingMethod.PERSONALIZED:
            contributions = _cosine_contributions(user, vector)
        else:
            contributions = (0.0,) * len(INTERESTS)
        interest_score = min(1.0, fsum(contributions))
        distance_score = max(0.0, 1.0 - candidate.distance_km / pool.constraints.radius_km)
        final_score = min(100.0, 100 * fsum((applied.interest * interest_score, applied.distance * distance_score)))
        ranked.append((final_score, candidate, profile, interest_score, distance_score, contributions))
    highlights_first = not any(user) and requested == RankingMethod.PERSONALIZED
    # An explicit distance request is honoured as is. Without stated interests the browsing order favours prominent places;
    # with interests the stated preferences lead and prominence only separates near-equal scores.
    stated = any(item.origin != "unspecified" for item in preferences.interests)  # an explicit zero is a statement too
    points = (0.0 if requested == RankingMethod.DISTANCE
              else (0.0 if stated else BROWSING_PROMINENCE_POINTS) if effective == RankingMethod.DISTANCE
              else PERSONALIZED_PROMINENCE_POINTS)
    notable = prominence_scores(candidate for candidate, _ in pool.candidates) if points else {}
    ranked.sort(key=lambda entry: (not (highlights_first and entry[1].poi_id in highlighted),
                                   -(entry[0] + points * notable.get(entry[1].poi_id, 0.0)), entry[1].distance_km, entry[1].poi_id))
    if highlighted and any(user) and requested != RankingMethod.DISTANCE:
        strongest = {index for index, weight in enumerate(user) if weight == max(user)}
        featured = [entry for entry in ranked if entry[1].poi_id in highlighted
                    and any(entry[5][index] > 0 for index in strongest)][:3]
        featured_ids = {entry[1].poi_id for entry in featured}
        ranked = [*featured, *(entry for entry in ranked if entry[1].poi_id not in featured_ids)]
        # A verified highlight with no interest evidence either way neither matches nor contradicts the stated
        # preferences. Keep it visible just after the leading preference-driven results instead of dropping it.
        neutral = [entry for entry in ranked if entry[1].poi_id in highlighted and not any(entry[2].vector)
                   and entry[1].poi_id not in featured_ids][:NEUTRAL_HIGHLIGHT_LIMIT]
        if neutral:
            neutral_ids = {entry[1].poi_id for entry in neutral}
            rest = [entry for entry in ranked if entry[1].poi_id not in neutral_ids]
            ranked = [*rest[:NEUTRAL_HIGHLIGHT_ANCHOR], *neutral, *rest[NEUTRAL_HIGHLIGHT_ANCHOR:]]

    if adjusted and limit > 1 and len(pool.constraints.included_categories) != 1:
        # Reserve space for alternatives only when one learned interest drives repeated results.
        selected, deferred = [], []
        counts = Counter()
        for entry in ranked:
            contributions = entry[-1]
            leading = max(range(len(INTERESTS)), key=contributions.__getitem__)
            if learned_confidence[leading] and contributions[leading] > 0:
                counts[leading] += 1
                if counts[leading] > (limit + 1) // 2:
                    deferred.append(entry)
                    continue
            selected.append(entry)
            if len(selected) == limit:
                break
        ranked = selected + deferred

    results = []
    for score, candidate, profile, interest_score, distance_score, contributions in ranked[:limit]:
        mapped = {feature.interest: feature for feature in profile.features}
        unestablished = tuple(interest for interest in INTERESTS if interest not in mapped)
        matched = [
            MatchedInterest(
                interest=interest, user_weight=user[index], feature_strength=mapped[interest].strength,
                contribution=contributions[index], evidence=mapped[interest].evidence,
                preference_origin=preferences.interests[index].origin,
            )
            for index, interest in enumerate(INTERESTS) if contributions[index] > 0
        ]
        matched.sort(key=lambda match: -match.contribution)
        results.append(Recommendation(
            poi_id=candidate.poi_id, name=candidate.name, latitude=candidate.latitude, longitude=candidate.longitude,
            distance_km=candidate.distance_km, category=candidate.category, country_code=candidate.country_code,
            final_score=score, interest_score=interest_score, distance_score=distance_score,
            ranking_method=effective, personalized=applied.interest > 0 and personalization_available,
            matched_interests=tuple(matched), feature_profile=profile,
            unestablished_interests=unestablished,
            interest_evidence_insufficient=any(weight > 0 and interest not in mapped
                                               for weight, interest in zip(user, INTERESTS, strict=True)),
        ))
    return RecommendationBatch(
        preferences, pool.counts, requested, effective, applied, tuple(results),
        interest_coverage, unsupported, personalization_available, adjusted,
    )


def recommend(
    candidates: Iterable[CatalogCandidate], constraints: Constraints, *,
    global_preferences: Mapping[Interest | str, int] | None = None,
    trip_preferences: Mapping[Interest | str, int] | None = None,
    method: RankingMethod = RankingMethod.PERSONALIZED,
    weights: ComponentWeights = ComponentWeights(),
    limit: int = DEFAULT_RESULT_COUNT,
) -> RecommendationBatch:
    preferences = resolve_preferences(global_preferences, trip_preferences)
    return rank_candidates(prepare_candidates(candidates, constraints), preferences,
                           method=method, weights=weights, limit=limit)
