"""Structured itinerary understanding returned by `get_current_itinerary` (Stage 6.22, B1).

Value provenance is explicit in `ItineraryBasis`: schedule times and durations are what the approved planner schedule contains
(algorithmically calculated), travel times are straight-line ESTIMATES (never live routing or traffic), opening status is only
`verified` / `source_reported` when the planner had such evidence and `unknown` otherwise, and anything the data does not contain is
`None`. Density is a deterministic rule (see `itinerary_overview.py`), not a judgement about a traveller's stamina."""

from datetime import date, time
from typing import Literal

from pydantic import BaseModel, Field

Density = Literal["empty", "light", "balanced", "busy", "overloaded", "unknown"]
OpeningStatus = Literal["verified", "source_reported", "unknown", "stale", "conflicting"]


class VisitOverview(BaseModel):
    name: str
    position: int
    planned_start: time | None = None
    planned_end: time | None = None
    duration_minutes: int | None = None
    duration_basis: Literal["user", "verified", "source_reported", "estimated"] | None = None
    # Estimated travel from the previous stop (or the day's start point for the first visit); None when not known.
    travel_from_previous_minutes: int | None = None
    # Minutes between the previous visit's end and this visit's start, and what remains after the estimated travel.
    gap_before_minutes: int | None = None
    slack_after_travel_minutes: int | None = None
    opening_status: OpeningStatus | None = None
    category: str | None = None
    # Inferred indoor/outdoor/mixed/unknown with strength and basis (never a verified fact).
    setting: dict = Field(default_factory=dict)
    # Stage 6.24: True when the approved plan marks this visit mandatory (it cannot be removed or swapped by an assistant
    # proposal); None when the planner snapshot cannot be matched to this saved row, never guessed.
    mandatory: bool | None = None


class DayOverview(BaseModel):
    day_number: int | None = None
    date: date
    weekday: str
    visit_count: int
    complete: bool = True
    window_start: time | None = None
    window_end: time | None = None
    max_visits: int | None = None
    visit_minutes: int | None = None
    travel_minutes: int | None = None
    waiting_minutes: int | None = None
    free_minutes: int | None = None
    load_percent: int | None = None
    density: Density = "unknown"
    density_basis: Literal["time_window", "visit_count", "none"] = "none"
    warnings: list[str] = Field(default_factory=list)
    unverified_hours: int = 0
    setting_counts: dict[str, int] = Field(default_factory=dict)
    visits: list[VisitOverview] = Field(default_factory=list)


class ItinerarySummary(BaseModel):
    day_count: int
    visit_count: int
    total_travel_minutes: int | None = None
    busiest_day: int | None = None
    freest_day: int | None = None
    most_travel_day: int | None = None
    best_day_to_add: int | None = None
    best_day_reason: str | None = None
    planner_checks_violated: int | None = None
    planner_warnings: list[str] = Field(default_factory=list)
    planner_assumptions: list[str] = Field(default_factory=list)


class ItineraryBasis(BaseModel):
    schedule: Literal["approved_planner_schedule", "saved_items_only"]
    travel: str = "estimated_straight_line_minutes_not_live_routing_or_traffic"
    opening_hours: str = "per-visit opening_status; unknown or stale hours are not verified"
    density: str = "deterministic_rule_v1: load=(visit+travel+waiting)/available window"
    setting: str = "inferred from place names and catalog category; never verified"
