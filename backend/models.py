from datetime import date, datetime
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import AliasPath, BaseModel, ConfigDict, Field, StringConstraints, model_validator


class HealthResponse(BaseModel):
    status: Literal["ok"] = "ok"


class Destination(BaseModel):
    geonameid: str = Field(description="GeoNames identifier as stored in the dataset.")
    name: str
    country_code: str | None
    admin1_code: str | None
    admin2_code: str | None
    latitude: float | None
    longitude: float | None
    timezone: str | None
    population: int | None
    destination_type: str | None


class DestinationSearchResponse(BaseModel):
    results: list[Destination]


class POI(BaseModel):
    poi_id: str = Field(description="Original integrated catalog identifier.")
    name: str
    latitude: float
    longitude: float
    distance_km: float
    category: str | None = Field(description="The catalog's travel_category label.")
    country_code: str | None
    source_type: str | None
    osm_source_id: str | None
    wv_source_id: str | None = Field(description="Wikivoyage source identifier, when present.")
    local_name: str | None = Field(default=None, description="Original local-script name when the display name differs.")


class POISearchResponse(BaseModel):
    results: list[POI]


class CurrentUserResponse(BaseModel):
    id: UUID
    email: str | None
    first_name: str | None = None
    last_name: str | None = None
    display_name: str | None
    preferred_language: str | None


GeoNamesTripID = Annotated[str, StringConstraints(strict=True, pattern=r"^[0-9]{1,12}$")]


class TripDestination(BaseModel):
    geonameid: GeoNamesTripID
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    country_code: Annotated[str, StringConstraints(pattern=r"^[A-Z]{2}$")]
    admin1_code: str | None
    admin2_code: str | None
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    timezone: str | None


class TripCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    start_date: date | None = None
    end_date: date | None = None
    travelers_count: int = Field(default=1, ge=1, le=2_147_483_647, strict=True)
    destination_geonameid: GeoNamesTripID | None = Field(
        default=None, description="GeoNames ID from destination search. Omission supports legacy clients.",
    )

    @model_validator(mode="after")
    def validate_dates(self) -> Self:
        if self.start_date is not None and self.end_date is not None and self.end_date < self.start_date:
            raise ValueError("End date must be on or after start date.")
        return self


TripStatus = Literal["draft", "planning", "active", "completed", "archived"]


class Trip(BaseModel):
    id: UUID
    user_id: UUID
    title: str
    status: TripStatus
    start_date: date | None
    end_date: date | None
    travelers_count: int
    created_at: datetime
    updated_at: datetime
    destination: TripDestination | None = None


class TripListResponse(BaseModel):
    results: list[Trip]


class TripDates(BaseModel):
    model_config = ConfigDict(extra="forbid")
    start_date: date
    end_date: date

    @model_validator(mode="after")
    def validate_dates(self) -> Self:
        if self.end_date < self.start_date:
            raise ValueError("End date must be on or after start date.")
        return self


class POISelectionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    poi_id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)]
    version_id: UUID
    day_id: UUID


class DraftInitializationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    trip_date: date


class DraftItinerary(BaseModel):
    trip_id: UUID
    version_id: UUID
    version_number: int
    day_id: UUID
    day_number: int
    trip_date: date


class ItineraryVersion(BaseModel):
    id: UUID
    trip_id: UUID
    status: Literal["draft", "active", "superseded"]


class ItineraryDay(BaseModel):
    id: UUID
    trip_id: UUID


class ItineraryItem(BaseModel):
    id: UUID
    trip_id: UUID
    version_id: UUID
    day_id: UUID
    poi_id: UUID
    position: int
    is_locked: bool
    created_at: datetime


class ItineraryItemListResponse(BaseModel):
    results: list[ItineraryItem]


class ItineraryDisplayItem(ItineraryItem):
    trip_date: date | None = Field(None, validation_alias=AliasPath("day", "trip_date"))
    poi_name: str | None = Field(None, validation_alias=AliasPath("poi", "name"))
    version_number: int | None = Field(None, validation_alias=AliasPath("version", "version_number"))


class ItineraryDisplayResponse(BaseModel):
    results: list[ItineraryDisplayItem]


class DraftLayoutItem(ItineraryDisplayItem):
    catalog_id: str | None = None


class DraftLayout(BaseModel):
    version_id: UUID | None
    items: list[DraftLayoutItem]


class DraftEdit(BaseModel):
    model_config = ConfigDict(extra="forbid")
    item_id: UUID
    version_id: UUID
    day_id: UUID
    position: int = Field(ge=1, le=2_147_483_647, strict=True)
    action: Literal["remove", "up", "down", "move"]
    to_date: date | None = None

    @model_validator(mode="after")
    def validate_move(self) -> Self:
        if (self.action == "move") != (self.to_date is not None):
            raise ValueError("Only a move requires a destination date.")
        return self


class ValidationIssue(BaseModel):
    location: list[str | int]
    message: str


class ErrorDetail(BaseModel):
    code: str
    message: str
    details: list[ValidationIssue] = Field(default_factory=list)


class ErrorResponse(BaseModel):
    error: ErrorDetail
