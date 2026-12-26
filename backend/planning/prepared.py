from dataclasses import dataclass, fields, is_dataclass
from datetime import date, datetime, time, timedelta
from hashlib import sha256
import json
from math import floor
from typing import Literal

from pydantic import BaseModel

from ..models import Trip
from .candidates import PlanningCandidate
from .models import Coordinates, MinuteWindow, PlanningIssue, PlanningRequest, VerifiedDestination
from .operational_data import EvidenceDecision, Fact, OpeningDecision, assess_opening, local_day_bounds, reconcile
from .travel_time import TravelMatrix, TravelPoint, TravelTimeProvider
from .visit_duration import VisitDuration, resolve_duration

BASE_REWARD = 600
TRAVEL_COST = 10
OPERATIONAL_SCOPE = "default"


@dataclass(frozen=True)
class Assignment:
    duration: VisitDuration
    windows: tuple[MinuteWindow, ...]
    opening_status: Literal["verified", "source_reported", "unknown", "stale", "conflicting"]
    opening_evidence: str | None


@dataclass(frozen=True)
class PreparedDay:
    date: date
    window: MinuteWindow
    start_ref: str
    end_ref: str
    start_location: Coordinates
    end_location: Coordinates
    max_visits: int
    breaks: tuple[MinuteWindow, ...]
    assignments: dict[str, Assignment]


@dataclass(frozen=True)
class PreparedPlan:
    trip: Trip
    request: PlanningRequest
    destination: VerifiedDestination
    candidates: tuple[PlanningCandidate, ...]
    days: tuple[PreparedDay, ...]
    matrix: TravelMatrix | None
    mandatory_aliases: dict[str, str]
    issues: tuple[PlanningIssue, ...] = ()
    blockers: tuple[PlanningIssue, ...] = ()
    preferences: tuple[int, ...] = ()
    snapshot: tuple[str, ...] = ()

    @property
    def required(self) -> frozenset[str]:
        return frozenset(self.mandatory_aliases.values())

    def interest_bonus(self, candidate: PlanningCandidate) -> int:
        if not any(self.preferences) or not candidate.matched_interests or candidate.interest_similarity is None:
            return 0
        return floor(600 * candidate.interest_similarity + 0.5)

    def digest(self) -> str:
        frozen = json.dumps(_json_value(self), sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        return sha256(frozen.encode()).hexdigest()

    def cells(self):
        if self.matrix is None:
            return {}
        return {origin: dict(zip(self.matrix.point_refs, row, strict=True))
                for origin, row in zip(self.matrix.point_refs, self.matrix.cells, strict=True)}


def _json_value(value):
    if isinstance(value, BaseModel):
        value = {key: getattr(value, key) for key in type(value).model_fields}
    if is_dataclass(value):
        value = {field.name: getattr(value, field.name) for field in fields(value)}
    if isinstance(value, dict):
        return {str(_json_value(key)): _json_value(item) for key, item in value.items()}
    if isinstance(value, (set, frozenset)):
        return sorted(_json_value(item) for item in value)
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    if isinstance(value, (date, datetime, time)):
        return value.isoformat()
    if isinstance(value, (str, float, int, bool)) or value is None:
        return value
    return str(value)


def _reference(observation) -> str | None:
    if observation is None:
        return None
    # Stable opaque token, without publishing source keys, URLs or registry identifiers.
    identity = json.dumps([observation.source_ref, observation.observation_ref], separators=(",", ":"))
    return "observation:" + sha256(identity.encode()).hexdigest()


def _assignment(candidate, request, day, destination, as_of, user_duration):
    utc_start, _ = local_day_bounds(day.date, destination.timezone)
    context = {
        "scope_key": OPERATIONAL_SCOPE, "as_of": as_of,
        "start": utc_start + timedelta(minutes=day.window.start), "end": utc_start + timedelta(minutes=day.window.end),
    }
    duration = resolve_duration(
        pace=request.pace, category=candidate.category, user_minutes=user_duration,
        evidence=reconcile(candidate.observations, Fact.DURATION, **context),
    )
    if duration.minutes is None:
        return None, "duration_unknown"
    evidence = reconcile(candidate.observations, Fact.HOURS, **context)
    observation = evidence.observation
    if observation and observation.value.timezone != destination.timezone:
        evidence = EvidenceDecision(state="unknown")
        observation = None
    opening: OpeningDecision = assess_opening(
        evidence, day.date, day.window, destination_timezone=destination.timezone,
        require_verified=request.opening_policy == "require_verified",
    )
    if not opening.eligible:
        reason = {"stale": "hours_stale", "conflicting": "hours_conflicting"}.get(opening.status, opening.reason)
        return None, reason
    windows = tuple(slot for slot in (opening.windows or (day.window,)) if slot.end - slot.start >= duration.minutes)
    if not windows:
        return None, "insufficient_time"
    return Assignment(duration, windows, opening.status, _reference(observation) if opening.windows is not None else None), None


MISSING_CODES = {"duration_unknown", "hours_unknown", "hours_unverified", "hours_stale", "hours_conflicting", "travel_unknown"}


def prepare_assignments(
    trip: Trip, request: PlanningRequest, destination: VerifiedDestination, candidates: tuple[PlanningCandidate, ...],
    mandatory_aliases: dict[str, str], provider: TravelTimeProvider, *, as_of: datetime,
    issues: tuple[PlanningIssue, ...] = (), blockers: tuple[PlanningIssue, ...] = (),
    preferences: tuple[int, ...] = (), snapshot: tuple[str, ...] = (),
) -> PreparedPlan:
    trip_request = (trip, request, destination, candidates)
    request.validate_trip_dates(trip)
    if destination.geonameid != request.geonameid:
        raise ValueError("The prepared destination must match the requested GeoNames ID.")
    if mandatory_aliases.keys() - set(request.mandatory_poi_ids):
        raise ValueError("Mandatory aliases must originate from requested IDs.")
    if len(candidates) > request.candidate_limit:
        raise ValueError("The prepared pool exceeds the requested candidate budget.")
    if len({item.poi_id for item in candidates}) != len(candidates):
        raise ValueError("Each prepared candidate requires a unique catalog ID.")
    if set(mandatory_aliases.values()) - {item.poi_id for item in candidates}:
        raise ValueError("Mandatory representatives must exist in the trusted pool.")
    for day in request.days:
        try:
            local_day_bounds(day.date, destination.timezone)
        except ValueError:
            blockers += (PlanningIssue(code="timezone_unavailable", date=day.date),)
    if blockers:
        return PreparedPlan(*trip_request, (), None, mandatory_aliases, issues, blockers, preferences, snapshot)

    durations = dict(request.visit_durations)
    for alias, representative in mandatory_aliases.items():
        if alias in durations:
            if representative in durations and durations[representative] != durations[alias]:
                blockers += (PlanningIssue(code="identity_conflict", poi_id=alias),)
            else:
                durations[representative] = durations[alias]
    points = [TravelPoint(reference=item.poi_id, coordinates=item.coordinates) for item in candidates]
    days, omitted = [], {}
    availability = set()
    for day in request.days:
        start = day.start_location or destination.coordinates
        end = day.end_location or destination.coordinates
        start_ref = f"start:{day.date}"
        end_ref = start_ref if end == start else f"end:{day.date}"
        points.append(TravelPoint(reference=start_ref, coordinates=start))
        if end_ref != start_ref:
            points.append(TravelPoint(reference=end_ref, coordinates=end))
        assignments = {}
        for item in candidates:
            assignment, reason = _assignment(item, request, day, destination, as_of, durations.get(item.poi_id))
            if assignment is None:
                issue = PlanningIssue(code=reason, poi_id=item.poi_id, date=day.date)
                omitted.setdefault(item.poi_id, []).append(issue)
            else:
                assignments[item.poi_id] = assignment
                availability.add(item.poi_id)
        days.append(PreparedDay(day.date, day.window, start_ref, end_ref, start, end, day.max_visits, day.breaks, assignments))
    required = set(mandatory_aliases.values())
    for poi_id in sorted(omitted.keys() - availability):
        issue = next((entry for entry in omitted[poi_id] if entry.code in MISSING_CODES), omitted[poi_id][0])
        issues += (issue,)
        if poi_id in required:
            blockers += (issue,)
    matrix = provider.build(tuple(points), request.transport) if not blockers else None
    if matrix is not None and (matrix.point_refs != tuple(point.reference for point in points) or matrix.mode != request.transport):
        raise ValueError("Travel provider changed point indexing or transportation mode.")
    return PreparedPlan(*trip_request, tuple(days), matrix, mandatory_aliases, issues, blockers, preferences, snapshot)
