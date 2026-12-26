from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..preference_store import PreferencePatch
from ..recommendation_api import CatalogCategory, RecommendationRanking
from ..recommendations.preferences import INTERESTS, Interest, Weight

PreferenceScope = Literal["global", "trip", "temporary"]
InterestLevel = Literal["dislike", "like", "strong_like", "clear"]
LEVEL_WEIGHTS = {"dislike": 0, "like": 3, "strong_like": 5}

PREFERENCE_TOOL = "propose_preference_changes"
RECOMMENDATION_TOOL = "recommend_trip_pois"
PERSONALIZATION_TOOLS = {PREFERENCE_TOOL, RECOMMENDATION_TOOL}


class InterestChoice(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    interest: Annotated[Interest, Field(strict=False)]
    level: InterestLevel


class PreferenceArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    scope: PreferenceScope
    changes: list[InterestChoice] = Field(min_length=1, max_length=len(INTERESTS))

    @model_validator(mode="after")
    def check_changes(self) -> Self:
        if len({item.interest for item in self.changes}) != len(self.changes):
            raise ValueError("Supply one operation per interest.")
        if self.scope == "temporary" and any(item.level == "clear" for item in self.changes):
            raise ValueError("Clearing a stored setting requires a persistent scope.")
        return self

    def patch(self) -> PreferencePatch:
        return PreferencePatch(
            interests={item.interest: LEVEL_WEIGHTS[item.level] for item in self.changes if item.level != "clear"},
            unset_interests=[item.interest for item in self.changes if item.level == "clear"],
        )


class RecommendationArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    limit: int | None = Field(ge=1, le=10)
    radius_km: float | None = Field(gt=0, le=200, allow_inf_nan=False)
    included_categories: list[CatalogCategory] = Field(max_length=8)
    excluded_categories: list[CatalogCategory] = Field(max_length=8)
    temporary_interests: list[InterestChoice] = Field(max_length=len(INTERESTS))

    @model_validator(mode="after")
    def check_interests(self) -> Self:
        if self.temporary_interests:
            PreferenceArgs(scope="temporary", changes=self.temporary_interests)
        return self


class PreferenceProposal(BaseModel):
    scope: Literal["global", "trip"]
    revision: str
    before: dict[Interest, Weight]
    after: dict[Interest, Weight]
    patch: PreferencePatch


class PreferenceResult(BaseModel):
    tool: Literal["propose_preference_changes"] = PREFERENCE_TOOL
    status: Literal["review_required", "temporary", "unchanged", "trip_not_draft"]
    scope: PreferenceScope
    interpreted: list[InterestChoice]
    proposal: PreferenceProposal | None = None


class RecommendationResult(BaseModel):
    tool: Literal["recommend_trip_pois"] = RECOMMENDATION_TOOL
    status: Literal["ok", "no_matches", "destination_required"]
    destination: str | None = None
    constraints: RecommendationArgs
    ranking: RecommendationRanking | None = None
    unavailable_facts: tuple[Literal["opening_hours", "availability", "price", "accessibility"], ...] = (
        "opening_hours", "availability", "price", "accessibility",
    )
