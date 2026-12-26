import base64
import json
import re
from decimal import Decimal
from ipaddress import ip_address
from typing import TypeVar
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from pydantic import BaseModel, Field, TypeAdapter, ValidationError

from .config import Settings
from .models import (
    CurrentUserResponse, ItineraryDay, ItineraryDisplayItem, ItineraryItem, ItineraryVersion,
    Trip, TripCreate, TripDates, TripDestination,
)

TRIP_FIELDS = "id,user_id,title,status,start_date,end_date,travelers_count,created_at,updated_at"
TRIP_DESTINATION_EMBED = (
    "destination_rows:trip_destinations(geonameid,name:destination_name,country_code,"
    "admin1_code,admin2_code,latitude,longitude,timezone)"
)
TRIP_DESTINATION_FILTER = {"destination_rows.geonameid": "not.is.null"}
TRIP_ROWS = TypeAdapter(list[Trip])
VERSION_ROWS = TypeAdapter(list[ItineraryVersion])
DAY_ROWS = TypeAdapter(list[ItineraryDay])
ITEM_ROWS = TypeAdapter(list[ItineraryItem])
DISPLAY_ROWS = TypeAdapter(list[ItineraryDisplayItem])
ITEM_FIELDS = "id,trip_id,version_id,day_id,poi_id,position,is_locked,created_at"
Row = TypeVar("Row", bound=BaseModel)


class SupabaseError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


class AuthUser(BaseModel):
    id: UUID
    email: str | None = None
    user_metadata: dict = Field(default_factory=dict, repr=False)


class Profile(BaseModel):
    id: UUID
    display_name: str | None
    preferred_language: str


PROFILE_ROWS = TypeAdapter(list[Profile])


class TripDestinationRows(BaseModel):
    destination_rows: list[TripDestination] = Field(default_factory=list, max_length=1, exclude=True)

    @property
    def saved_destination(self) -> TripDestination | None:
        return next(iter(self.destination_rows), None)


class StoredTrip(Trip, TripDestinationRows):
    pass


STORED_TRIP_ROWS = TypeAdapter(list[StoredTrip])


def invalid_token() -> SupabaseError:
    return SupabaseError(401, "invalid_token", "A valid Supabase user access token is required.")


def _database_error() -> SupabaseError:
    return SupabaseError(502, "database_error", "The local trip data request could not be completed.")


def _trip_not_found() -> SupabaseError:
    return SupabaseError(404, "trip_not_found", "Trip not found.")


def require_matching_destination(destination: TripDestination | None, geonameid: str) -> None:
    if destination is not None and geonameid != destination.geonameid:
        raise SupabaseError(409, "trip_destination_mismatch", "Use the saved destination for this trip.")


def user_token_claims(token: str) -> dict[str, object]:
    """Parse claims for rejection checks. Auth must still verify the signed token."""
    if len(token) > 8192 or not re.fullmatch(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", token):
        raise invalid_token()
    payload = token.split(".")[1]
    try:
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (ValueError, RecursionError):
        raise invalid_token() from None
    if not isinstance(claims, dict) or claims.get("role") != "authenticated":
        raise invalid_token()
    return claims


def local_supabase_origin(url: str) -> str:
    try:
        parsed = urlsplit(url)
        host = ip_address(parsed.hostname or "")
        port = parsed.port
        if (
            not host.is_loopback or parsed.scheme not in {"http", "https"} or port is None
            or parsed.username is not None or parsed.path not in {"", "/"} or parsed.query or parsed.fragment
        ):
            raise ValueError
    except ValueError:
        raise SupabaseError(503, "supabase_not_configured", "A local Supabase API origin is required.") from None
    authority = f"[{host}]" if host.version == 6 else str(host)
    return f"{parsed.scheme}://{authority}:{port}"


def supabase_client(
    settings: Settings, transport: httpx.AsyncBaseTransport | None, token: str | None = None,
) -> httpx.AsyncClient:
    origin = local_supabase_origin(settings.supabase_url)
    key = settings.supabase_publishable_key
    if key is None or not re.fullmatch(r"sb_publishable_[A-Za-z0-9_-]{10,}", key.get_secret_value()):
        raise SupabaseError(503, "supabase_not_configured", "A local Supabase publishable key is required.")
    headers = {"apikey": key.get_secret_value()}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    return httpx.AsyncClient(
        base_url=origin,
        headers=headers,
        timeout=5.0,
        trust_env=False,
        follow_redirects=False,
        transport=transport,
    )


def user_client(settings: Settings, token: str, transport: httpx.AsyncBaseTransport | None) -> httpx.AsyncClient:
    return supabase_client(settings, transport, token)


async def supabase_request(client: httpx.AsyncClient, method: str, path: str, **kwargs) -> httpx.Response:
    try:
        response = await client.request(method, path, **kwargs)
    except httpx.RequestError:
        raise SupabaseError(503, "supabase_unavailable", "The local Supabase API is unavailable.") from None
    if response.status_code >= 500 or response.status_code == 429:
        raise SupabaseError(503, "supabase_unavailable", "The local Supabase API is unavailable.")
    return response


async def verify_user(client: httpx.AsyncClient, claims: dict[str, object]) -> AuthUser:
    response = await supabase_request(client, "GET", "/auth/v1/user")
    if response.status_code in {400, 401, 403}:
        raise invalid_token()
    if response.status_code != 200:
        raise SupabaseError(502, "auth_error", "Supabase could not verify the current user.")
    try:
        user = AuthUser.model_validate_json(response.content)
    except ValidationError:
        raise SupabaseError(502, "auth_error", "Supabase could not verify the current user.") from None
    if claims.get("sub") != str(user.id):
        raise invalid_token()
    return user


async def _read_rows(
    client: httpx.AsyncClient, resource: str, adapter: TypeAdapter[list[Row]], params: dict[str, str | int],
    *, exact_numbers: bool = False,
) -> list[Row]:
    response = await supabase_request(client, "GET", f"/rest/v1/{resource}", params=params)
    if response.status_code == 401:
        raise invalid_token()
    if response.status_code != 200:
        raise _database_error()
    return _decode_rows(response, adapter, exact_numbers=exact_numbers)


def _decode_rows(
    response: httpx.Response, adapter: TypeAdapter[list[Row]], *, exact_numbers: bool = False,
) -> list[Row]:
    try:
        if exact_numbers:
            return adapter.validate_python(response.json(parse_float=Decimal))
        return adapter.validate_json(response.content)
    except (ValueError, RecursionError):
        raise _database_error() from None


class SupabaseSession:
    def __init__(self, client: httpx.AsyncClient, user: AuthUser) -> None:
        self.client = client
        self.user = user

    async def me(self) -> CurrentUserResponse:
        profiles = await _read_rows(self.client, "profiles", PROFILE_ROWS, {
            "id": f"eq.{self.user.id}", "select": "id,display_name,preferred_language", "limit": 1,
        })
        profile = profiles[0] if profiles else None
        if profile and profile.id != self.user.id:
            raise _database_error()
        meta = self.user.user_metadata
        names = {key: value.strip() or None for key in ("first_name", "last_name")
                 if isinstance(value := meta.get(key), str)}
        return CurrentUserResponse(
            id=self.user.id, email=self.user.email,
            first_name=names.get("first_name"), last_name=names.get("last_name"),
            display_name=profile.display_name if profile else None,
            preferred_language=profile.preferred_language if profile else None,
        )

    async def create_trip(self, trip: TripCreate) -> Trip:
        payload = trip.model_dump(mode="json", exclude={"destination_geonameid"}, exclude_unset=True, exclude_none=True)
        payload["user_id"] = str(self.user.id)
        response = await supabase_request(
            self.client, "POST", "/rest/v1/trips", params={"select": TRIP_FIELDS},
            headers={"Prefer": "return=representation"}, json=payload,
        )
        if response.status_code == 401:
            raise invalid_token()
        if response.status_code == 409:
            try:
                problem = response.json()
            except ValueError:
                raise _database_error() from None
            if isinstance(problem, dict) and problem.get("code") == "23503":
                raise SupabaseError(409, "profile_required", "An existing profile is required to create a trip.")
        if response.status_code != 201:
            raise _database_error()
        try:
            rows = TRIP_ROWS.validate_json(response.content)
        except ValidationError:
            raise _database_error() from None
        if len(rows) != 1 or rows[0].user_id != self.user.id:
            raise _database_error()
        return rows[0]

    async def create_trip_with_destination(
        self, trip: TripCreate, destination: TripDestination, settings: Settings,
        transport: httpx.AsyncBaseTransport | None,
    ) -> Trip:
        secret = settings.supabase_server_secret
        if secret is None or not re.fullmatch(r"sb_secret_[A-Za-z0-9_-]{10,}", secret.get_secret_value()):
            raise SupabaseError(503, "trip_writer_not_configured", "The local trip writer is not configured.")
        trip_fields = trip.model_dump(mode="json", exclude={"destination_geonameid"})
        parameters = {"user_id": str(self.user.id), **trip_fields, **destination.model_dump(mode="json")}
        async with httpx.AsyncClient(
            base_url=local_supabase_origin(settings.supabase_url), headers={"apikey": secret.get_secret_value()},
            timeout=8.0, trust_env=False, follow_redirects=False, transport=transport,
        ) as client:
            response = await supabase_request(
                client, "POST", "/rest/v1/rpc/create_trip_with_destination",
                json={"p_" + key: value for key, value in parameters.items()},
            )
        try:
            if response.status_code == 409 and response.json().get("code") == "23503":
                raise SupabaseError(409, "profile_required", "An existing profile is required to create a trip.")
            if response.status_code != 200:
                raise _database_error()
            result = Trip.model_validate_json(response.content)
        except (ValueError, AttributeError, RecursionError):
            raise _database_error() from None
        if result.user_id != self.user.id or result.destination != destination:
            raise _database_error()
        return result

    async def list_trips(self, limit: int, offset: int) -> list[Trip]:
        rows = await _read_rows(self.client, "trips", STORED_TRIP_ROWS, {
            "select": f"{TRIP_FIELDS},{TRIP_DESTINATION_EMBED}", **TRIP_DESTINATION_FILTER, "user_id": f"eq.{self.user.id}",
            "order": "created_at.desc,id.desc", "limit": limit, "offset": offset,
        })
        if any(trip.user_id != self.user.id for trip in rows):
            raise _database_error()
        return [Trip.model_validate({**trip.model_dump(), "destination": trip.saved_destination}) for trip in rows]

    async def trip(self, trip_id: UUID) -> Trip:
        rows = await _read_rows(self.client, "trips", STORED_TRIP_ROWS, {
            "select": f"{TRIP_FIELDS},{TRIP_DESTINATION_EMBED}", **TRIP_DESTINATION_FILTER,
            "user_id": f"eq.{self.user.id}", "id": f"eq.{trip_id}", "limit": 1,
        })
        if not rows or rows[0].id != trip_id or rows[0].user_id != self.user.id:
            raise _trip_not_found()
        return Trip.model_validate({**rows[0].model_dump(), "destination": rows[0].saved_destination})

    async def set_missing_trip_dates(self, trip_id: UUID, dates: TripDates) -> Trip:
        trip = await self.trip(trip_id)
        if (trip.start_date, trip.end_date) == (dates.start_date, dates.end_date):
            return trip
        if trip.status != "draft" or (trip.start_date is not None and trip.end_date is not None):
            raise SupabaseError(409, "trip_dates_already_set", "Only a draft trip with missing dates can set its dates here.")
        response = await supabase_request(self.client, "PATCH", "/rest/v1/trips", params={
            "id": f"eq.{trip_id}", "user_id": f"eq.{self.user.id}", "status": "eq.draft",
            "updated_at": f"eq.{trip.updated_at.isoformat()}", "select": TRIP_FIELDS,
        }, headers={"Prefer": "return=representation"}, json=dates.model_dump(mode="json"))
        if response.status_code == 401:
            raise invalid_token()
        if response.status_code != 200:
            raise _database_error()
        rows = _decode_rows(response, TRIP_ROWS)
        if not rows:
            raise SupabaseError(409, "trip_dates_conflict", "The trip changed. Reload and review its dates.")
        if len(rows) != 1 or rows[0].id != trip_id or rows[0].user_id != self.user.id:
            raise _database_error()
        return rows[0].model_copy(update={"destination": trip.destination})

    async def itinerary_version(self, trip_id: UUID, version_id: UUID) -> ItineraryVersion:
        rows = await _read_rows(self.client, "itinerary_versions", VERSION_ROWS, {
            "select": "id,trip_id,status", "trip_id": f"eq.{trip_id}", "id": f"eq.{version_id}", "limit": 1,
        })
        if not rows or rows[0].trip_id != trip_id or rows[0].id != version_id:
            raise SupabaseError(404, "itinerary_version_not_found", "Itinerary version not found for this trip.")
        return rows[0]

    async def trip_day(self, trip_id: UUID, day_id: UUID) -> ItineraryDay:
        rows = await _read_rows(self.client, "trip_days", DAY_ROWS, {
            "select": "id,trip_id", "trip_id": f"eq.{trip_id}", "id": f"eq.{day_id}", "limit": 1,
        })
        if not rows or rows[0].trip_id != trip_id or rows[0].id != day_id:
            raise SupabaseError(404, "trip_day_not_found", "Day not found for this trip.")
        return rows[0]

    async def itinerary_items(
        self, trip_id: UUID, version_id: UUID | None, limit: int, offset: int
    ) -> list[ItineraryItem]:
        params: dict[str, str | int] = {
            "select": ITEM_FIELDS,
            "trip_id": f"eq.{trip_id}", "order": "version_id,day_id,position,id", "limit": limit, "offset": offset,
        }
        if version_id is not None:
            params["version_id"] = f"eq.{version_id}"
        rows = await _read_rows(self.client, "itinerary_items", ITEM_ROWS, params)
        if any(item.trip_id != trip_id or (version_id is not None and item.version_id != version_id) for item in rows):
            raise _database_error()
        return rows

    async def itinerary_display(self, trip_id: UUID, limit: int, offset: int) -> list[ItineraryDisplayItem]:
        rows = await _read_rows(self.client, "itinerary_items", DISPLAY_ROWS, {
            "select": (
                f"{ITEM_FIELDS},day:trip_days!fk_item_day_trip(trip_date),"
                "poi:poi_catalog!itinerary_items_poi_id_fkey(name),"
                "version:itinerary_versions!fk_item_version_trip(version_number)"
            ),
            "trip_id": f"eq.{trip_id}", "order": "day(trip_date).asc,version(version_number).asc,position,id",
            "limit": limit, "offset": offset,
        })
        if any(item.trip_id != trip_id for item in rows):
            raise _database_error()
        return rows
