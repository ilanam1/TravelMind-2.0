from datetime import date as CalendarDate, time
from enum import StrEnum
from typing import Annotated, Literal, Self
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator

from ..catalog_identity import OSM_PATTERN
from ..models import Trip
from ..recommendation_api import CatalogCategory

MAX_PLAN_DAYS = 14
DEFAULT_PLAN_CANDIDATES = 36
MAX_PLAN_CANDIDATES = 60
MAX_VISIT_MINUTES = 720
CatalogID = Annotated[str, StringConstraints(
    strict=True, max_length=256, pattern=rf"^(?:osm:{OSM_PATTERN}|wv:wv_[0-9]{{1,32}}|ext:wd:Q[1-9][0-9]{{0,11}})$",
)]
GeoNamesID = Annotated[str, StringConstraints(strict=True, pattern=r"^[0-9]{1,12}$")]
VisitMinutes = Annotated[int, Field(strict=True, ge=1, le=MAX_VISIT_MINUTES)]
Minute = Annotated[int, Field(strict=True, ge=0, le=1440)]
Reference = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)]
SnapshotHash = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Pace(StrEnum):
    RELAXED = "relaxed"
    MODERATE = "moderate"
    INTENSIVE = "intensive"


class TransportMode(StrEnum):
    WALKING = "walking"
    CAR = "car"


class Coordinates(Contract):
    latitude: float = Field(strict=True, ge=-90, le=90, allow_inf_nan=False)
    longitude: float = Field(strict=True, ge=-180, le=180, allow_inf_nan=False)


class MinuteWindow(Contract):
    start: Minute
    end: Minute

    @model_validator(mode="after")
    def check_order(self) -> Self:
        if self.start >= self.end:
            raise ValueError("A window must start before it ends.")
        return self


class LocalDay(Contract):
    date: CalendarDate
    start: time
    end: time
    start_location: Coordinates | None = None
    end_location: Coordinates | None = None
    max_visits: int = Field(default=6, strict=True, ge=1, le=12)
    breaks: tuple[MinuteWindow, ...] = Field(default=(), max_length=2)

    @field_validator("date", mode="before")
    @classmethod
    def date_value(cls, value: object) -> object:
        if not isinstance(value, str) and type(value) is not CalendarDate:
            raise ValueError("Use a calendar date.")
        return value

    @field_validator("start", "end", mode="before")
    @classmethod
    def time_value(cls, value: object) -> object:
        if not isinstance(value, (str, time)):
            raise ValueError("Use a destination-local clock time.")
        return value

    @field_validator("start", "end")
    @classmethod
    def clock_time(cls, clock: time) -> time:
        if clock.tzinfo is not None or clock.second or clock.microsecond or clock.fold:
            raise ValueError("Use a destination-local clock time at minute precision.")
        return clock

    @property
    def window(self) -> MinuteWindow:
        return MinuteWindow(start=self.start.hour * 60 + self.start.minute, end=self.end.hour * 60 + self.end.minute)

    @model_validator(mode="after")
    def validate_breaks(self) -> Self:
        end = self.window.start
        for interval in self.breaks:
            if interval.start < end or interval.end > self.window.end:
                raise ValueError("List fixed breaks in order, without overlap and within the day window.")
            end = interval.end
        if sum(interval.end - interval.start for interval in self.breaks) == self.window.end - self.window.start:
            raise ValueError("The day must leave time outside fixed breaks.")
        return self


class PlanningRequest(Contract):
    """Public-shape input. The owned trip is supplied separately by the service."""

    geonameid: GeoNamesID
    days: tuple[LocalDay, ...] = Field(min_length=1, max_length=MAX_PLAN_DAYS)
    mode: Literal["new_proposal", "selected_visits"] = "new_proposal"
    pace: Pace = Pace.MODERATE
    transport: TransportMode = TransportMode.WALKING
    radius_km: float = Field(default=10.0, strict=True, gt=0, le=200, allow_inf_nan=False)
    candidate_limit: int = Field(default=DEFAULT_PLAN_CANDIDATES, strict=True, ge=1, le=MAX_PLAN_CANDIDATES)
    mandatory_poi_ids: tuple[CatalogID, ...] = Field(default=(), max_length=MAX_PLAN_CANDIDATES)
    excluded_poi_ids: tuple[CatalogID, ...] = Field(default=(), max_length=100)
    excluded_categories: frozenset[CatalogCategory] = frozenset()
    visit_durations: dict[CatalogID, VisitMinutes] = Field(default_factory=dict, max_length=MAX_PLAN_CANDIDATES)
    opening_policy: Literal["allow_unknown", "require_verified"] = "allow_unknown"

    @model_validator(mode="after")
    def validate_scope(self) -> Self:
        first = self.days[0].date
        if any((day.date - first).days != index for index, day in enumerate(self.days)):
            raise ValueError("Dates must be consecutive and in ascending order.")
        mandatory, excluded = set(self.mandatory_poi_ids), set(self.excluded_poi_ids)
        if len(mandatory) != len(self.mandatory_poi_ids) or len(excluded) != len(self.excluded_poi_ids):
            raise ValueError("Catalog ID lists must be unique.")
        if mandatory & excluded or self.visit_durations.keys() & excluded:
            raise ValueError("An excluded POI cannot be mandatory or receive a duration override.")
        if len(mandatory) > self.candidate_limit:
            raise ValueError("The candidate limit must include every mandatory visit.")
        if self.mode == "selected_visits" and (not mandatory or self.visit_durations.keys() - mandatory):
            raise ValueError("Selected-visits mode requires explicit IDs and overrides for those IDs only.")
        return self

    def validate_trip_dates(self, trip: Trip) -> None:
        """Call only after the existing user-scoped ownership check."""
        if trip.start_date is None or trip.end_date is None:
            raise ValueError("The owned trip requires start and end dates.")
        if self.days[0].date < trip.start_date or self.days[-1].date > trip.end_date:
            raise ValueError("Planning dates must be within the owned trip.")


def destination_zone(value: str) -> ZoneInfo:
    try:
        return ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError("An available IANA destination timezone is required.") from None


class VerifiedDestination(Contract):
    geonameid: GeoNamesID
    name: Reference
    coordinates: Coordinates
    timezone: str

    @field_validator("timezone")
    @classmethod
    def valid_zone(cls, value: str) -> str:
        destination_zone(value)
        return value


class PlanningIssue(Contract):
    code: Literal[
        "identity_unresolved", "identity_conflict", "duplicate_identity", "mandatory_excluded", "outside_scope",
        "hours_unknown", "hours_closed", "hours_unverified", "hours_outside_day", "duration_unknown", "unreachable",
        "travel_unknown", "unsupported_constraint", "insufficient_time", "not_selected", "timezone_unavailable",
        "hours_stale", "hours_conflicting", "solver_unresolved",
    ]
    poi_id: CatalogID | None = None
    date: CalendarDate | None = None


class ScheduledVisit(Contract):
    poi_id: CatalogID
    order: int = Field(strict=True, ge=1, le=12)
    arrival: Minute
    visit: MinuteWindow
    duration_basis: Literal["user", "verified", "source_reported", "estimated"]
    opening_evidence: Reference | None = None
    opening_status: Literal["verified", "source_reported", "unknown", "stale", "conflicting"] = "unknown"

    @model_validator(mode="after")
    def check_arrival(self) -> Self:
        if self.arrival > self.visit.start:
            raise ValueError("Arrival must be at or before the visit start.")
        return self


class TravelLeg(Contract):
    origin: Reference
    destination: Reference
    depart: Minute
    arrive: Minute
    basis: Literal["estimated", "source_reported"]

    @model_validator(mode="after")
    def check_order(self) -> Self:
        if self.depart > self.arrive:
            raise ValueError("A travel leg cannot arrive before departure.")
        return self


class ScheduleSpan(Contract):
    start: Minute
    end: Minute

    @model_validator(mode="after")
    def check_order(self) -> Self:
        if self.start > self.end:
            raise ValueError("Elapsed time cannot be negative.")
        return self


class DailySchedule(Contract):
    date: CalendarDate
    start_location: Coordinates
    end_location: Coordinates
    elapsed: ScheduleSpan
    start_ref: Reference
    end_ref: Reference
    end_arrival: Minute
    unused_minutes: Minute
    legs: tuple[TravelLeg, ...]
    visits: tuple[ScheduledVisit, ...]
    waiting: tuple[MinuteWindow, ...] = ()
    breaks: tuple[MinuteWindow, ...] = ()


class ConstraintCheck(Contract):
    constraint: Reference
    status: Literal["violated", "satisfied_under_estimates", "verified", "not_evaluable"]


class SelectedPOI(Contract):
    poi_id: CatalogID
    name: str
    category: str | None
    recommendation_score: float | None
    matched_interests: tuple[str, ...] = ()
    coordinates: Coordinates


class SolverDiagnostics(Contract):
    engine_version: str
    status: str
    time_limit_seconds: float
    workers: int
    seed: int
    model_seconds: float
    solve_seconds: float
    variables: int
    constraints: int
    assignments: int
    directed_arcs: int
    solver_objective: float | None = None
    best_bound: float | None = None
    hint_supplied: bool = False


class AlgorithmResult(Contract):
    outcome: str
    objective: int | None
    validation: Literal["passed", "rejected", "no_schedule"]
    visits: int
    travel_minutes: int
    seconds: float


class HybridDiagnostics(Contract):
    strategy: Literal["greedy_then_cp_sat"] = "greedy_then_cp_sat"
    selected_algorithm: Literal["greedy", "cp_sat"] | None = None
    selection_reason: str
    modeled_optimality: bool = False
    greedy: AlgorithmResult
    cp_sat: AlgorithmResult
    preparation_seconds: float | None = None
    computation_seconds: float


class PlanningProposal(Contract):
    proposal_id: UUID
    trip_id: UUID
    trip_revision: AwareDatetime
    input_sha256: SnapshotHash
    destination: VerifiedDestination
    algorithm_version: Reference
    outcome: Literal[
        "feasible", "feasible_under_assumptions", "provisional", "infeasible", "no_eligible_candidates",
        "timeout_without_solution", "unsupported_constraints", "missing_required_information",
        "solver_unresolved", "model_invalid", "validation_failed", "greedy_failed", "model_inconsistent",
    ]
    solver_outcome: Literal["optimal", "feasible", "infeasible", "unknown", "not_run", "model_invalid"]
    utility_points: int = Field(ge=0)
    travel_minutes: int = Field(ge=0)
    visit_minutes: int = Field(ge=0)
    waiting_minutes: int = Field(ge=0)
    break_minutes: int = Field(ge=0)
    schedules: tuple[DailySchedule, ...] = Field(default=(), max_length=MAX_PLAN_DAYS)
    mandatory_poi_ids: tuple[CatalogID, ...] = ()
    omitted: tuple[PlanningIssue, ...] = ()
    checks: tuple[ConstraintCheck, ...] = ()
    assumptions: tuple[Reference, ...] = ()
    warnings: tuple[Reference, ...] = ()
    selected: tuple[SelectedPOI, ...] = ()
    mandatory_aliases: dict[CatalogID, CatalogID] = Field(default_factory=dict)
    mandatory_satisfied: tuple[CatalogID, ...] = ()
    base_reward: int = 0
    interest_bonus: int = 0
    travel_penalty: int = 0
    objective: int = 0
    selected_visit_count: int = 0
    diagnostics: SolverDiagnostics | None = None
    hybrid: HybridDiagnostics | None = None
