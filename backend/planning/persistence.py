from datetime import date, datetime, time
import re
from typing import Literal
from uuid import UUID

import httpx
from pydantic import AwareDatetime, BaseModel, JsonValue, TypeAdapter, ValidationError, computed_field
from starlette.concurrency import run_in_threadpool

from ..catalog_identity import ProviderKey, SelectionError
from ..config import Settings
from ..poi_registry import POIIdentityRegistry
from ..supabase import SupabaseError, SupabaseSession, _database_error, _read_rows, local_supabase_origin, supabase_request
from .models import Contract, PlanningProposal, PlanningRequest, SnapshotHash


class IdentityState(BaseModel):
    poi_id: str
    anchor_id: UUID
    effective_id: UUID
    source_effective_id: UUID | None
    source_version: int | None
    known: bool
    observations: list[dict]


class DatabaseState(BaseModel):
    trip_revision: AwareDatetime
    global_revision: AwareDatetime
    fingerprint: SnapshotHash
    identities: list[IdentityState]


class IdentitySync(BaseModel):
    anchor_id: UUID
    effective_id: UUID
    source_name: str
    source_record_id: str


class Receipt(BaseModel):
    version_id: UUID
    identities: list[IdentitySync]
    replayed: bool


class PlanSnapshot(Contract):
    schema_version: Literal[1] = 1
    request: PlanningRequest
    proposal: PlanningProposal
    acknowledged_assumptions: bool = False


class VersionSummary(BaseModel):
    id: UUID
    trip_id: UUID
    version_number: int
    status: Literal["draft", "active", "superseded"]
    created_at: datetime
    activated_at: datetime | None

    @computed_field
    @property
    def is_current(self) -> bool:
        return self.status == "active"


class VersionList(BaseModel):
    results: list[VersionSummary]


class VersionRecord(VersionSummary):
    plan_snapshot: PlanSnapshot | None


class ActiveVersion(VersionSummary):
    geonameid: str | None


class ActiveSnapshot(VersionSummary):
    plan_snapshot: JsonValue


class ItemDay(BaseModel):
    trip_date: date
    day_number: int


class ItemPOI(BaseModel):
    name: str
    latitude: float | None
    longitude: float | None


class VersionItem(BaseModel):
    id: UUID
    version_id: UUID
    day_id: UUID
    poi_id: UUID
    position: int
    planned_start: time | None
    planned_end: time | None
    estimated_duration_minutes: int | None
    estimated_travel_minutes: int | None
    day: ItemDay
    poi: ItemPOI


class SavedVersion(VersionRecord):
    items: list[VersionItem]


class ApprovalResponse(Contract):
    version: SavedVersion
    replayed: bool


VERSION_FIELDS = "id,trip_id,version_number,status,created_at,activated_at"
ITEM_FIELDS = ("id,version_id,day_id,poi_id,position,planned_start,planned_end,estimated_duration_minutes,"
               "estimated_travel_minutes,day:trip_days!fk_item_day_trip(trip_date,day_number),"
               "poi:poi_catalog!itinerary_items_poi_id_fkey(name,latitude,longitude)")
VERSION_ROWS = TypeAdapter(list[VersionSummary])
DETAIL_ROWS = TypeAdapter(list[VersionRecord])
ACTIVE_ROWS = TypeAdapter(list[ActiveVersion])
ITEM_ROWS = TypeAdapter(list[VersionItem])


def stale() -> SupabaseError:
    return SupabaseError(409, "planning_proposal_stale", "Planning inputs changed. Generate a new proposal.")


def _unconfirmed() -> SupabaseError:
    return SupabaseError(503, "planning_write_unconfirmed", "The approval could not be confirmed. Retry the same request.")


class PlanningPersistence:
    def __init__(self, settings: Settings, registry: POIIdentityRegistry, transport: httpx.AsyncBaseTransport | None):
        self.settings, self.registry, self.transport = settings, registry, transport

    async def _rpc(self, name, payload, adapter, *, write=False):
        secret = self.settings.supabase_server_secret
        if secret is None or not re.fullmatch(r"sb_secret_[A-Za-z0-9_-]{10,}", secret.get_secret_value()):
            raise SupabaseError(503, "planning_writer_unavailable", "The local planning service is unavailable.")
        async with httpx.AsyncClient(base_url=local_supabase_origin(self.settings.supabase_url),
                                     headers={"apikey": secret.get_secret_value()}, timeout=12, trust_env=False,
                                     follow_redirects=False, transport=self.transport) as client:
            try:
                response = await supabase_request(client, "POST", f"/rest/v1/rpc/{name}", json=payload)
            except SupabaseError:
                if write:
                    raise _unconfirmed() from None
                raise
        if response.status_code == 200:
            try:
                return adapter.validate_json(response.content)
            except ValidationError:
                if write:
                    raise _unconfirmed() from None
                raise SupabaseError(502, "planning_data_unavailable", "Planning state could not be read.") from None
        try:
            details = response.json()
        except ValueError:
            details = {}
        code = details.get("code") if isinstance(details, dict) else None
        if code == "42501":
            raise SupabaseError(404, "trip_not_found", "Trip not found.")
        if code == "TM010":
            raise stale()
        if code == "TM011":
            raise SupabaseError(409, "planning_idempotency_conflict", "The approval key belongs to different proposal content.")
        if code in {"23505", "23514", "22003"}:
            raise SupabaseError(409, "planning_persistence_conflict", "An itinerary day or POI identity conflicts with existing records.")
        if write and (response.status_code >= 500 or code in {"55P03", "40P01", "57014"}):
            raise _unconfirmed()
        raise SupabaseError(502, "planning_persistence_error", "The planning request could not be completed.")

    async def state(self, owner_id, trip_id, keys):
        return await self._rpc("read_planning_state_v1", {
            "p_user_id": str(owner_id), "p_trip_id": str(trip_id), "p_keys": keys,
        }, TypeAdapter(DatabaseState))

    async def resolve_saved_pois(self, owner_id: UUID, trip_id: UUID, ids: tuple[UUID, ...]) -> dict[UUID, UUID]:
        """Follow current redirects for UUIDs read from the owned saved version."""
        expected = {str(poi_id): poi_id for poi_id in ids}
        state = await self.state(owner_id, trip_id, [
            {"poi_id": key, "anchor_id": key} for key in expected
        ])
        if (len(state.identities) != len(expected)
                or {item.poi_id: item.anchor_id for item in state.identities if item.known} != expected):
            raise SupabaseError(409, "planning_identity_conflict", "Saved POI identities could not be resolved.")
        return {item.anchor_id: item.effective_id for item in state.identities}

    async def receipt(self, scope):
        name = "read_replan_receipt_v2" if "p_review_sha256" in scope else "read_planning_receipt_v1"
        return await self._rpc(name, scope, TypeAdapter(Receipt | None), write=True)

    async def commit(self, scope, **parameters):
        name = "approve_replan_proposal_v2" if "p_review_sha256" in scope else "approve_planning_proposal_v1"
        return await self._rpc(name, scope | parameters, TypeAdapter(Receipt), write=True)

    def _sync(self, receipt):
        for item in receipt.identities:
            key = ProviderKey(item.source_name, item.source_record_id)
            self.registry.record_promotion(key, item.anchor_id, item.effective_id, replay=receipt.replayed)

    async def sync(self, receipt):
        try:
            await run_in_threadpool(self._sync, receipt)
        except SelectionError:
            raise SupabaseError(503, "planning_identity_sync_pending",
                                "The itinerary was saved. Retry the same request to reconcile local identities.") from None


async def list_versions(session: SupabaseSession, trip_id: UUID, limit: int, offset: int) -> VersionList:
    await session.trip(trip_id)
    rows = await _read_rows(session.client, "itinerary_versions", VERSION_ROWS, {
        "trip_id": f"eq.{trip_id}", "select": VERSION_FIELDS, "order": "version_number.desc", "limit": limit, "offset": offset,
    })
    return VersionList(results=rows)


async def read_active_version(session: SupabaseSession, trip_id: UUID) -> ActiveVersion | None:
    """Read the current reference using the caller's owned-trip session and RLS."""
    rows = await _read_rows(session.client, "itinerary_versions", ACTIVE_ROWS, {
        "trip_id": f"eq.{trip_id}", "status": "eq.active", "limit": 1,
        "select": VERSION_FIELDS + ",geonameid:plan_snapshot->request->>geonameid",
    })
    if rows and (rows[0].trip_id != trip_id or not rows[0].is_current):
        raise _database_error()
    return rows[0] if rows else None


async def read_active_snapshot(session: SupabaseSession, trip_id: UUID, version_id: UUID) -> ActiveSnapshot:
    """Load the active snapshot in its original schema for a version-aware reader."""
    rows = await _read_rows(session.client, "itinerary_versions", TypeAdapter(list[ActiveSnapshot]), {
        "trip_id": f"eq.{trip_id}", "id": f"eq.{version_id}", "status": "eq.active", "limit": 1,
        "select": VERSION_FIELDS + ",plan_snapshot",
    })
    if not rows or rows[0].id != version_id or rows[0].trip_id != trip_id or not rows[0].is_current:
        raise stale()
    return rows[0]


async def read_version_items(
    session: SupabaseSession, trip_id: UUID, version_id: UUID, limit: int, offset: int = 0,
    *, chronological: bool = False,
) -> list[VersionItem]:
    """Read a bounded page from a version scoped by the caller's trip and RLS."""
    order = "day(trip_date).asc,position,id" if chronological else "day_id,position,id"
    items = await _read_rows(session.client, "itinerary_items", ITEM_ROWS, {
        "trip_id": f"eq.{trip_id}", "version_id": f"eq.{version_id}", "select": ITEM_FIELDS,
        "order": order, "limit": limit, "offset": offset,
    })
    if any(item.version_id != version_id for item in items):
        raise _database_error()
    return items


async def read_version(session: SupabaseSession, trip_id: UUID, version_id: UUID) -> SavedVersion:
    await session.trip(trip_id)
    rows = await _read_rows(session.client, "itinerary_versions", DETAIL_ROWS, {
        "trip_id": f"eq.{trip_id}", "id": f"eq.{version_id}", "select": VERSION_FIELDS + ",plan_snapshot", "limit": 1,
    })
    if not rows:
        raise SupabaseError(404, "itinerary_version_not_found", "Itinerary version not found for this trip.")
    items = []
    while True:
        page = await read_version_items(session, trip_id, version_id, 100, len(items))
        items.extend(page)
        if len(page) < 100:
            break
    items.sort(key=lambda item: (item.day.trip_date, item.position))
    row = rows[0]
    return SavedVersion(id=row.id, trip_id=row.trip_id, version_number=row.version_number, status=row.status,
                        created_at=row.created_at, activated_at=row.activated_at, plan_snapshot=row.plan_snapshot, items=items)
