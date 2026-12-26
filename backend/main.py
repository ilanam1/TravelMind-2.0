from collections.abc import Callable

import httpx
from fastapi import FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from .agents.contracts import ExecutionLimits
from .agents.context_agents import KnowledgeProvider
from .agents.knowledge_rag import KnowledgeRag
from .agents.provider import ModelProvider
from .agents.runtime import LiveDemo
from .attraction_intelligence import IntelligenceProvider
from .catalog_identity import SelectionError
from .config import Settings
from .db import DatasetUnavailable, DuckDBQueryService
from .destinations import DestinationSearchService
from .discovery import DiscoveryProvider
from .models import (
    DestinationSearchResponse,
    ErrorDetail,
    ErrorResponse,
    HealthResponse,
    POISearchResponse,
    ValidationIssue,
)
from .pois import POISearchService, identity_labels
from .public_auth import create_public_auth_router
from .supabase import SupabaseError
from .recommendations.near_duplicates import Suggestion, alias_duplicate, display_names, near_duplicate, recommendation_labels
from .trips import create_trip_router
from .weather import WeatherProvider


def _trimmed_parameter(value: str, location: tuple[str | int, ...], minimum: int, maximum: int) -> str:
    cleaned = value.strip()
    if not minimum <= len(cleaned) <= maximum:
        raise RequestValidationError([{
            "loc": ("query", *location),
            "msg": f"Use {minimum} to {maximum} characters after trimming whitespace.",
            "type": "value_error",
        }])
    return cleaned


def create_app(
    settings: Settings | None = None, *, supabase_transport: httpx.AsyncBaseTransport | None = None,
    agent_provider: ModelProvider | None = None, agent_limits: ExecutionLimits | None = None,
    agent_provider_factory: Callable[[], ModelProvider] | None = None,
    weather_provider: WeatherProvider | None = None, knowledge_provider: KnowledgeProvider | None = None,
    agent_live_demo: LiveDemo | None = None,
    discovery_provider: DiscoveryProvider | None = None,
    intelligence_provider: IntelligenceProvider | None = None, knowledge_rag: KnowledgeRag | None = None,
) -> FastAPI:
    if agent_live_demo is not None:
        if agent_provider is not None or agent_provider_factory is not None:
            raise ValueError("Live demo owns its request-scoped provider factory.")
        agent_provider_factory = agent_live_demo.provider
    if agent_provider is not None and agent_provider_factory is not None:
        raise ValueError("Configure a provider or a request-scoped provider factory.")
    settings = settings or Settings.from_env()
    db = DuckDBQueryService()
    destinations = DestinationSearchService(db, settings.geonames_path)
    pois = POISearchService(db, settings.pois_path)

    app = FastAPI(title="TravelMind Discovery API", version="0.1.0")

    @app.exception_handler(RequestValidationError)
    async def invalid_request(_: Request, exc: RequestValidationError) -> JSONResponse:
        details = [ValidationIssue(location=list(issue["loc"]), message=issue["msg"]) for issue in exc.errors()]
        message = ("One or more request parameters are invalid."
                   if any(issue.location[0] != "query" for issue in details if issue.location)
                   else "One or more query parameters are invalid.")
        error = ErrorDetail(code="invalid_request", message=message, details=details)
        return JSONResponse(status_code=422, content=ErrorResponse(error=error).model_dump())

    @app.exception_handler(DatasetUnavailable)
    async def unavailable(_: Request, exc: DatasetUnavailable) -> JSONResponse:
        error = ErrorDetail(code="dataset_unavailable", message="A required local dataset could not be read.")
        return JSONResponse(status_code=503, content=ErrorResponse(error=error).model_dump())

    @app.exception_handler(SelectionError)
    @app.exception_handler(SupabaseError)
    async def protected_error(_: Request, exc: SupabaseError | SelectionError) -> JSONResponse:
        error = ErrorDetail(code=exc.code, message=str(exc))
        headers = {"WWW-Authenticate": "Bearer"} if exc.status == 401 else None
        return JSONResponse(status_code=exc.status, content=ErrorResponse(error=error).model_dump(), headers=headers)

    @app.get("/health", responses={503: {"model": ErrorResponse}})
    def health() -> HealthResponse:
        """Check that DuckDB can bind queries to both local Parquet files."""
        db.query(settings.geonames_path, "SELECT geonameid FROM read_parquet(?) LIMIT 0")
        db.query(settings.pois_path, "SELECT poi_id FROM read_parquet(?) LIMIT 0")
        return HealthResponse()

    errors = {422: {"model": ErrorResponse}, 503: {"model": ErrorResponse}}

    @app.get("/destinations/search", responses=errors)
    def search_destinations(
        q: str = Query(min_length=2, max_length=100, description="Canonical, ASCII, or alternate name."),
        country_code: str | None = Query(None, pattern=r"^[A-Za-z]{2}$", description="Two-letter country code."),
        limit: int = Query(10, ge=1, le=50),
    ) -> DestinationSearchResponse:
        """Find named GeoNames destinations and keep ambiguous matches distinct."""
        name = _trimmed_parameter(q, ("q",), 2, 100)
        return DestinationSearchResponse(results=destinations.search(name, country_code, limit))

    @app.get("/pois/search", responses=errors)
    def search_pois(
        latitude: float = Query(ge=-90, le=90, description="Center latitude in decimal degrees."),
        longitude: float = Query(ge=-180, le=180, description="Center longitude in decimal degrees."),
        radius_km: float = Query(10, gt=0, le=200, description="Maximum great-circle distance in kilometers."),
        category: list[str] | None = Query(None, max_length=10, description="Repeat to match any travel_category."),
        q: str | None = Query(None, max_length=100, description="Optional literal attraction name search."),
        limit: int = Query(25, ge=1, le=100),
    ) -> POISearchResponse:
        """Find named catalog POIs near coordinates, sorted by distance."""
        categories = [
            _trimmed_parameter(value, ("category", index), 1, 64) for index, value in enumerate(category or [])
        ]
        name = _trimmed_parameter(q, ("q",), 1, 100) if q is not None else None
        results = pois.search(latitude, longitude, radius_km, categories, min(100, limit * 2) if name else limit, name=name)
        metadata = identity_labels(pois.db, pois.path, [place.poi_id for place in results])
        distinct, seen = [], []
        for place in results:
            location = (place.name, place.category, place.latitude, place.longitude)
            labels, qid, _ = recommendation_labels(place.name, metadata.get(place.poi_id, {}))
            display, local = display_names(place.name, metadata.get(place.poi_id, {}))
            shown = place.model_copy(update={"name": display, "local_name": local})
            duplicate = next((index for index, (tag, names, earlier) in enumerate(seen) if name and (
                alias_duplicate(location, labels, qid, earlier, names, tag)
                or (not (qid and tag) and near_duplicate(location, [earlier])))), None)
            if duplicate is None:
                distinct.append(shown)
                seen.append((qid, labels, location))
            elif qid and not seen[duplicate][0]:  # keep the record with a verified identity (and its image)
                distinct[duplicate] = shown
                seen[duplicate] = (qid, labels | seen[duplicate][1], location)
        results = distinct[:limit]
        return POISearchResponse(results=results)

    app.include_router(create_public_auth_router(settings, supabase_transport))
    app.include_router(create_trip_router(settings, supabase_transport, agent_provider=agent_provider,
                                          agent_limits=agent_limits, agent_provider_factory=agent_provider_factory,
                                          weather_provider=weather_provider, knowledge_provider=knowledge_provider,
                                          agent_live_demo=agent_live_demo, discovery_provider=discovery_provider,
                                          intelligence_provider=intelligence_provider, knowledge_rag=knowledge_rag))
    return app


app = create_app()
