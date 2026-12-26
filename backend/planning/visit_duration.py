from math import ceil
from typing import Literal, Self

from pydantic import model_validator

from .models import MAX_VISIT_MINUTES, Contract, Pace, Reference, VisitMinutes
from .operational_data import DurationRange, EvidenceDecision


VisitKind = Literal["museum", "gallery", "historic", "park", "restaurant", "cafe", "beach", "viewpoint", "organized_activity"]
SPECIFIC_MINUTES = {"museum": 90, "gallery": 60, "historic": 60, "park": 60, "restaurant": 75,
                    "cafe": 30, "beach": 120, "viewpoint": 30}
CATEGORY_MINUTES = {"nature": 60, "food_drink": 60, "nightlife": 60, "shopping": 60, "sightseeing": 45}
PACE_FACTOR = {Pace.RELAXED: 1.25, Pace.MODERATE: 1.0, Pace.INTENSIVE: 0.8}


class VisitDuration(Contract):
    minutes: VisitMinutes | None = None
    basis: Literal["user", "verified", "source_reported", "estimated", "unknown"]
    reference: Reference

    @model_validator(mode="after")
    def validate_duration(self) -> Self:
        if (self.basis == "unknown") != (self.minutes is None):
            raise ValueError("Only unknown visit durations omit minutes.")
        return self


def resolve_duration(
    *, pace: Pace, category: str | None, user_minutes: int | None = None,
    evidence: EvidenceDecision | None = None, trusted_kind: VisitKind | None = None,
) -> VisitDuration:
    if user_minutes is not None:
        return VisitDuration(minutes=user_minutes, basis="user", reference="user_duration")
    if evidence and evidence.observation and isinstance(evidence.observation.value, DurationRange):
        upper = evidence.observation.value.max_minutes
        if evidence.state in {"verified", "source_reported"}:
            if upper <= MAX_VISIT_MINUTES:
                return VisitDuration(minutes=upper, basis=evidence.state, reference=evidence.observation.observation_ref)
            return VisitDuration(basis="unknown", reference="duration_exceeds_mvp_limit")
    if trusted_kind == "organized_activity" or category in {"activities", "accommodation", "support"}:
        return VisitDuration(basis="unknown", reference="duration_requires_evidence_or_user_input")
    estimate = SPECIFIC_MINUTES.get(trusted_kind) if trusted_kind else None
    if estimate is None:
        estimate = CATEGORY_MINUTES.get(category, 45)
    return VisitDuration(minutes=ceil(estimate * PACE_FACTOR[pace]), basis="estimated",
                         reference="category_duration_v1" if trusted_kind or category in CATEGORY_MINUTES else "generic_duration_v1")
