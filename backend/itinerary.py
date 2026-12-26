from collections.abc import AsyncIterator, Callable
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response
from pydantic import TypeAdapter
from starlette.concurrency import run_in_threadpool

from .catalog_identity import SelectionError, TrustedPOICatalog
from .models import (
    DraftEdit, DraftInitializationRequest, DraftItinerary, DraftLayout, DraftLayoutItem, ErrorResponse, ItineraryDisplayResponse,
    ItineraryItem, ItineraryItemListResponse, POISelectionRequest,
)
from .poi_promotion import DraftItineraryWriter, PreparedSelection
from .poi_registry import POIIdentityRegistry
from .supabase import ITEM_FIELDS, VERSION_ROWS, SupabaseError, SupabaseSession, _database_error, _read_rows


MAX_DRAFT_ITEMS = 280


DRAFT_ROWS = TypeAdapter(list[DraftLayoutItem])


async def read_draft_layout(session: SupabaseSession, trip_id: UUID, registry: POIIdentityRegistry) -> DraftLayout:
    versions = await _read_rows(session.client, "itinerary_versions", VERSION_ROWS, {
        "trip_id": f"eq.{trip_id}", "status": "eq.draft", "select": "id,trip_id,status",
        "order": "version_number.desc", "limit": 1,
    })
    if not versions:
        return DraftLayout(version_id=None, items=[])
    version = versions[0]
    if version.trip_id != trip_id or version.status != "draft":
        raise _database_error()
    rows = await _read_rows(session.client, "itinerary_items", DRAFT_ROWS, {
        "trip_id": f"eq.{trip_id}", "version_id": f"eq.{version.id}", "order": "day(trip_date).asc,position,id",
        "select": (f"{ITEM_FIELDS},day:trip_days!fk_item_day_trip(trip_date),"
                   "poi:poi_catalog!itinerary_items_poi_id_fkey(name)"),
        "limit": MAX_DRAFT_ITEMS + 1,
    })
    if len(rows) > MAX_DRAFT_ITEMS:
        raise SupabaseError(409, "draft_capacity", "This draft exceeds the supported editor size.")
    if any(row.trip_id != trip_id or row.version_id != version.id for row in rows):
        raise _database_error()
    catalog_ids = await run_in_threadpool(registry.catalog_ids, {row.poi_id for row in rows})
    return DraftLayout(version_id=version.id, items=[
        row.model_copy(update={"catalog_id": catalog_ids.get(row.poi_id)}) for row in rows
    ])


async def prepare_selection(
    session: SupabaseSession, catalog: TrustedPOICatalog, trip_id: UUID, request: POISelectionRequest
) -> PreparedSelection:
    trip = await session.trip(trip_id)
    if trip.status != "draft":
        raise SelectionError(409, "trip_not_draft", "POIs can only be selected for a draft trip.")
    version = await session.itinerary_version(trip_id, request.version_id)
    if version.status != "draft":
        raise SelectionError(409, "itinerary_not_draft", "Published itinerary versions cannot be edited.")
    day = await session.trip_day(trip_id, request.day_id)
    destination_id = trip.destination.geonameid if trip.destination else None
    if await run_in_threadpool(catalog.is_accommodation, request.poi_id, destination_id):
        # Only NEW selections are refused; visits already saved in a draft or an approved version are never touched.
        raise SelectionError(422, "accommodation_not_selectable", "Accommodation is not offered as a tourist attraction.")
    if request.poi_id.startswith("ext:"):
        poi = await run_in_threadpool(catalog.lookup, request.poi_id,
                                      destination_id=trip.destination.geonameid if trip.destination else None)
    else:
        poi = await run_in_threadpool(catalog.lookup, request.poi_id)
    return PreparedSelection(session.user.id, trip_id, version.id, day.id, poi)


def create_itinerary_router(
    catalog: TrustedPOICatalog, writer: DraftItineraryWriter, authenticated: Callable[..., AsyncIterator[SupabaseSession]]
) -> APIRouter:
    router = APIRouter(prefix="/trips/{trip_id}/itinerary", tags=["itinerary"])

    @router.post("/draft", responses={404: {"model": ErrorResponse}, 409: {"model": ErrorResponse}})
    async def initialize_draft(
        trip_id: UUID, request: DraftInitializationRequest, session: SupabaseSession = Depends(authenticated),
    ) -> DraftItinerary:
        """Create or reuse an owned draft and its explicitly dated trip day."""
        await session.trip(trip_id)
        return await writer.initialize(session.user.id, trip_id, request.trip_date)

    @router.get("/draft", responses={404: {"model": ErrorResponse}, 409: {"model": ErrorResponse}})
    async def get_draft(trip_id: UUID, session: SupabaseSession = Depends(authenticated)) -> DraftLayout:
        """Read ordered selections in the latest owned draft."""
        await session.trip(trip_id)
        return await read_draft_layout(session, trip_id, writer.registry)

    @router.patch("/draft", status_code=204, responses={404: {"model": ErrorResponse}, 409: {"model": ErrorResponse}})
    async def edit_draft(trip_id: UUID, command: DraftEdit,
                         session: SupabaseSession = Depends(authenticated)) -> Response:
        """Move, reorder or remove one selection from the latest owned draft."""
        await session.trip(trip_id)
        await writer.edit(session.user.id, trip_id, command)
        return Response(status_code=204)

    @router.post("/selections", responses={404: {"model": ErrorResponse}, 409: {"model": ErrorResponse}})
    async def select_poi(
        trip_id: UUID, request: POISelectionRequest, session: SupabaseSession = Depends(authenticated),
    ) -> ItineraryItem:
        """Promote a trusted catalog POI and save or reuse its draft item atomically."""
        selection = await prepare_selection(session, catalog, trip_id, request)
        return await writer.select(selection)

    @router.get("/items", responses={404: {"model": ErrorResponse}})
    async def list_items(
        trip_id: UUID,
        session: SupabaseSession = Depends(authenticated),
        version_id: UUID | None = None,
        limit: int = Query(25, ge=1, le=100),
        offset: int = Query(0, ge=0, le=2_147_483_647),
    ) -> ItineraryItemListResponse:
        """List persisted itinerary items without resolving historical POI IDs."""
        await session.trip(trip_id)
        if version_id is not None:
            await session.itinerary_version(trip_id, version_id)
        return ItineraryItemListResponse(results=await session.itinerary_items(trip_id, version_id, limit, offset))

    @router.get("/items/display", responses={404: {"model": ErrorResponse}})
    async def list_display_items(
        trip_id: UUID,
        session: SupabaseSession = Depends(authenticated),
        limit: int = Query(25, ge=1, le=100),
        offset: int = Query(0, ge=0, le=2_147_483_647),
    ) -> ItineraryDisplayResponse:
        """Read an owned trip's saved items with dates, version numbers, and catalog names."""
        await session.trip(trip_id)
        return ItineraryDisplayResponse(results=await session.itinerary_display(trip_id, limit, offset))

    return router
