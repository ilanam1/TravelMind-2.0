from collections.abc import AsyncIterator, Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Request, Response
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from .destinations import DestinationSearchService
from .discovery_store import DiscoveryEvidence, DiscoveryOffer
from .models import Destination, ErrorResponse, TripDestination
from .personalized_memory import LearningStatus, PersonalizedMemoryAgent
from .preference_store import (
    PreferencePatch, PreferenceStore, StoredPreferences, StoredTripPreferences, TripPreferencePatch, TripPreferenceRow,
)
from .recommendations.catalog import SECTION_RESERVE_DIVISOR, EnrichmentStatus, RecommendationCatalog
from .recommendations.features import MAPPING_VERSION
from .recommendations.near_duplicates import (
    Suggestion, alias_duplicate, display_names, names_destination, near_duplicate, recommendation_labels,
)
from .recommendations.preferences import Interest, ResolvedPreferences, resolve_preferences
from .recommendations.ranking import (
    DEFAULT_RESULT_COUNT, MAX_CANDIDATE_COUNT, MAX_RESULT_COUNT, SCORING_VERSION, ComponentWeights, Constraints,
    RankingMethod, Recommendation, prepare_candidates, rank_candidates,
)
from .supabase import SupabaseError, SupabaseSession, require_matching_destination


CatalogCategory = Literal[
    "accommodation", "activities", "food_drink", "nature", "nightlife", "shopping", "sightseeing", "support",
]


def _with_revision(response: Response, values: StoredPreferences) -> StoredPreferences:
    response.headers["ETag"] = values.entity_tag()
    return values


class RecommendationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    geonameid: str = Field(strict=True, pattern=r"^[0-9]{1,12}$", description="GeoNames ID from destination search.")
    radius_km: float = Field(default=10, strict=True, gt=0, le=200, allow_inf_nan=False)
    limit: int = Field(default=DEFAULT_RESULT_COUNT, strict=True, ge=1, le=MAX_RESULT_COUNT)
    excluded_categories: list[CatalogCategory] = Field(default_factory=list, max_length=8)
    method: RankingMethod = RankingMethod.PERSONALIZED


class RetrievalDiagnostics(BaseModel):
    candidate_limit: int
    within_radius: int
    eligible_within_radius: int
    excluded_category: int
    invalid: int
    duplicate_rows: int
    conflicting_ids: int
    reserved_count: int


class RecommendationRanking(BaseModel):
    radius_km: float
    requested_limit: int
    candidate_count: int
    result_count: int
    preferences: ResolvedPreferences
    requested_method: RankingMethod
    applied_method: RankingMethod
    applied_weights: ComponentWeights
    mapping_version: str = MAPPING_VERSION
    scoring_version: str = SCORING_VERSION
    enrichment_status: EnrichmentStatus
    enrichment_available: bool
    interest_coverage: dict[Interest, int]
    unsupported_interests: tuple[Interest, ...]
    personalization_available: bool
    personalization_applied: bool
    learned_memory_status: LearningStatus | None = None
    learned_personalization_applied: bool = False
    learned_ranking_adjusted: bool = False
    warnings: list[str]
    retrieval: RetrievalDiagnostics
    results: tuple[Recommendation, ...]


class RecommendationResponse(RecommendationRanking):
    trip_id: UUID
    destination: Destination
    destination_scope: Literal["request", "trip"] = "request"
    discovery_evidence: dict[str, DiscoveryEvidence] = Field(default_factory=dict)


def generate_recommendations(
    destinations: DestinationSearchService, catalog: RecommendationCatalog, candidate_limit: int,
    trip_id: UUID, request: RecommendationRequest, preferences: ResolvedPreferences,
    *, memory_status: LearningStatus | None = None, resolved: Destination | TripDestination | None = None,
) -> RecommendationResponse:
    saved = isinstance(resolved, TripDestination)
    destination = (
        Destination(**resolved.model_dump(), population=None, destination_type=None)
        if isinstance(resolved, TripDestination) else resolved or destinations.lookup(request.geonameid)
    )
    if destination is None:
        raise SupabaseError(404, "destination_not_found", "A usable GeoNames destination was not found.")
    constraints = Constraints(radius_km=request.radius_km, excluded_categories=frozenset(request.excluded_categories))
    offers = catalog.discovery_offers(destination.geonameid) if saved else []
    ranking = rank_near_destination(
        catalog, candidate_limit, destination.latitude, destination.longitude, constraints, preferences,
        limit=request.limit, method=request.method, memory_status=memory_status, offers=offers,
        distinct_city=destination.name if saved else None,
    )
    result_ids = {result.poi_id for result in ranking.results}
    return RecommendationResponse(trip_id=trip_id, destination=destination,
                                  destination_scope="trip" if saved else "request",
                                  discovery_evidence={offer.catalog_id: offer.evidence for offer in offers
                                                      if offer.catalog_id in result_ids}, **ranking.model_dump())


def rank_near_destination(
    catalog: RecommendationCatalog, candidate_limit: int, latitude: float, longitude: float,
    constraints: Constraints, preferences: ResolvedPreferences, *, limit: int,
    method: RankingMethod = RankingMethod.PERSONALIZED,
    memory_status: LearningStatus | None = None,
    offers: list[DiscoveryOffer] | None = None,
    distinct_city: str | None = None,
) -> RecommendationRanking:
    positive_interests = tuple(item.interest for item in preferences.interests if item.weight)
    reserve = candidate_limit // SECTION_RESERVE_DIVISOR if method != RankingMethod.DISTANCE else 0
    selected = catalog.retrieve(
        latitude, longitude, constraints, limit=candidate_limit,
        requested_interests=positive_interests, section_reserve=reserve,
    )
    candidates = selected.candidates
    highlighted = frozenset()
    if offers:
        extras = catalog.discovery_candidates(offers, latitude, longitude, constraints,
                                               {candidate.poi_id for candidate in candidates})
        candidates = (*candidates[:MAX_CANDIDATE_COUNT - len(extras)], *extras)
        recent = datetime.now(UTC) - timedelta(days=30)
        highlighted = frozenset(offer.catalog_id for offer in offers if (offer.evidence.popularity_quote or offer.evidence.prominence)
                                and offer.evidence.retrieved_at >= recent)
    pool = prepare_candidates(candidates, constraints)
    shortlist = min(MAX_RESULT_COUNT, limit * 2) if distinct_city else limit
    batch = rank_candidates(pool, preferences, method=method, limit=shortlist,
                            moderate_learned=memory_status == "enabled", highlighted=highlighted)
    results: list[Recommendation] = []
    merged: dict[str, list[str]] = {}
    alias_names: dict[str, list[str]] = {}
    metadata = catalog.result_identity_labels([item.poi_id for item in batch.results]) if distinct_city else {}
    seen_identity: list[tuple[str | None, set[str], Suggestion, int]] = []
    for result in batch.results:
        location = (result.name, result.category, result.latitude, result.longitude)
        if distinct_city and result.poi_id not in highlighted and names_destination(result.name, distinct_city):
            continue  # the destination itself, listed under its own name, is not an attraction
        labels, qid, _ = recommendation_labels(result.name, metadata.get(result.poi_id, {}))
        match = next((entry for entry in seen_identity if alias_duplicate(location, labels, qid, entry[2], entry[1], entry[0])
                      or (not (qid and entry[0]) and near_duplicate(location, [entry[2]], distinct_city))), None) \
            if distinct_city else None
        display, local = display_names(result.name, metadata.get(result.poi_id, {})) if distinct_city else (result.name, None)
        shown = result.model_copy(update={"name": display, "local_name": local}) if distinct_city else result
        if match is not None:
            # One user-visible attraction per canonical identity; the source identifiers stay attached.
            index = match[3]
            kept = results[index]
            ids = [*merged.pop(kept.poi_id, []), result.poi_id]
            names = [*alias_names.pop(kept.poi_id, []), shown.name, *( [shown.local_name] if shown.local_name else [])]
            # Representative: source-verified highlight first, then a record with a verified Wikidata identity
            # (which also carries the image association), otherwise the better-ranked first record.
            better = (result.poi_id in highlighted and kept.poi_id not in highlighted) or (
                (result.poi_id in highlighted) == (kept.poi_id in highlighted) and qid and not match[0])
            if better:
                ids = [item for item in [*ids, kept.poi_id] if item != result.poi_id]
                names.append(kept.name)
                results[index] = shown
                kept = shown
                seen_identity[seen_identity.index(match)] = (qid, labels | match[1], location, index)
            else:
                seen_identity[seen_identity.index(match)] = (match[0] or qid, match[1] | labels, match[2], index)
            merged[kept.poi_id] = ids
            alias_names[kept.poi_id] = [name for name in dict.fromkeys(names) if name and name != kept.name]
            continue
        results.append(shown)
        seen_identity.append((qid, labels, location, len(results) - 1))
        if len(results) == limit:
            break
    results = [item.model_copy(update={"merged_poi_ids": tuple(merged[item.poi_id]),
                                        "aliases": tuple(alias_names.get(item.poi_id, ()))}) if item.poi_id in merged else item
               for item in results]
    warnings = []
    if selected.enrichment_status != "matched":
        warnings.append(f"Local section enrichment is {selected.enrichment_status}.")
    if batch.unsupported_interests:
        missing = ", ".join(batch.unsupported_interests)
        warnings.append(f"The candidate pool has no supporting evidence for {missing}.")
    personalized = batch.personalization_available and batch.applied_weights.interest > 0
    return RecommendationRanking(
        radius_km=constraints.radius_km, requested_limit=limit,
        candidate_count=len(pool.candidates), result_count=len(results), preferences=batch.preferences,
        requested_method=batch.requested_method, applied_method=batch.method, applied_weights=batch.applied_weights,
        enrichment_status=selected.enrichment_status, enrichment_available=selected.enrichment_status == "matched",
        interest_coverage=dict(batch.interest_coverage), unsupported_interests=batch.unsupported_interests,
        personalization_available=batch.personalization_available,
        personalization_applied=personalized, learned_memory_status=memory_status,
        learned_ranking_adjusted=batch.learned_ranking_adjusted,
        learned_personalization_applied=personalized and any(
            item.origin == "learned" and item.weight > 0 for item in preferences.interests
        ),
        warnings=warnings, results=tuple(results),
        retrieval=RetrievalDiagnostics(
            candidate_limit=candidate_limit, within_radius=selected.within_radius,
            eligible_within_radius=selected.eligible_within_radius, excluded_category=selected.excluded_category,
            invalid=selected.invalid, duplicate_rows=selected.duplicate_rows, conflicting_ids=selected.conflicting_ids,
            reserved_count=selected.reserved_count,
        ),
    )


async def recommendation_preferences(
    store: PreferenceStore, trip_id: UUID, memory: PersonalizedMemoryAgent,
    *, temporary: Mapping[Interest, int] | None = None, trip_row: TripPreferenceRow | None = None,
) -> tuple[ResolvedPreferences, LearningStatus]:
    trip = (trip_row if trip_row is not None else await store.trip_row(trip_id)).preferences()
    global_preferences = (await store.global_row()).preferences()
    memory_status, learned = await memory.recommendation_profile(store.session)
    return resolve_preferences(global_preferences.interests, trip.interests, temporary_preferences=temporary,
                               learned_preferences=learned), memory_status


def create_recommendation_router(
    destinations: DestinationSearchService, catalog: RecommendationCatalog, candidate_limit: int,
    authenticated: Callable[..., AsyncIterator[SupabaseSession]], memory: PersonalizedMemoryAgent,
) -> APIRouter:
    async def preference_store(
        request: Request, response: Response, session: SupabaseSession = Depends(authenticated),
    ) -> PreferenceStore:
        if request.query_params:
            raise RequestValidationError([{
                "loc": ("query", key), "msg": "Unexpected query parameter.", "type": "extra_forbidden",
            } for key in request.query_params])
        response.headers["Cache-Control"] = "private, no-store"
        return PreferenceStore(session)

    router = APIRouter(responses={code: {"model": ErrorResponse} for code in (404, 409)})

    @router.get("/preferences", tags=["preferences"])
    async def get_preferences(response: Response, store: PreferenceStore = Depends(preference_store)) -> StoredPreferences:
        """Read explicitly stored global interests."""
        return _with_revision(response, (await store.global_row()).preferences())

    @router.patch("/preferences", tags=["preferences"], responses={412: {"model": ErrorResponse}})
    async def patch_preferences(
        patch: PreferencePatch, response: Response, store: PreferenceStore = Depends(preference_store),
        if_match: str | None = Header(None, max_length=256, description="Optional saved preference ETag."),
    ) -> StoredPreferences:
        """Set or remove individual explicit global interests."""
        return _with_revision(response, await store.patch_global(patch, if_match))

    @router.get("/trips/{trip_id}/preferences", tags=["preferences"], response_model_exclude_none=True)
    async def get_trip_preferences(
        trip_id: UUID, response: Response, store: PreferenceStore = Depends(preference_store),
    ) -> StoredTripPreferences:
        """Read the owned trip's explicit overrides."""
        return _with_revision(response, (await store.trip_row(trip_id)).preferences())

    @router.patch("/trips/{trip_id}/preferences", tags=["preferences"], response_model_exclude_none=True,
                  responses={412: {"model": ErrorResponse}})
    async def patch_trip_preferences(
        trip_id: UUID, patch: TripPreferencePatch, response: Response, store: PreferenceStore = Depends(preference_store),
        if_match: str | None = Header(None, max_length=256, description="Optional saved preference ETag."),
    ) -> StoredTripPreferences:
        """Set or remove individual overrides on an owned draft trip."""
        return _with_revision(response, await store.patch_trip(trip_id, patch, if_match))

    @router.post("/trips/{trip_id}/recommendations", tags=["recommendations"])
    async def recommendations(
        trip_id: UUID, request: RecommendationRequest, store: PreferenceStore = Depends(preference_store),
    ) -> RecommendationResponse:
        """Rank local POIs at the saved destination or the legacy trip's requested search center."""
        trip = await store.trip_row(trip_id, include_destination=True)
        require_matching_destination(trip.saved_destination, request.geonameid)
        preferences, memory_status = await recommendation_preferences(store, trip_id, memory, trip_row=trip)
        return await run_in_threadpool(generate_recommendations, destinations, catalog, candidate_limit,
                                       trip_id, request, preferences, memory_status=memory_status,
                                       resolved=trip.saved_destination)

    return router
