from datetime import date as CalendarDate
from typing import Annotated, Literal
from uuid import UUID

from pydantic import ConfigDict, Field, StringConstraints
from pydantic.json_schema import WithJsonSchema

from ..planning.models import CatalogID, ConstraintCheck, Contract, Pace, PlanningIssue, PlanningProposal, PlanningRequest
from ..planning.proposal_store import BaselineReference, ReviewReference

Clock = Annotated[str, StringConstraints(strict=True, pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")]
DayDate = Annotated[str, StringConstraints(strict=True, pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")]
DayNumber = Annotated[int, Field(ge=1, le=2_147_483_647)]
PlaceName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
MAX_REPLAN_CHANGES = 3


class ShortenDay(Contract):
    """Nullable slots let routing report missing or competing references without guessing."""

    model_config = ConfigDict(strict=True)
    operation: Literal["shorten_day"]
    day_number: DayNumber | None
    day_date: DayDate | None
    end_time: Clock | None


class ChangeArguments(Contract):
    model_config = ConfigDict(strict=True)


class ChangeWindow(ChangeArguments):
    operation: Literal["shorten_day", "change_day_start", "extend_day"]
    day_number: DayNumber | None
    day_date: DayDate | None
    relative_day: Literal["today", "tomorrow"] | None
    time: Clock | None


def _all_required(schema: dict) -> None:
    """Strict function schemas list every property as required; optional values are nullable."""
    schema["required"] = list(schema.get("properties", {}))
    for prop in schema.get("properties", {}).values():
        prop.pop("default", None)


class ChangePOI(ChangeArguments):
    model_config = ConfigDict(strict=True, json_schema_extra=_all_required)
    operation: Literal["add_poi", "remove_poi"]
    name: PlaceName
    day_requested: bool
    # Stage 6.26: the saved visit's date (YYYY-MM-DD) when the user used a day or date only to say WHICH visit to remove, for
    # example "one shopping centre on 24.12". It never moves an attraction to a day.
    visit_date: DayDate | None = None


class ReplacePOI(ChangeArguments):
    model_config = ConfigDict(strict=True, json_schema_extra=_all_required)
    operation: Annotated[Literal["replace_poi"], WithJsonSchema({"type": "string", "enum": ["replace_poi"]})]
    name: PlaceName
    replacement: PlaceName
    replacement_kind: Literal["named", "category"]
    day_requested: bool
    visit_date: DayDate | None = None


class ChangePace(ChangeArguments):
    operation: Annotated[Literal["change_pace"], WithJsonSchema({"type": "string", "enum": ["change_pace"]})]
    pace: Literal["relaxed", "moderate", "intensive"]


class ChangeSet(ChangeArguments):
    scope: Literal["full_trip", "localized"]
    changes: list[ChangeWindow | ChangePOI | ReplacePOI | ChangePace] = Field(min_length=1, max_length=MAX_REPLAN_CHANGES)


class ResolvedShortenDay(Contract):
    operation: Literal["shorten_day"] = "shorten_day"
    day_number: int
    date: CalendarDate
    end_time: Clock


class ResolvedWindow(Contract):
    operation: Literal["change_day_start", "extend_day"]
    day_number: int
    date: CalendarDate
    time: Clock


class ResolvedPOI(Contract):
    catalog_id: CatalogID
    canonical_poi_id: UUID
    name: str


class ResolvedPOIChange(Contract):
    operation: Literal["add_poi", "remove_poi"]
    poi: ResolvedPOI


class ResolvedReplacement(Contract):
    operation: Literal["replace_poi"] = "replace_poi"
    removed: ResolvedPOI
    added: ResolvedPOI


class ResolvedPace(Contract):
    operation: Literal["change_pace"] = "change_pace"
    previous: Pace
    pace: Pace


ResolvedOperation = ResolvedShortenDay | ResolvedWindow | ResolvedPOIChange | ResolvedReplacement | ResolvedPace


class ResolvedGroup(Contract):
    operation: Literal["group"] = "group"
    changes: tuple[ResolvedOperation, ...] = Field(min_length=2, max_length=MAX_REPLAN_CHANGES)


ResolvedChange = ResolvedOperation | ResolvedGroup
ReplanTool = Literal["preview_trip_replan", "preview_trip_changes"]
REPLAN_TOOLS = frozenset({"preview_trip_replan", "preview_trip_changes"})


class POIChoice(Contract):
    name: str
    date: CalendarDate | None = None
    distance_km: float | None = None


class VisitTiming(Contract):
    date: CalendarDate
    order: int
    arrival: Clock
    start: Clock
    end: Clock


class VisitChange(Contract):
    canonical_poi_id: UUID
    before: VisitTiming | None
    after: VisitTiming | None


class DayTiming(Contract):
    window_start: Clock
    window_end: Clock
    final_visit_end: Clock | None
    return_arrival: Clock
    timeline_end: Clock
    visit_count: int


class DayChange(Contract):
    date: CalendarDate
    before: DayTiming
    after: DayTiming
    schedule_changed: bool


class ReplanDiff(Contract):
    days: tuple[DayChange, ...]
    other_changed_dates: tuple[CalendarDate, ...]
    retained: tuple[VisitChange, ...]
    removed: tuple[VisitChange, ...]
    added: tuple[VisitChange, ...]
    mandatory_preserved: bool
    mandatory_added: tuple[UUID, ...] = ()


class ReplanPreview(Contract):
    baseline: BaselineReference
    change: ResolvedChange
    original_request: PlanningRequest
    revised_request: PlanningRequest
    candidate: PlanningProposal
    diff: ReplanDiff
    validation: tuple[ConstraintCheck, ...]
    optimization_scope: Literal["full_trip"] = "full_trip"
    approval_required: Literal[True] = True
    approval: ReviewReference | None = None


class ReplanResult(Contract):
    tool: ReplanTool = "preview_trip_replan"
    status: Literal[
        "preview_ready", "no_active_itinerary", "unsupported_snapshot", "clarification_required",
        "invalid_change", "infeasible_constraints", "stale_itinerary", "planning_unavailable", "unsupported_change",
    ]
    reason: Literal["day_or_time_needed", "conflicting_day_selectors", "day_unavailable", "not_shorter", "day_start_conflict", "break_conflict",
                    "identity_unavailable", "destination_changed", "planning_busy", "not_longer", "unchanged",
                    "ambiguous_poi", "poi_not_found", "name_replacement", "mandatory_poi", "conflicting_changes",
                    "candidate_capacity", "day_assignment_unsupported", "localized_unsupported",
                    "operation_not_satisfied", "request_downgraded"] | None = None
    baseline: BaselineReference | None = None
    change: ResolvedChange | None = None
    choices: tuple[POIChoice, ...] = ()
    planning_outcome: str | None = None
    issues: tuple[PlanningIssue, ...] = ()
    validation: tuple[ConstraintCheck, ...] = ()
    preview: ReplanPreview | None = None
