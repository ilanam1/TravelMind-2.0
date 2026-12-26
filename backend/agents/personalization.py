import asyncio

from ..planning.persistence import read_active_version
from ..personalized_memory import PersonalizedMemoryAgent
from ..preference_store import PreferenceStore
from ..recommendation_api import rank_near_destination, recommendation_preferences
from ..recommendations.catalog import RecommendationCatalog
from ..recommendations.ranking import Constraints
from ..supabase import SupabaseSession
from .contracts import DestinationScope, ExecutionFailure, TripContext
from .personalization_contracts import (
    LEVEL_WEIGHTS, InterestChoice, PreferenceArgs, PreferenceProposal, PreferenceResult, RecommendationArgs, RecommendationResult,
)


async def propose_preference_changes(
    session: SupabaseSession, trip: TripContext, args: PreferenceArgs,
) -> PreferenceResult:
    result = PreferenceResult(status="temporary", scope=args.scope, interpreted=args.changes)
    if args.scope == "temporary":
        return result

    store = PreferenceStore(session)
    if args.scope == "trip":
        row = await store.trip_row(trip.id)
        if row.status != "draft":
            result.status = "trip_not_draft"
            return result
        current = row.preferences()
    else:
        current = (await store.global_row()).preferences()
    patch = args.patch()
    after = patch.apply(current.interests)
    if after == current.interests:
        result.status = "unchanged"
    else:
        result.status = "review_required"
        result.proposal = PreferenceProposal(scope=args.scope, revision=current.entity_tag(),
                                             before=current.interests, after=after, patch=patch)
    return result


async def verified_destination(session: SupabaseSession, trip: TripContext) -> DestinationScope | None:
    if trip.destination_status == "unavailable":
        raise ExecutionFailure("tool_unavailable")
    if trip.destination_from_snapshot and trip.destination is not None:
        active = await read_active_version(session, trip.id)
        if active is None or trip.active_version is None or (active.id, active.geonameid) != (
            trip.active_version.id, trip.active_version.geonameid,
        ):
            raise ExecutionFailure("stale_itinerary")
    return trip.destination


class RecommendationAgent:
    def __init__(self, catalog: RecommendationCatalog, candidate_limit: int, memory: PersonalizedMemoryAgent) -> None:
        self.catalog = catalog
        self.candidate_limit = candidate_limit
        self.memory = memory

    async def recommend(
        self, session: SupabaseSession, trip: TripContext, args: RecommendationArgs,
    ) -> RecommendationResult:
        scope = await verified_destination(session, trip)
        if scope is None:
            return RecommendationResult(status="destination_required", constraints=args)

        temporary = {item.interest: LEVEL_WEIGHTS[item.level] for item in args.temporary_interests}
        preferences, memory_status = await recommendation_preferences(PreferenceStore(session), trip.id, self.memory,
                                                                       temporary=temporary)
        constraints = Constraints(radius_km=args.radius_km or 10,
                                  included_categories=frozenset(args.included_categories),
                                  excluded_categories=frozenset(args.excluded_categories),
                                  country_code=scope.country_code)
        ranking = await asyncio.to_thread(
            rank_near_destination, self.catalog, self.candidate_limit, scope.latitude, scope.longitude,
            constraints, preferences, limit=args.limit or 5, memory_status=memory_status,
            # Stage 6.24: the assistant shows one entry per canonical attraction, exactly like the recommendation API (aliases and
            # same-place records merge; the destination listed under its own name is not an attraction).
            distinct_city=scope.name,
        )
        return RecommendationResult(status="ok" if ranking.results else "no_matches",
                                    destination=scope.name, constraints=args, ranking=ranking)

    async def suggest_names(self, session: SupabaseSession, trip: TripContext, rule) -> list[str]:
        """Ranked names of one category for an assistant replacement (same ranking as recommendations; read only)."""
        args = RecommendationArgs(
            limit=10, radius_km=None, excluded_categories=[],
            included_categories=sorted(rule.categories) if rule.name_pattern is None else [],
            temporary_interests=[InterestChoice(interest=rule.interest, level="strong_like")] if rule.interest else [])
        result = await self.recommend(session, trip, args)
        if result.ranking is None:
            return []
        return [item.name for item in result.ranking.results if rule.accepts(item.name, item.category)]
