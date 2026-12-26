import re
from dataclasses import dataclass
from datetime import date
from uuid import UUID

import httpx
from pydantic import BaseModel, ValidationError
from starlette.concurrency import run_in_threadpool

from .catalog_identity import AcceptedCatalogPOI, SelectionError
from .config import Settings
from .models import DraftEdit, DraftItinerary, ItineraryItem
from .poi_registry import POIIdentityRegistry
from .supabase import local_supabase_origin

WRITER_ERRORS = {
    "42501": (404, "trip_not_found", "Trip not found."),
    "TM001": (409, "trip_not_draft", "This trip is no longer a draft."),
    "TM002": (409, "trip_dates_required", "Set both trip start and end dates before planning an itinerary."),
    "TM003": (422, "trip_date_out_of_range", "The itinerary day must be within the trip date range."),
    "TM004": (404, "itinerary_version_not_found", "Itinerary version not found for this trip."),
    "TM005": (409, "itinerary_not_draft", "Published itinerary versions cannot be edited."),
    "TM006": (404, "trip_day_not_found", "Day not found for this trip."),
    "TM007": (409, "draft_conflict", "The draft changed or a selection is locked. Reload the itinerary."),
    "TM008": (409, "draft_duplicate", "That day already contains this attraction."),
    "22003": (409, "itinerary_capacity", "No additional itinerary position or number can be allocated."),
}


@dataclass(frozen=True)
class PreparedSelection:
    user_id: UUID
    trip_id: UUID
    version_id: UUID
    day_id: UUID
    poi: AcceptedCatalogPOI


class SavedSelection(BaseModel):
    effective_poi_id: UUID
    item: ItineraryItem


def _write_unconfirmed() -> SelectionError:
    return SelectionError(503, "draft_write_unconfirmed", "The draft write could not be confirmed. Retry the same request.")


def promotion_sources(poi: AcceptedCatalogPOI) -> list[dict]:
    return [{
        "source_name": poi.key.namespace, "source_record_id": poi.key.record_id,
        **({"source_url": verified} if (verified := poi.provenance.get("verified_url")) else {}),
        "source_metadata": {"catalog_id": poi.catalog_id, "snapshot_sha256": poi.snapshot_sha256, **poi.provenance},
    }]


class DraftItineraryWriter:
    """Call the trusted local itinerary writers without forwarding the user's bearer token."""

    def __init__(
        self, settings: Settings, registry: POIIdentityRegistry, transport: httpx.AsyncBaseTransport | None = None
    ) -> None:
        self.settings = settings
        self.registry = registry
        self.transport = transport

    def _client(self) -> httpx.AsyncClient:
        origin = local_supabase_origin(self.settings.supabase_url)
        secret = self.settings.supabase_server_secret
        if secret is None or not re.fullmatch(r"sb_secret_[A-Za-z0-9_-]{10,}", secret.get_secret_value()):
            raise SelectionError(503, "draft_writer_not_configured", "The local draft writer is not configured.")
        return httpx.AsyncClient(
            base_url=origin, headers={"apikey": secret.get_secret_value()}, timeout=8.0,
            trust_env=False, follow_redirects=False, transport=self.transport,
        )

    async def _rpc(self, client: httpx.AsyncClient, rpc: str, payload: dict) -> bytes:
        try:
            response = await client.post(f"/rest/v1/rpc/{rpc}", json=payload)
        except httpx.RequestError:
            raise _write_unconfirmed() from None
        if response.status_code == 200:
            return response.content
        try:
            error = response.json()
        except ValueError:
            error = {}
        code = error.get("code") if isinstance(error, dict) else None
        if isinstance(code, str) and code in WRITER_ERRORS:
            raise SelectionError(*WRITER_ERRORS[code])
        if code == "23505":
            if rpc == "select_draft_poi":
                raise SelectionError(409, "poi_source_conflict", "The provider identity requires reconciliation.")
            raise SelectionError(409, "draft_conflict", "The date or draft conflicts with an existing itinerary row.")
        if code in ("55P03", "40P01") or response.status_code >= 500 or response.status_code == 429:
            raise _write_unconfirmed()
        raise SelectionError(502, "draft_writer_error", "The local draft writer rejected the request.")

    async def initialize(self, user_id: UUID, trip_id: UUID, trip_date: date) -> DraftItinerary:
        async with self._client() as client:
            body = await self._rpc(client, "initialize_draft_itinerary", {
                "p_user_id": str(user_id), "p_trip_id": str(trip_id), "p_trip_date": trip_date.isoformat(),
            })
        try:
            result = DraftItinerary.model_validate_json(body)
        except ValidationError:
            raise _write_unconfirmed() from None
        if result.trip_id != trip_id or result.trip_date != trip_date:
            raise _write_unconfirmed()
        return result

    async def edit(self, user_id: UUID, trip_id: UUID, command: DraftEdit) -> None:
        payload = {"user_id": str(user_id), "trip_id": str(trip_id), **command.model_dump(mode="json")}
        async with self._client() as client:
            reply = await self._rpc(client, "edit_draft_item", {"p_" + key: value for key, value in payload.items()})
        if reply.strip() != b"true":
            raise _write_unconfirmed()

    async def select(self, selection: PreparedSelection) -> ItineraryItem:
        poi = selection.poi
        async with self._client() as client:
            identity = await run_in_threadpool(self.registry.reserve, poi)
            body = await self._rpc(client, "select_draft_poi", {
                "p_user_id": str(selection.user_id), "p_trip_id": str(selection.trip_id),
                "p_version_id": str(selection.version_id), "p_day_id": str(selection.day_id),
                # PostgreSQL resolves redirects from the original anchor under its identity lock.
                "p_poi_id": str(identity.canonical_id), "p_name": poi.name,
                "p_latitude": poi.latitude, "p_longitude": poi.longitude,
                "p_sources": promotion_sources(poi),
            })
        try:
            result = SavedSelection.model_validate_json(body)
        except ValidationError:
            raise _write_unconfirmed() from None
        item = result.item
        if (item.trip_id, item.version_id, item.day_id) != (selection.trip_id, selection.version_id, selection.day_id):
            raise _write_unconfirmed()

        try:
            await run_in_threadpool(self.registry.record_promotion, poi.key, identity.canonical_id, result.effective_poi_id)
        except SelectionError:
            raise SelectionError(503, "selection_recording_failed", "The itinerary item was saved. Retry to record the POI identity locally.") from None
        return item
