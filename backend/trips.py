from collections.abc import AsyncIterator, Callable
from uuid import UUID, uuid4

import httpx
from fastapi import APIRouter, Depends, Query
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from starlette.concurrency import run_in_threadpool

from .agents.api import create_agent_router
from .agents.attraction_agent import AttractionAgent
from .agents.conversations import ConversationStore
from .agents.evidence_store import EvidenceSigner
from .agents.context_agents import CatalogKnowledgeProvider, KnowledgeAgent, KnowledgeProvider, WeatherAgent
from .agents.context_contracts import WeatherArgs, WeatherResult
from .agents.contracts import ExecutionFailure, ExecutionLimits
from .agents.knowledge_rag import KnowledgeRag
from .agents.orchestrator import Orchestrator
from .agents.personalization import RecommendationAgent
from .agents.planning_agent import PlanningAgent
from .agents.provider import DisabledProvider, ModelProvider
from .agents.runtime import LiveDemo
from .agents.tracing import sink_from_env
from .agents.tools import TripTools, load_context
from .attraction_intelligence import AttractionIntelligence, IntelligenceProvider, live_intelligence_provider
from .account import create_account_router
from .attraction_images import AttractionImageResolver
from .attraction_images_api import create_images_router
from .attraction_intelligence_api import create_intelligence_router
from .catalog_identity import TrustedPOICatalog
from .config import Settings
from .db import DuckDBQueryService
from .destinations import DestinationSearchService
from .discovery import DiscoveryAgent, DiscoveryProvider, create_discovery_router
from .discovery_provider import live_discovery_provider
from .discovery_store import DiscoveryOverlay
from .itinerary import create_itinerary_router
from .memory_api import create_memory_router
from .models import CurrentUserResponse, ErrorResponse, Trip, TripCreate, TripDates, TripListResponse
from .planning.api import PlanningAPI, create_planning_router
from .planning.optimizer import SolverConfig
from .planning.persistence import PlanningPersistence
from .planning.service import PlanningService
from .personalized_memory import PersonalizedMemoryAgent
from .poi_promotion import DraftItineraryWriter
from .poi_registry import POIIdentityRegistry
from .pois import POISearchService
from .recommendation_api import create_recommendation_router
from .recommendations.catalog import RecommendationCatalog
from .supabase import SupabaseError, SupabaseSession, user_client, user_token_claims, verify_user
from .weather import OpenMeteoProvider, WeatherProvider


def create_trip_router(
    settings: Settings, transport: httpx.AsyncBaseTransport | None = None, *,
    agent_provider: ModelProvider | None = None, agent_limits: ExecutionLimits | None = None,
    agent_provider_factory: Callable[[], ModelProvider] | None = None,
    weather_provider: WeatherProvider | None = None, knowledge_provider: KnowledgeProvider | None = None,
    agent_live_demo: LiveDemo | None = None,
    discovery_provider: DiscoveryProvider | None = None,
    intelligence_provider: IntelligenceProvider | None = None, knowledge_rag: KnowledgeRag | None = None,
) -> APIRouter:
    router = APIRouter(responses={code: {"model": ErrorResponse} for code in (401, 422, 502, 503)})
    bearer = HTTPBearer(auto_error=False)
    db = DuckDBQueryService()
    destinations = DestinationSearchService(db, settings.geonames_path)

    async def authenticated(
        credentials: HTTPAuthorizationCredentials | None = Depends(bearer),
    ) -> AsyncIterator[SupabaseSession]:
        if credentials is None:
            raise SupabaseError(401, "authentication_required", "A Supabase bearer token is required.")
        token = credentials.credentials
        claims = user_token_claims(token)
        async with user_client(settings, token, transport) as client:
            user = await verify_user(client, claims)
            yield SupabaseSession(client, user)

    @router.get("/auth/me", tags=["auth"])
    async def current_user(session: SupabaseSession = Depends(authenticated)) -> CurrentUserResponse:
        """Return the verified Supabase identity and its local profile, when present."""
        return await session.me()

    @router.post("/trips", status_code=201, tags=["trips"], responses={409: {"model": ErrorResponse}})
    async def create_trip(trip: TripCreate, session: SupabaseSession = Depends(authenticated)) -> Trip:
        """Create an owned draft trip and save its verified GeoNames destination when supplied."""
        if trip.destination_geonameid is None:
            return await session.create_trip(trip)
        destination = await run_in_threadpool(destinations.lookup_for_trip, trip.destination_geonameid)
        if destination is None:
            raise SupabaseError(422, "invalid_trip_destination", "Choose a usable destination from the GeoNames catalog.")
        return await session.create_trip_with_destination(trip, destination, settings, transport)

    @router.get("/trips", tags=["trips"])
    async def list_trips(
        session: SupabaseSession = Depends(authenticated),
        limit: int = Query(25, ge=1, le=100),
        offset: int = Query(0, ge=0, le=2_147_483_647),
    ) -> TripListResponse:
        """List the current user's trips, newest first."""
        return TripListResponse(results=await session.list_trips(limit, offset))

    @router.get("/trips/{trip_id}", tags=["trips"], responses={404: {"model": ErrorResponse}})
    async def get_trip(trip_id: UUID, session: SupabaseSession = Depends(authenticated)) -> Trip:
        """Return a trip owned by the current user."""
        return await session.trip(trip_id)

    @router.patch("/trips/{trip_id}/dates", tags=["trips"], responses={404: {"model": ErrorResponse}, 409: {"model": ErrorResponse}})
    async def set_trip_dates(trip_id: UUID, dates: TripDates, session: SupabaseSession = Depends(authenticated)) -> Trip:
        """Complete the dates of a draft trip before its first itinerary is created."""
        return await session.set_missing_trip_dates(trip_id, dates)

    overlay = DiscoveryOverlay(settings.poi_registry_path.with_suffix(".discovery.sqlite3"))
    catalog = TrustedPOICatalog(db, settings.pois_path, overlay)
    registry = POIIdentityRegistry(settings.poi_registry_path)
    writer = DraftItineraryWriter(settings, registry, transport)
    pois = POISearchService(db, settings.pois_path)
    recommendations = RecommendationCatalog(db, settings.pois_path, overlay=overlay)
    memory = PersonalizedMemoryAgent(settings, catalog, recommendations, transport)
    intelligence = AttractionIntelligence(overlay, intelligence_provider or live_intelligence_provider())
    planning = PlanningAPI(PlanningService(settings, transport=transport, memory=memory, overlay=overlay),
                           PlanningPersistence(settings, registry, transport), config=SolverConfig(settings.planning_solver_seconds),
                           intelligence=intelligence)
    weather = WeatherAgent(weather_provider if weather_provider is not None else OpenMeteoProvider())

    @router.get("/trips/{trip_id}/weather", tags=["weather"], responses={404: {"model": ErrorResponse}})
    async def trip_weather(trip_id: UUID, session: SupabaseSession = Depends(authenticated)) -> WeatherResult:
        """Read a forecast for the owned trip using the existing weather service."""
        context = await load_context(session, trip_id, uuid4(), destinations)
        try:
            return await weather.weather(session, context.trip, WeatherArgs(day_number=None, day_date=None, relative_day=None))
        except ExecutionFailure:
            return WeatherResult(status="forecast_unavailable")

    recommendation_agent = RecommendationAgent(recommendations, settings.recommendation_candidate_limit, memory)
    conversations = ConversationStore()
    # Source lists of grounded answers are sealed with a key derived from the server-side secret (absent: they are not stored).
    conversations.signer = EvidenceSigner(settings.supabase_server_secret.get_secret_value()
                                          if settings.supabase_server_secret else None)
    router.include_router(create_agent_router(Orchestrator(
        agent_provider or DisabledProvider(),
        TripTools(destinations, pois, PlanningAgent(planning, pois, suggest=recommendation_agent.suggest_names),
                  recommendation_agent,
                  weather=weather,
                  knowledge=KnowledgeAgent(knowledge_provider if knowledge_provider is not None
                                           else CatalogKnowledgeProvider(pois, catalog),
                                           # Retrieval exists only when TRAVELMIND_KNOWLEDGE_ENABLED is set (None otherwise).
                                           knowledge_rag if knowledge_rag is not None else KnowledgeRag.from_env()),
                  attractions=AttractionAgent(pois, catalog, registry, intelligence)),
        agent_limits, provider_factory=agent_provider_factory, conversations=conversations,
        trace_sink=sink_from_env(),
    ), authenticated, agent_live_demo))
    router.include_router(create_itinerary_router(catalog, writer, authenticated))
    router.include_router(create_planning_router(planning, authenticated))
    router.include_router(create_memory_router(memory, authenticated))
    discovery = DiscoveryAgent(discovery_provider or live_discovery_provider(), overlay, pois, catalog)
    router.include_router(create_discovery_router(discovery, memory, authenticated))
    router.include_router(create_intelligence_router(intelligence, catalog, registry, authenticated))
    router.include_router(create_account_router(settings, transport, authenticated))
    router.include_router(create_images_router(AttractionImageResolver(overlay, db, settings.pois_path), authenticated))
    router.include_router(create_recommendation_router(
        destinations, recommendations,
        settings.recommendation_candidate_limit, authenticated, memory,
    ))
    return router
