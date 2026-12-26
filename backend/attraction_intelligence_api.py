from uuid import UUID

from fastapi import APIRouter, Depends, Query
from starlette.concurrency import run_in_threadpool

from .attraction_intelligence import AttractionDetails, AttractionIntelligence, Target
from .catalog_identity import SelectionError, TrustedPOICatalog
from .demo_mode import manual_refresh
from .discovery_store import km_between
from .poi_registry import POIIdentityRegistry, canonical_anchor
from .supabase import SupabaseSession


async def listed_website(catalog, poi_id: str) -> str | None:
    """The catalog's own website for a record, as a pointer only. It is optional: any problem simply means no pointer."""
    lookup = getattr(catalog, "listed_website", None)
    if lookup is None:
        return None
    try:
        return await run_in_threadpool(lookup, poi_id)
    except Exception:  # noqa: BLE001 - an optional pointer must never fail the details response
        return None


def create_intelligence_router(agent: AttractionIntelligence, catalog: TrustedPOICatalog,
                               registry: POIIdentityRegistry, authenticated) -> APIRouter:
    router = APIRouter(tags=["attraction intelligence"])
    path = "/trips/{trip_id}/attraction-intelligence"

    async def target_for(session, trip_id, poi_id):
        trip = await session.trip(trip_id)
        destination = trip.destination
        if not destination:
            raise SelectionError(409, "trip_destination_required", "Select a saved destination first.")
        poi = await run_in_threadpool(catalog.lookup, poi_id, destination_id=destination.geonameid)
        if km_between(poi.latitude, poi.longitude, destination.latitude, destination.longitude) > 200:
            raise SelectionError(404, "catalog_poi_not_found", "This attraction is outside the trip destination.")
        anchor = canonical_anchor(poi.key)
        identity = await run_in_threadpool(registry.effective_id, anchor)
        wikidata = poi.key.record_id if poi.key.namespace == "tm:external:wikidata" else None
        if not wikidata and agent.provider is not None:
            matched = await run_in_threadpool(agent.overlay.destination_wikidata_ids, destination.geonameid)
            wikidata = matched.get(poi.catalog_id)
        return Target(identity or anchor, poi.name, poi.latitude, poi.longitude, wikidata), anchor, destination

    @router.get(path)
    async def details(trip_id: UUID, poi_id: str = Query(min_length=1, max_length=256),
                      session: SupabaseSession = Depends(authenticated)) -> AttractionDetails:
        target, anchor, _ = await target_for(session, trip_id, poi_id)
        found = await run_in_threadpool(agent.details, target.identity, anchor=anchor)
        website = await listed_website(catalog, poi_id)
        return found.model_copy(update={"auto_refresh": not manual_refresh(), "listed_website": website})

    @router.post(path)
    async def refresh(trip_id: UUID, poi_id: str = Query(min_length=1, max_length=256),
                      session: SupabaseSession = Depends(authenticated)) -> AttractionDetails:
        target, anchor, destination = await target_for(session, trip_id, poi_id)
        status = await agent.refresh((target,), destination.name, destination.timezone, user=str(session.user.id)) if destination.timezone else "unavailable"
        found = await run_in_threadpool(agent.details, target.identity, status, anchor=anchor)
        website = await listed_website(catalog, poi_id)
        return found.model_copy(update={"auto_refresh": not manual_refresh(), "listed_website": website})

    return router
