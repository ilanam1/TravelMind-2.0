import asyncio
import os
import sqlite3
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from hashlib import sha256
from time import time
from typing import Literal, Protocol
from urllib.parse import urlsplit
from urllib.parse import quote
from uuid import UUID

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ValidationError
from starlette.concurrency import run_in_threadpool

from .accommodation import external_is_accommodation
from .catalog_identity import SelectionError, TrustedPOICatalog
from .db import DatasetUnavailable
from .discovery_provider import DISCOVERY_LIMIT, TRACE, WEB_PRICES, DiscoveryUnavailable, SearchHit
from .discovery_store import DiscoveryEvidence, DiscoveryOffer, DiscoveryOverlay, VerifiedPlace, km_between
from .demo_mode import manual_refresh
from .intelligence_policy import LIMIT_SCOPES, UsagePolicy, estimate_usd, load_policy
from .models import TripDestination
from .personalized_memory import PersonalizedMemoryAgent
from .pois import POISearchService, identity_labels, normalized_poi_name
from .preference_store import PreferenceStore
from .recommendation_api import recommendation_preferences
from .recommendations.features import category_key
from .supabase import SupabaseError, SupabaseSession

MAX_ATTEMPTS = 4  # development default; the active usage policy sets the real value (discovery_daily_requests)
FRESH_SECONDS = 24 * 60 * 60
FAILURE_SECONDS = 120
LEASE_SECONDS = 65


class DiscoveryProvider(Protocol):
    async def discover(self, destination: TripDestination, interests: tuple[str, ...]) -> list[tuple[SearchHit, VerifiedPlace | None]]: ...


class DiscoveryResult(BaseModel):
    status: Literal["available", "reused", "disabled", "unavailable", "busy", "limit_reached"]
    validated_count: int = 0
    # Why a limit was reached: "discovery" = the daily sourced-search allowance, otherwise the shared budget scope.
    limit_scope: Literal["discovery", "global", "user"] | None = None


class DiscoveryStatus(BaseModel):
    enabled: bool
    offers: list[DiscoveryOffer]
    context: str | None = None
    provider_state: Literal["enabled", "disabled", "provider_unconfigured"] = "disabled"
    # False in the local demo: the page must not start a paid refresh by itself (the user presses the refresh button).
    auto_refresh: bool = True


class DiscoveryAgent:
    def __init__(self, provider: DiscoveryProvider | None, overlay: DiscoveryOverlay,
                 pois: POISearchService, identities: TrustedPOICatalog, policy: UsagePolicy | None = None):
        self.provider, self.overlay, self.pois, self.identities = provider, overlay, pois, identities
        self.policy = policy or load_policy()
        self._busy = asyncio.Lock()

    def context(self, destination: TripDestination, interests: tuple[str, ...]) -> str:
        identity = (destination.geonameid, destination.country_code, destination.latitude, destination.longitude,
                    tuple(sorted(interests)), getattr(self.provider, "model", "fixture"))
        return "discovery:" + sha256(repr(identity).encode()).hexdigest()

    def _guide_offer(self, destination: TripDestination, hit: SearchHit) -> DiscoveryOffer | None:
        matches = self.pois.guide_matches(destination.latitude, destination.longitude, hit.name,
                                         destination.country_code, destination.name)
        if (not matches or any(category_key(row["category"]) != hit.category for row in matches)
                or any(km_between(matches[0]["latitude"], matches[0]["longitude"], row["latitude"],
                                  row["longitude"]) > .035 for row in matches[1:])):
            return None
        for row in matches:
            try:
                local = self.identities.lookup(row["poi_id"])
            except SelectionError:
                continue
            article = quote(row["article_title"].replace(" ", "_"), safe="/")
            evidence = DiscoveryEvidence(
                source_url=f"https://en.wikivoyage.org/wiki/{article}", source_name="Wikivoyage destination guide",
                retrieved_at=datetime.now(UTC), prominence="destination_guide",
                source_summary="Listed in the destination guide and matched to the local catalog.",
            )
            return DiscoveryOffer(catalog_id=local.catalog_id, evidence=evidence)
        return None

    def _offers(self, destination: TripDestination, hits: list[tuple[SearchHit, VerifiedPlace | None]]) -> list[DiscoveryOffer]:
        staged = {}
        for hit, place in hits[:DISCOVERY_LIMIT]:
            if place is not None and external_is_accommodation(place.name, place.category):
                continue
            if place is None:
                guide = self._guide_offer(destination, hit)
                if guide:
                    staged.setdefault(guide.catalog_id, guide)
                continue
            names = {normalized_poi_name(name) for name in (place.name, *place.aliases)}
            if (hit.wikidata_id != place.wikidata_id or place.country_code != destination.country_code
                    or km_between(destination.latitude, destination.longitude, place.latitude, place.longitude) > 15
                    or (place.latitude, place.longitude) == (0, 0)
                    or normalized_poi_name(hit.name) not in names):
                continue
            nearby = self.pois.named_matches(place.latitude, place.longitude, .15, place.name, place.country_code, 10)
            for alias in (hit.name, *place.aliases[:2]):
                if normalized_poi_name(alias) != normalized_poi_name(place.name):
                    seen = {row.poi_id for row in nearby}
                    nearby.extend(row for row in self.pois.named_matches(
                        place.latitude, place.longitude, .15, alias, place.country_code, 10) if row.poi_id not in seen)
            metadata = identity_labels(self.pois.db, self.pois.path, [row.poi_id for row in nearby])
            matches = []
            tagged = []
            for row in nearby:
                data = metadata.get(row.poi_id, {})
                identifiers = {data.get(key) for key in ("wikidata", "wikidata_osm", "wikidata_wv")} - {"", None}
                labels = {normalized_poi_name(value) for value in (row.name, data.get("name_en"),
                          data.get("osm_name_raw"), data.get("wv_name")) if value}
                if identifiers == {place.wikidata_id}:
                    tagged.append(row)
                if names & labels:
                    matches.append(row)
            if tagged:
                matches = sorted(tagged, key=lambda row: (not row.poi_id.startswith("osm:"), row.distance_km, row.poi_id))[:1]
            if len(matches) > 1 or (matches and category_key(matches[0].category) != place.category):
                continue
            local_id = None
            if matches:
                try:
                    local_id = self.identities.lookup(matches[0].poi_id).catalog_id
                except SelectionError:
                    continue
            try:
                source = hit.source_url if hit.popularity_quote else f"https://www.wikidata.org/wiki/{place.wikidata_id}"
                evidence = DiscoveryEvidence(
                    source_url=source, source_name=urlsplit(source).hostname or "",
                    retrieved_at=datetime.now(UTC), wikidata_id=place.wikidata_id,
                    source_summary="Name, coordinates and country checked against Wikidata.",
                    address=place.address, popularity_quote=hit.popularity_quote,
                    prominence="multilingual_reference" if place.multilingual_reference else None,
                )
            except ValueError:
                continue
            identifier = local_id or place.catalog_id
            if identifier in staged:
                continue
            staged[identifier] = DiscoveryOffer(catalog_id=identifier, evidence=evidence,
                                                external_place=None if local_id else place)
        return self.overlay.store(destination.geonameid, list(staged.values()))

    @property
    def _limits(self) -> dict:
        """Discovery has its own request counter; money, monthly and per-user limits are the shared policy limits."""
        policy = self.policy
        return {"daily_requests": policy.discovery_daily_requests, "daily_usd": policy.daily_usd,
                "monthly_requests": policy.monthly_requests, "monthly_usd": policy.monthly_usd,
                "user_daily_requests": policy.user_daily_requests, "attraction_daily_requests": policy.attraction_daily_requests}

    async def refresh(self, destination: TripDestination, interests: tuple[str, ...], *,
                      user: str | None = None) -> DiscoveryResult:
        if self.provider is None or not self.policy.valid:
            return DiscoveryResult(status="disabled")
        context = self.context(destination, interests)
        if self._busy.locked():
            return DiscoveryResult(status="busy")
        async with self._busy:
            now = int(time())
            try:
                claimed, cached = await run_in_threadpool(self.overlay.claim, context, now, LEASE_SECONDS)
                if not claimed:
                    if cached is None:
                        return DiscoveryResult(status="busy")
                    result = DiscoveryResult.model_validate_json(cached)
                    return result.model_copy(update={"status": "reused"}) if result.status == "available" else result
                result, ttl = DiscoveryResult(status="unavailable"), FAILURE_SECONDS
                trace: dict = {}
                reservation = None
                trace_token = TRACE.set(trace)
                try:
                    estimate = estimate_usd(getattr(self.provider, "model", ""), "discovery", WEB_PRICES)
                    # Reserved before dispatch in the shared ledger (own daily counter, shared USD/monthly/user limits).
                    reservation, refusal = await run_in_threadpool(
                        self.overlay.reserve_spend, "discovery", now, self._limits, subject=user, identity=None,
                        kind="discovery", estimate=estimate)
                    if reservation is None:
                        scope = "discovery" if refusal == "global_daily_requests" else LIMIT_SCOPES.get(refusal or "", "global")
                        result = DiscoveryResult(status="limit_reached", limit_scope=scope)
                        if scope == "user":
                            ttl = 0  # a personal limit must not be reused for other users of the same destination
                    else:
                        async with asyncio.timeout(40):
                            hits = await self.provider.discover(destination, interests)
                            offers = await run_in_threadpool(self._offers, destination, hits)
                        result = DiscoveryResult(status="available", validated_count=len(offers))
                        ttl = FRESH_SECONDS
                except (DiscoveryUnavailable, DatasetUnavailable, sqlite3.Error, OSError, ValidationError, TimeoutError):
                    pass
                finally:
                    TRACE.reset(trace_token)
                    if reservation is not None:  # an unknown cost keeps the conservative reserve charged
                        try:
                            await run_in_threadpool(self.overlay.settle_spend, reservation, trace.get("estimated_usd"))
                        except (OSError, sqlite3.Error):
                            pass
                    await run_in_threadpool(self.overlay.finish, context, now + LEASE_SECONDS, int(time()) + ttl,
                                            result.model_dump_json())
            except (sqlite3.Error, OSError, ValidationError):
                return DiscoveryResult(status="unavailable")
            return result


def create_discovery_router(agent: DiscoveryAgent, memory: PersonalizedMemoryAgent,
                            authenticated: Callable[..., AsyncIterator[SupabaseSession]]) -> APIRouter:
    router = APIRouter()

    async def preference_context(session: SupabaseSession, trip_id: UUID) -> tuple[str, ...]:
        preferences, _ = await recommendation_preferences(PreferenceStore(session), trip_id, memory)
        return tuple(f"{item.interest.value} ({item.weight}/5)" for item in preferences.interests if item.weight)

    @router.get("/trips/{trip_id}/discovery", tags=["discovery"])
    async def discovery_status(trip_id: UUID, session: SupabaseSession = Depends(authenticated)) -> DiscoveryStatus:
        """Read saved source evidence without using the web provider."""
        trip = await session.trip(trip_id)
        if trip.destination is None:
            return DiscoveryStatus(enabled=False, offers=[])
        try:
            offers = await run_in_threadpool(agent.overlay.offers, trip.destination.geonameid)
        except (OSError, sqlite3.Error, ValidationError):
            offers = []
        context = None
        if agent.provider:
            key = agent.context(trip.destination, await preference_context(session, trip_id))
            try:
                if not await run_in_threadpool(agent.overlay.has_context, key, int(time())):
                    context = key
            except (OSError, sqlite3.Error):
                pass
        state = ("enabled" if agent.provider else "provider_unconfigured"
                 if os.environ.get("TRAVELMIND_DISCOVERY_ALLOW_LIVE") == "1" else "disabled")
        return DiscoveryStatus(enabled=agent.provider is not None, offers=offers, context=context, provider_state=state,
                               auto_refresh=not manual_refresh())

    @router.post("/trips/{trip_id}/discovery", tags=["discovery"])
    async def discover(trip_id: UUID, session: SupabaseSession = Depends(authenticated)) -> DiscoveryResult:
        """Resolve or refresh the owned trip's applicable destination and preference context."""
        trip = await session.trip(trip_id)
        if agent.provider is None:
            return DiscoveryResult(status="disabled")
        if trip.destination is None:
            raise SupabaseError(409, "destination_required", "Save a trip destination before discovering attractions.")
        interests = await preference_context(session, trip_id)
        return await agent.refresh(trip.destination, interests, user=str(session.user.id))

    return router
