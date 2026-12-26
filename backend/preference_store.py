import json
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal, Self, TypeVar
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, model_validator

from .models import TripStatus
from .recommendations.preferences import INTERESTS, PREFERENCES, Interest, Weight
from .supabase import (
    TRIP_DESTINATION_EMBED, TRIP_DESTINATION_FILTER, SupabaseError, SupabaseSession, TripDestinationRows,
    _database_error, _decode_rows, _read_rows, _trip_not_found, invalid_token, supabase_request,
)


class PreferencePatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    interests: dict[Interest, Weight] = Field(default_factory=dict, max_length=len(INTERESTS))
    unset_interests: list[Interest] = Field(default_factory=list, max_length=len(INTERESTS))

    @model_validator(mode="after")
    def validate_operations(self) -> Self:
        if self.interests.keys() & set(self.unset_interests):
            raise ValueError("An interest cannot be set and unset in the same request.")
        return self

    def apply(self, interests: dict[str, Any]) -> dict[str, Any]:
        merged = interests | self.interests
        for interest in self.unset_interests:
            merged.pop(interest, None)
        return merged


class StoredPreferences(BaseModel):
    interests: dict[Interest, Weight]
    updated_at: AwareDatetime

    def entity_tag(self) -> str:
        return '"' + self.model_dump(mode="json")["updated_at"] + '"'


class TripPreferencePatch(PreferencePatch):
    onboarding_complete: Literal[True] | None = None


class StoredTripPreferences(StoredPreferences):
    onboarding_complete: Literal[True] | None = None


class GlobalPreferenceRow(BaseModel):
    user_id: UUID
    interests: dict[str, Any]
    updated_at: AwareDatetime

    def preferences(self) -> StoredPreferences:
        return _public_preferences(self.interests, self.updated_at)


class TripPreferenceRow(TripDestinationRows):
    id: UUID
    user_id: UUID
    status: TripStatus
    trip_preferences: dict[str, Any]
    updated_at: AwareDatetime

    def preferences(self) -> StoredTripPreferences:
        current = _public_preferences(self.trip_preferences.get("interests", {}), self.updated_at)
        return StoredTripPreferences(**current.model_dump(), onboarding_complete=(
            True if self.trip_preferences.get("onboarding_complete") is True else None
        ))


def _public_preferences(data: Any, updated_at: datetime) -> StoredPreferences:
    if not isinstance(data, dict):
        raise _database_error()
    try:
        # Retain unrelated legacy keys in storage while projecting the canonical dimensions.
        interests = PREFERENCES.validate_python({key: data[key] for key in INTERESTS if key in data})
    except ValidationError:
        raise _database_error() from None
    return StoredPreferences(interests=interests, updated_at=updated_at)


GLOBAL_FIELDS = "user_id,interests,updated_at"
TRIP_PREFERENCE_FIELDS = "id,user_id,status,trip_preferences,updated_at"
GLOBAL_ROWS = TypeAdapter(list[GlobalPreferenceRow])
TRIP_PREFERENCE_ROWS = TypeAdapter(list[TripPreferenceRow])
Row = TypeVar("Row", GlobalPreferenceRow, TripPreferenceRow)


def _encode_json(value: Any) -> str:
    # PostgreSQL JSONB supports numbers beyond binary float precision in unrelated members.
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return "{" + ",".join(f"{json.dumps(key)}:{_encode_json(member)}" for key, member in value.items()) + "}"
    if isinstance(value, list):
        return "[" + ",".join(_encode_json(member) for member in value) + "]"
    return json.dumps(value, allow_nan=False)


class PreferenceStore:
    def __init__(self, session: SupabaseSession) -> None:
        self.session = session
        self.owner = f"eq.{session.user.id}"

    async def global_row(self) -> GlobalPreferenceRow:
        rows = await _read_rows(self.session.client, "user_preferences", GLOBAL_ROWS, {
            "select": GLOBAL_FIELDS, "user_id": self.owner, "limit": 1,
        }, exact_numbers=True)
        if not rows:
            raise SupabaseError(409, "preferences_missing", "The account's preference row is missing.")
        if len(rows) != 1 or rows[0].user_id != self.session.user.id:
            raise _database_error()
        return rows[0]

    async def trip_row(self, trip_id: UUID, *, include_destination: bool = False) -> TripPreferenceRow:
        fields = TRIP_PREFERENCE_FIELDS
        params = {"user_id": self.owner, "id": f"eq.{trip_id}", "limit": 1}
        if include_destination:
            fields += f",{TRIP_DESTINATION_EMBED}"
            params.update(TRIP_DESTINATION_FILTER)
        rows = await _read_rows(self.session.client, "trips", TRIP_PREFERENCE_ROWS, {
            "select": fields, **params,
        }, exact_numbers=True)
        if len(rows) != 1 or rows[0].id != trip_id or rows[0].user_id != self.session.user.id:
            raise _trip_not_found()
        return rows[0]

    async def patch_global(self, patch: PreferencePatch, if_match: str | None = None) -> StoredPreferences:
        row = await self.global_row()
        current = row.preferences()
        self._check_revision(current, if_match)
        merged = patch.apply(row.interests)
        if merged == row.interests:
            return current
        saved = await self._update("user_preferences", GLOBAL_ROWS, row.updated_at, {
            "select": GLOBAL_FIELDS,
        }, {"interests": merged})
        return saved.preferences()

    async def patch_trip(
        self, trip_id: UUID, patch: TripPreferencePatch, if_match: str | None = None,
    ) -> StoredTripPreferences:
        row = await self.trip_row(trip_id)
        if row.status != "draft":
            raise SupabaseError(409, "trip_not_draft", "Preferences can only be changed for a draft trip.")
        current = row.preferences()
        self._check_revision(current, if_match)
        interests = row.trip_preferences.get("interests", {})
        merged = patch.apply(interests)
        if patch.onboarding_complete and (not if_match or if_match.strip() == "*"):
            raise SupabaseError(412, "preference_conflict", "Read the current trip preference revision before continuing.")
        updated = row.trip_preferences.copy()
        if merged != interests:
            updated["interests"] = merged
        if patch.onboarding_complete:
            updated["onboarding_complete"] = True
        if updated == row.trip_preferences:
            return current
        saved = await self._update("trips", TRIP_PREFERENCE_ROWS, row.updated_at, {
            "select": TRIP_PREFERENCE_FIELDS, "id": f"eq.{trip_id}", "status": "eq.draft",
        }, {"trip_preferences": updated})
        if saved.id != trip_id or saved.status != "draft":
            raise _database_error()
        return saved.preferences()

    @staticmethod
    def _check_revision(current: StoredPreferences, if_match: str | None) -> None:
        if if_match is not None and if_match.strip() != "*":
            tags = {tag.strip() for tag in if_match.split(",")}
            if current.entity_tag() not in tags:
                raise SupabaseError(412, "preference_conflict", "Saved preferences changed. Refresh them and retry.")

    async def _update(
        self, resource: str, adapter: TypeAdapter[list[Row]], updated_at: datetime,
        filters: dict[str, str], payload: dict[str, Any],
    ) -> Row:
        try:
            content = _encode_json(payload)
        except (ValueError, RecursionError):
            raise _database_error() from None
        response = await supabase_request(
            self.session.client, "PATCH", f"/rest/v1/{resource}",
            params=filters | {"user_id": self.owner, "updated_at": f"eq.{updated_at.isoformat()}"},
            headers={"Prefer": "return=representation", "Content-Type": "application/json"}, content=content,
        )
        if response.status_code == 401:
            raise invalid_token()
        if response.status_code != 200:
            raise _database_error()
        rows = _decode_rows(response, adapter, exact_numbers=True)
        if not rows:
            raise SupabaseError(409, "preference_conflict", "Preferences changed concurrently. Read them and retry.")
        if len(rows) != 1 or rows[0].user_id != self.session.user.id:
            raise _database_error()
        return rows[0]
