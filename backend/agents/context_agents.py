import asyncio
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from typing import Protocol

from ..catalog_identity import SelectionError, TrustedPOICatalog
from ..db import DatasetUnavailable
from ..planning.models import destination_zone
from ..pois import POISearchService, normalized_poi_name
from ..supabase import SupabaseSession
from ..weather import FORECAST_DAYS, WeatherProvider, WeatherUnavailable
from .context_contracts import (
    KnowledgeArgs, KnowledgeChoice, KnowledgeEntity, KnowledgeResult, KnowledgeSource, MissingWeatherPeriod,
    WeatherArgs, WeatherResult,
)
from .entity_resolution import itinerary_hints, itinerary_visits, resolve_attraction
from .contracts import DestinationScope, TripContext, conversational_mode, turn_provider, turn_question
from .knowledge_rag import KnowledgeRag, latin_name
from .personalization import verified_destination

KNOWLEDGE_RADIUS_KM = 10
KNOWLEDGE_CHOICE_LIMIT = 5


def destination_timezone(scope: DestinationScope) -> str | None:
    if scope.timezone:
        try:
            return destination_zone(scope.timezone).key
        except ValueError:
            pass
    return None


def requested_dates(trip: TripContext, args: WeatherArgs, today: date) -> tuple[date, date] | None:
    start, end = trip.start_date, trip.end_date
    if args.day_number is None and args.day_date is None and args.relative_day is None:
        return (start, end) if start and end and end >= start else None
    # Several selectors are accepted only when they all name the SAME date (a model often sends both the trip day number and
    # the calendar date); competing selectors are still an error and never guessed.
    chosen = set()
    if args.day_number is not None:
        if start is None or end is None:
            return None
        if args.day_number > (end - start).days + 1:
            raise ValueError("Trip day is out of range")
        chosen.add(start + timedelta(days=args.day_number - 1))
    if args.day_date is not None:
        chosen.add(date.fromisoformat(args.day_date))
    if args.relative_day is not None:
        chosen.add(today + timedelta(days=args.relative_day == "tomorrow"))
    if len(chosen) != 1:
        raise ValueError("Choose one date selector")
    selected = chosen.pop()
    if (start and selected < start) or (end and selected > end):
        raise ValueError("Date is out of the saved trip range")
    return selected, selected


class WeatherAgent:
    def __init__(self, provider: WeatherProvider, *, now: Callable[[], datetime] = lambda: datetime.now(UTC)) -> None:
        self.provider = provider
        self.now = now

    async def weather(self, session: SupabaseSession, trip: TripContext, args: WeatherArgs) -> WeatherResult:
        scope = await verified_destination(session, trip)
        if scope is None:
            return WeatherResult(status="ambiguous_destination" if trip.destination_status == "ambiguous"
                                 else "destination_required")
        timezone = destination_timezone(scope)
        if timezone is None:
            return WeatherResult(status="timezone_required", destination=scope.name)
        today = self.now().astimezone(destination_zone(timezone)).date()
        horizon = today + timedelta(days=FORECAST_DAYS - 1)
        base = {"destination": scope.name, "timezone": timezone,
                "forecast_window_start": today, "forecast_window_end": horizon}
        try:
            requested = requested_dates(trip, args, today)
        except (ValueError, OverflowError):
            return WeatherResult(status="invalid_weather_day", **base)
        if requested is None:
            return WeatherResult(status="trip_dates_required", **base)

        start, end = requested
        base |= {"requested_start": start, "requested_end": end}
        missing = []
        if start < today:
            missing.append(MissingWeatherPeriod(start=start, end=min(end, today - timedelta(days=1)), reason="past"))
        first, last = max(start, today), min(end, horizon)
        days, forecast = (), None
        provider_failed = False
        if first <= last:
            try:
                forecast = await self.provider.forecast(scope.latitude, scope.longitude, timezone, today)
            except WeatherUnavailable:
                provider_failed = True
                missing.append(MissingWeatherPeriod(start=first, end=last, reason="provider_unavailable"))
            else:
                days = tuple(day for day in forecast.days if first <= day.date <= last)
                available = {day.date for day in days}
                for offset in range((last - first).days + 1):
                    current = first + timedelta(days=offset)
                    if current not in available:
                        missing.append(MissingWeatherPeriod(start=current, end=current, reason="provider_gap"))
        if end > horizon:
            missing.append(MissingWeatherPeriod(start=max(start, horizon + timedelta(days=1)), end=end,
                                                reason="outside_forecast"))
        if provider_failed:
            status = "weather_provider_unavailable"
        elif not days:
            status = "forecast_unavailable"
        elif missing or any(day.missing_fields for day in days):
            status = "partial_forecast"
        else:
            status = "forecast"
        return WeatherResult(status=status, **base, retrieved_at=forecast.retrieved_at if forecast else None,
                             units=forecast.units if forecast else None, days=days, unavailable_periods=tuple(missing))


class KnowledgeProvider(Protocol):
    async def describe(self, scope: DestinationScope, args: KnowledgeArgs) -> KnowledgeResult: ...


class CatalogKnowledgeProvider:
    """Read one destination or one identity-checked nearby catalog listing."""

    def __init__(self, pois: POISearchService, identities: TrustedPOICatalog) -> None:
        self.pois = pois
        self.identities = identities

    async def describe(self, scope: DestinationScope, args: KnowledgeArgs) -> KnowledgeResult:
        if args.entity == "destination":
            if args.name and normalized_poi_name(args.name) != normalized_poi_name(scope.name):
                return KnowledgeResult(status="entity_mismatch")
            timezone = destination_timezone(scope)
            entity = KnowledgeEntity(
                kind="destination", name=scope.name, country_code=scope.country_code, timezone=timezone,
                source=KnowledgeSource(kind="geonames" if scope.geonameid else "saved_trip_destination",
                                       reference=scope.geonameid),
            )
            missing = tuple(name for name in ("country_code", "timezone") if getattr(entity, name) is None)
            return KnowledgeResult(status="grounded", entity=entity, missing_properties=missing)
        if args.name is None:
            return KnowledgeResult(status="name_required")
        return await asyncio.to_thread(self._attraction, scope, args.name)

    def _attraction(self, scope: DestinationScope, name: str) -> KnowledgeResult:
        resolution = resolve_attraction(self.pois, scope.latitude, scope.longitude, scope.country_code, name)
        if resolution.status == "not_found":
            return KnowledgeResult(status="attraction_not_found")
        if resolution.status == "ambiguous":
            return KnowledgeResult(status="ambiguous_attraction", choices=tuple(
                KnowledgeChoice(name=place.best.poi.name, distance_km=place.best.poi.distance_km,
                                category=place.best.poi.category, in_itinerary=place.best.in_itinerary)
                for place in resolution.places))
        row = None
        for member in resolution.place.members:  # any verified record of the one resolved place identifies it
            try:
                verified = self.identities.lookup(member.poi.poi_id)
            except SelectionError:
                continue
            if (verified.name, verified.latitude, verified.longitude) == (member.poi.name, member.poi.latitude,
                                                                          member.poi.longitude):
                row = member.poi
                break
        if row is None:
            return KnowledgeResult(status="source_unverified")
        entity = KnowledgeEntity(
            kind="attraction", name=verified.name, country_code=row.country_code, category=row.category,
            source=KnowledgeSource(kind="integrated_poi_catalog",
                                   reference=f"{verified.key.namespace}/{verified.key.record_id}",
                                   catalog_id=verified.catalog_id, snapshot_sha256=verified.snapshot_sha256,
                                   article_id=verified.provenance.get("article_id")),
        )
        missing = tuple(name for name in ("category", "country_code") if getattr(entity, name) is None)
        return KnowledgeResult(status="grounded", entity=entity, missing_properties=missing)


class KnowledgeAgent:
    def __init__(self, provider: KnowledgeProvider, rag: KnowledgeRag | None = None) -> None:
        self.provider = provider
        self.rag = rag

    @property
    def rag_enabled(self) -> bool:
        return self.rag is not None and self.rag.enabled

    async def knowledge(self, session: SupabaseSession, trip: TripContext, args: KnowledgeArgs) -> KnowledgeResult:
        # Conversational mode resolves identity for history/culture questions; the model answers them as clearly
        # labelled general knowledge. Operational questions always belong to the attraction-details tool.
        if args.topic != "profile" and not (conversational_mode.get() and args.topic in {"history", "other"}):
            return KnowledgeResult(status="unsupported_knowledge")
        scope = await verified_destination(session, trip)
        if scope is None:
            return KnowledgeResult(status="ambiguous_destination" if trip.destination_status == "ambiguous"
                                   else "destination_required")
        token = itinerary_hints.set(await itinerary_visits(session, trip) if args.entity == "attraction" and conversational_mode.get() else ())
        try:
            if self.rag_enabled and conversational_mode.get() and args.topic in {"history", "other"}:
                return await self._with_evidence(scope, args)
            return await self.provider.describe(scope, args)
        except DatasetUnavailable:
            return KnowledgeResult(status="knowledge_unavailable")
        finally:
            itinerary_hints.reset(token)

    async def _with_evidence(self, scope: DestinationScope, args: KnowledgeArgs) -> KnowledgeResult:
        """History/culture/general questions: retrieve destination-scoped Wikivoyage evidence (read-only, trip-scoped).

        The catalog identity is resolved first only to keep the existing clarification for ambiguous attractions and to add a
        verified alias; a name the catalog does not know does not block retrieval (neighbourhoods are not catalog attractions),
        and the evidence assessment decides what the answer may claim. The geographic scope is always the verified trip destination."""
        entity, names = None, []
        if args.entity == "attraction" and args.name:
            try:
                identity = await self.provider.describe(scope, args)
            except DatasetUnavailable:
                identity = None
            if identity is not None and identity.status == "ambiguous_attraction":
                return identity
            if identity is not None and identity.status == "grounded":
                entity = identity.entity
        elif args.entity == "destination":
            identity = await self.provider.describe(scope, args.model_copy(update={"name": None}))
            entity = identity.entity if identity.status == "grounded" else None
        for candidate in (args.name, entity.name if entity is not None and entity.kind == "attraction" else None):
            name = latin_name(candidate)
            if name and name.casefold() not in {item.casefold() for item in names}:
                names.append(name)
        found = await self.rag.search(scope, args, turn_question.get(), turn_provider.get(), tuple(names))
        return found.model_copy(update={"entity": entity})
