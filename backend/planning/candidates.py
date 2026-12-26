from typing import Self
from uuid import UUID

from pydantic import Field, model_validator

from ..catalog_identity import AcceptedCatalogPOI, ProviderKey
from ..recommendations.catalog import INELIGIBLE_CATEGORIES
from ..recommendations.features import category_key
from ..recommendations.preferences import Interest
from ..recommendations.ranking import Recommendation
from .models import MAX_PLAN_CANDIDATES, CatalogID, Contract, Coordinates, PlanningIssue, PlanningRequest, SnapshotHash
from .operational_data import Observation
from .visit_duration import VisitDuration


class PlanningCandidate(Contract):
    """Internal solver input prepared from trusted records. Provider keys stay server-side."""

    poi_id: CatalogID
    name: str = Field(min_length=1, max_length=1024)
    coordinates: Coordinates
    catalog_sha256: SnapshotHash
    provider_key: ProviderKey = Field(exclude=True, repr=False)
    effective_poi_id: UUID | None = Field(default=None, exclude=True, repr=False)
    category: str | None = None
    final_score: float | None = Field(default=None, ge=0, le=100, allow_inf_nan=False)
    interest_similarity: float | None = Field(default=None, ge=0, le=1, allow_inf_nan=False)
    matched_interests: frozenset[Interest] = frozenset()
    interest_evidence_insufficient: bool | None = None
    duration: VisitDuration
    observations: tuple[Observation, ...] = ()

    @model_validator(mode="after")
    def validate_identity(self) -> Self:
        if (not self.provider_key.namespace.strip() or not self.provider_key.record_id.strip()
                or (self.coordinates.latitude, self.coordinates.longitude) == (0, 0)):
            raise ValueError("The candidate requires a trusted provider identity and usable coordinates.")
        return self


def from_trusted_poi(
    poi: AcceptedCatalogPOI, *, category: str | None, duration: VisitDuration,
    recommendation: Recommendation | None = None, effective_poi_id: UUID | None = None,
    observations: tuple[Observation, ...] = (),
) -> PlanningCandidate:
    if recommendation and (
        recommendation.poi_id != poi.catalog_id
        or (recommendation.latitude, recommendation.longitude) != (poi.latitude, poi.longitude)
        or category_key(recommendation.category) != category_key(category)
    ):
        raise ValueError("Recommendation does not match the trusted catalog record.")
    return PlanningCandidate(
        poi_id=poi.catalog_id, name=(getattr(recommendation, "name", None) or poi.name), coordinates=Coordinates(latitude=poi.latitude, longitude=poi.longitude),
        catalog_sha256=poi.snapshot_sha256, category=category, provider_key=poi.key, effective_poi_id=effective_poi_id,
        duration=duration,
        final_score=recommendation.final_score if recommendation else None,
        interest_similarity=recommendation.interest_score if recommendation else None,
        matched_interests=frozenset(item.interest for item in recommendation.matched_interests) if recommendation else frozenset(),
        interest_evidence_insufficient=recommendation.interest_evidence_insufficient if recommendation else None,
        observations=observations,
    )


class CandidateSelection(Contract):
    candidates: tuple[PlanningCandidate, ...]
    mandatory_ids: frozenset[CatalogID]
    conflicts: tuple[PlanningIssue, ...]


def select_candidates(
    request: PlanningRequest, candidates: tuple[PlanningCandidate, ...],
    *, excluded_identities: frozenset[ProviderKey | UUID] = frozenset(),
) -> CandidateSelection:
    """Filter an already bounded, ranked pool. Mandatory visits precede optional ones."""
    if len(candidates) > MAX_PLAN_CANDIDATES or len({item.catalog_sha256 for item in candidates}) > 1:
        raise ValueError("Use one catalog snapshot and a bounded upstream candidate pool.")
    mandatory = frozenset(request.mandatory_poi_ids)
    excluded = set(request.excluded_poi_ids)
    categories = set(INELIGIBLE_CATEGORIES) | request.excluded_categories
    by_id = {candidate.poi_id: candidate for candidate in candidates}
    if len(by_id) != len(candidates):
        raise ValueError("An assembled candidate pool must contain unique catalog IDs.")
    conflicts = [PlanningIssue(code="identity_unresolved", poi_id=poi_id)
                 for poi_id in request.mandatory_poi_ids if poi_id not in by_id]
    aliases: dict[ProviderKey, set[UUID]] = {}
    for candidate in candidates:
        if candidate.effective_poi_id:
            aliases.setdefault(candidate.provider_key, set()).add(candidate.effective_poi_id)
    chosen, seen = [], set()
    for candidate in sorted(candidates, key=lambda item: item.poi_id not in mandatory):
        required = candidate.poi_id in mandatory
        resolved = aliases.get(candidate.provider_key, set())
        keys = {candidate.provider_key, *resolved}
        condition = None
        if len(resolved) > 1:
            condition = "identity_conflict"
        elif (candidate.poi_id in excluded or category_key(candidate.category) in categories
              or keys & excluded_identities):
            condition = "mandatory_excluded"
        elif keys & seen:
            condition = "duplicate_identity"
        if condition:
            if required:
                conflicts.append(PlanningIssue(code=condition, poi_id=candidate.poi_id))
            continue
        if len(chosen) == request.candidate_limit or (request.mode == "selected_visits" and not required):
            break
        seen.update(keys)
        chosen.append(candidate)
    return CandidateSelection(candidates=tuple(chosen), mandatory_ids=mandatory, conflicts=tuple(conflicts))
