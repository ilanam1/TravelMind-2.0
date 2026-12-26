from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import Field, TypeAdapter


class Interest(StrEnum):
    NATURE = "nature"
    BEACHES = "beaches"
    HISTORY_CULTURE = "history_culture"
    MUSEUMS_ART = "museums_art"
    FOOD = "food"
    NIGHTLIFE = "nightlife"
    ADVENTURE = "adventure"
    SHOPPING = "shopping"


INTERESTS = tuple(Interest)
Weight = Annotated[int, Field(strict=True, ge=0, le=5)]
PREFERENCES = TypeAdapter(dict[Interest, Weight])
PreferenceOrigin = Literal["temporary", "trip", "global", "learned", "unspecified"]


@dataclass(frozen=True)
class LearnedInterest:
    interest: Interest
    weight: Weight | None
    feedback_count: int
    directional_count: int
    evidence_strength: float
    confidence: float
    estimate: float


@dataclass(frozen=True)
class ResolvedInterest:
    interest: Interest
    weight: int
    origin: PreferenceOrigin
    supporting_feedback_count: int | None = None
    confidence: float | None = None


@dataclass(frozen=True)
class ResolvedPreferences:
    interests: tuple[ResolvedInterest, ...]

    @property
    def vector(self) -> tuple[int, ...]:
        return tuple(item.weight for item in self.interests)


def resolve_preferences(
    global_preferences: Mapping[Interest | str, int] | None = None,
    trip_preferences: Mapping[Interest | str, int] | None = None,
    *, temporary_preferences: Mapping[Interest | str, int] | None = None,
    learned_preferences: tuple[LearnedInterest, ...] = (),
) -> ResolvedPreferences:
    global_values = {} if global_preferences is None else PREFERENCES.validate_python(global_preferences)
    trip_values = {} if trip_preferences is None else PREFERENCES.validate_python(trip_preferences)
    temporary = {} if temporary_preferences is None else PREFERENCES.validate_python(temporary_preferences)
    learned = {item.interest: item for item in learned_preferences if item.weight is not None}
    resolved = []
    for interest in INTERESTS:
        if interest in temporary:
            resolved.append(ResolvedInterest(interest, temporary[interest], "temporary"))
        elif interest in trip_values:
            resolved.append(ResolvedInterest(interest, trip_values[interest], "trip"))
        elif interest in global_values:
            resolved.append(ResolvedInterest(interest, global_values[interest], "global"))
        elif (inferred := learned.get(interest)) is not None:
            resolved.append(ResolvedInterest(interest, inferred.weight, "learned",
                                             inferred.feedback_count, inferred.confidence))
        else:
            resolved.append(ResolvedInterest(interest, 0, "unspecified"))
    return ResolvedPreferences(tuple(resolved))
