from math import asin, ceil, cos, radians, sin, sqrt
from typing import Literal, Protocol, Self

from pydantic import AwareDatetime, Field, model_validator

from ..pois import EARTH_RADIUS_KM
from .models import MAX_PLAN_CANDIDATES, MAX_PLAN_DAYS, Contract, Coordinates, Reference, TransportMode

MAX_MATRIX_POINTS = MAX_PLAN_CANDIDATES + 2 * MAX_PLAN_DAYS


class TravelPoint(Contract):
    reference: Reference
    coordinates: Coordinates


class TravelCell(Contract):
    status: Literal["available", "unknown", "unreachable"]
    minutes: int | None = Field(default=None, strict=True, ge=0)
    distance_meters: int | None = Field(default=None, strict=True, ge=0)

    @model_validator(mode="after")
    def validate_status(self) -> Self:
        if (self.status == "available") != (self.minutes is not None):
            raise ValueError("Only an available leg has a travel time.")
        if self.status != "available" and self.distance_meters is not None:
            raise ValueError("Distance can only accompany an available leg.")
        return self


class TravelMatrix(Contract):
    point_refs: tuple[Reference, ...] = Field(min_length=1, max_length=MAX_MATRIX_POINTS)
    mode: TransportMode
    provider: Reference
    estimated: bool = Field(strict=True)
    distance_basis: Literal["straight_line", "routed"] | None = None
    retrieved_at: AwareDatetime | None = None
    cells: tuple[tuple[TravelCell, ...], ...]

    @model_validator(mode="after")
    def validate_matrix(self) -> Self:
        count = len(self.point_refs)
        if len(set(self.point_refs)) != count or len(self.cells) != count:
            raise ValueError("A matrix requires one row per unique point.")
        for index, row in enumerate(self.cells):
            if len(row) != count:
                raise ValueError("Travel matrix rows must have one cell per point.")
            diagonal = row[index]
            if diagonal.minutes != 0 or diagonal.distance_meters not in (None, 0):
                raise ValueError("The diagonal must have an available zero leg.")
            if self.distance_basis is None and any(cell.distance_meters is not None for cell in row):
                raise ValueError("Distance values require a distance basis.")
        return self


class TravelTimeProvider(Protocol):
    def build(self, points: tuple[TravelPoint, ...], mode: TransportMode) -> TravelMatrix: ...


class StraightLineTravelTime(Contract):
    walk_kph: float = Field(default=4.0, strict=True, ge=0.5, le=12, allow_inf_nan=False)
    car_kph: float = Field(default=25.0, strict=True, ge=1, le=130, allow_inf_nan=False)
    detour_factor: float = Field(default=1.25, strict=True, ge=1, le=4, allow_inf_nan=False)

    def build(self, points: tuple[TravelPoint, ...], mode: TransportMode) -> TravelMatrix:
        mode = TransportMode(mode)
        if not 1 <= len(points) <= MAX_MATRIX_POINTS or len({p.reference for p in points}) != len(points):
            raise ValueError(f"Supply 1–{MAX_MATRIX_POINTS} uniquely referenced points.")
        speed = self.walk_kph if mode == TransportMode.WALKING else self.car_kph
        rows = []
        for origin in points:
            row = []
            for destination in points:
                distance = _distance_km(origin.coordinates, destination.coordinates)
                row.append(TravelCell(status="available", minutes=ceil(60 * self.detour_factor * distance / speed),
                                      distance_meters=ceil(1000 * distance)))
            rows.append(tuple(row))
        return TravelMatrix(point_refs=tuple(p.reference for p in points), mode=mode, provider="haversine-v1",
                            estimated=True, distance_basis="straight_line", cells=tuple(rows))


def _distance_km(origin: Coordinates, destination: Coordinates) -> float:
    lat1, lat2 = radians(origin.latitude), radians(destination.latitude)
    delta_lon = radians((destination.longitude - origin.longitude + 180) % 360 - 180)
    value = sin((lat2 - lat1) / 2) ** 2 + cos(lat1) * cos(lat2) * sin(delta_lon / 2) ** 2
    return 2 * EARTH_RADIUS_KM * asin(sqrt(min(1.0, max(0.0, value))))
