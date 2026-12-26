"""Deterministic daily workload, travel, free-time and conflict summary of the approved itinerary (Stage 6.22, B1).

Reuses what the planner already stored with the approved version (`plan_snapshot`: schedules, travel legs, waiting windows,
opening status, constraint checks) together with the saved itinerary rows. It never re-plans and never calls a provider.

Density rule `deterministic_rule_v1` (a heuristic about the SCHEDULE, not about a person's stamina):
* load = (visit + estimated travel + waiting minutes) / available window of that day (the planner request's day window).
* empty: no visits; light: load <= 45%; balanced: <= 70%; busy: <= 85%; overloaded: > 85%, overlapping visits, or more
  visits than the day's maximum.
* Without a time window (older versions) only the visit count is used (<=2 light, 3-4 balanced, 5 busy, >=6 overloaded) and the
  basis says `visit_count`. Without any usable times the density is `unknown`.
Travel minutes are straight-line estimates; they are never presented as routed or live values."""

from datetime import date, time, timedelta

from ..attraction_setting import classify_setting
from ..planning.persistence import PlanSnapshot, VersionItem
from .itinerary_contracts import DayOverview, ItinerarySummary, VisitOverview

LIGHT, BALANCED, BUSY = 45, 70, 85
TIGHT_SLACK_MINUTES = 10
MAX_OVERVIEW_DAYS = 21


def _minutes(value: time | None) -> int | None:
    return value.hour * 60 + value.minute if value is not None else None


def _density(visits: int, load: int | None, max_visits: int | None, overlap: bool) -> tuple[str, str]:
    if visits == 0:
        return "empty", "none"
    over_limit = max_visits is not None and visits > max_visits
    if load is not None:
        if overlap or over_limit or load > BUSY:
            return "overloaded", "time_window"
        return ("light" if load <= LIGHT else "balanced" if load <= BALANCED else "busy"), "time_window"
    if overlap or over_limit or visits >= 6:
        return "overloaded", "visit_count"
    return ("light" if visits <= 2 else "balanced" if visits <= 4 else "busy"), "visit_count"


def _pair(rows: list[VersionItem], schedule) -> dict[int, object] | None:
    """Pair saved rows with the planner's scheduled visits of the same day (same count and order), else None."""
    if schedule is None or len(schedule.visits) != len(rows):
        return None
    return dict(zip(range(len(rows)), sorted(schedule.visits, key=lambda visit: visit.order), strict=True))


def build_overview(
    rows: list[VersionItem], snapshot: PlanSnapshot | None, trip_start: date | None, trip_end: date | None,
    *, complete: bool = True,
) -> tuple[list[DayOverview], ItinerarySummary]:
    by_day: dict[date, list[VersionItem]] = {}
    for row in sorted(rows, key=lambda item: (item.day.trip_date, item.position)):
        by_day.setdefault(row.day.trip_date, []).append(row)
    request_days = {day.date: day for day in snapshot.request.days} if snapshot else {}
    schedules = {schedule.date: schedule for schedule in snapshot.proposal.schedules} if snapshot else {}
    categories = {item.poi_id: item.category for item in snapshot.proposal.selected} if snapshot else {}
    known = snapshot is not None and hasattr(snapshot.request, "mandatory_poi_ids")
    required = (set(snapshot.request.mandatory_poi_ids) | set(getattr(snapshot.proposal, "mandatory_aliases", {}).values())) if known else set()
    dates = set(by_day) | set(request_days)
    if trip_start and trip_end and trip_start <= trip_end and (trip_end - trip_start).days < MAX_OVERVIEW_DAYS:
        dates |= {trip_start + timedelta(days=offset) for offset in range((trip_end - trip_start).days + 1)}
    first = trip_start or (min(dates) if dates else None)
    days: list[DayOverview] = []
    for day in sorted(dates)[:MAX_OVERVIEW_DAYS]:
        items = by_day.get(day, [])
        window = request_days.get(day)
        schedule = schedules.get(day)
        paired = _pair(items, schedule)
        legs = list(schedule.legs) if schedule is not None and paired is not None else []
        warnings: list[str] = []
        visits: list[VisitOverview] = []
        previous_end: int | None = None
        visit_total = 0
        known_durations = True
        overlap = False
        tight = False
        unverified = 0
        for index, item in enumerate(items):
            start, end = _minutes(item.planned_start), _minutes(item.planned_end)
            scheduled = paired[index] if paired else None
            duration = end - start if start is not None and end is not None and end > start else item.estimated_duration_minutes
            if duration is None:
                known_durations = False
            else:
                visit_total += duration
            travel = None
            if legs and index < len(legs):
                travel = legs[index].arrive - legs[index].depart
            elif item.estimated_travel_minutes is not None:
                travel = item.estimated_travel_minutes
            gap = start - previous_end if start is not None and previous_end is not None else None
            slack = gap - travel if gap is not None and travel is not None and index > 0 else None
            if gap is not None and gap < 0:
                overlap = True
            elif slack is not None and slack < TIGHT_SLACK_MINUTES:
                tight = True
            status = scheduled.opening_status if scheduled is not None else None
            if status in (None, "unknown", "stale", "conflicting"):
                unverified += 1
            category = categories.get(scheduled.poi_id) if scheduled is not None else None
            visits.append(VisitOverview(
                name=" ".join(item.poi.name.split())[:160], position=item.position, planned_start=item.planned_start,
                planned_end=item.planned_end, duration_minutes=duration,
                duration_basis=scheduled.duration_basis if scheduled is not None else None,
                travel_from_previous_minutes=travel, gap_before_minutes=gap, slack_after_travel_minutes=slack,
                opening_status=status, category=category, setting=classify_setting(item.poi.name, category).as_dict(),
                mandatory=(scheduled.poi_id in required) if scheduled is not None and known else None))
            previous_end = end if end is not None else previous_end
        travel_total = None
        if legs:
            travel_total = sum(leg.arrive - leg.depart for leg in legs)
        elif items and all(item.estimated_travel_minutes is not None for item in items):
            travel_total = sum(item.estimated_travel_minutes for item in items)
        waiting = sum(span.end - span.start for span in schedule.waiting) if schedule is not None and paired else None
        breaks = sum(span.end - span.start for span in schedule.breaks) if schedule is not None and paired else 0
        window_minutes = (_minutes(window.end) - _minutes(window.start)) if window is not None else None
        busy_known = known_durations and (travel_total is not None or not items)
        load = None
        free = None
        if window_minutes and window_minutes > 0 and busy_known:
            used = visit_total + (travel_total or 0) + (waiting or 0)
            load = round(100 * used / window_minutes)
            free = max(0, window_minutes - used - breaks)
        max_visits = window.max_visits if window is not None else None
        density, basis = _density(len(items), load, max_visits, overlap)
        if overlap:
            warnings.append("overlapping_visits")
        if tight:
            warnings.append("tight_connection")
        if max_visits is not None and len(items) > max_visits:
            warnings.append("more_visits_than_day_maximum")
        if items and not known_durations:
            warnings.append("missing_visit_duration")
        if items and travel_total is None:
            warnings.append("travel_time_unknown")
        if items and paired is None and schedule is not None:
            warnings.append("planner_schedule_not_matched")
        if unverified:
            warnings.append("opening_hours_not_verified")
        counts: dict[str, int] = {}
        for visit in visits:
            counts[visit.setting["setting"]] = counts.get(visit.setting["setting"], 0) + 1
        days.append(DayOverview(
            day_number=(day - first).days + 1 if first else None, date=day, weekday=day.strftime("%A"),
            visit_count=len(items), complete=complete, window_start=window.start if window else None,
            window_end=window.end if window else None, max_visits=max_visits,
            visit_minutes=visit_total if known_durations and items else (0 if not items else None),
            travel_minutes=travel_total if items else 0, waiting_minutes=waiting, free_minutes=free,
            load_percent=load, density=density, density_basis=basis, warnings=warnings, unverified_hours=unverified,
            setting_counts=counts, visits=visits))
    return days, _summary(days, snapshot)


def _summary(days: list[DayOverview], snapshot: PlanSnapshot | None) -> ItinerarySummary:
    def best(key, *, reverse: bool = True) -> int | None:
        candidates = [day for day in days if key(day) is not None]
        if not candidates:
            return None
        chosen = (max if reverse else min)(candidates, key=lambda day: (key(day), -day.date.toordinal()))
        return chosen.day_number

    with_visits = [day for day in days if day.visit_count]
    travels = [day.travel_minutes for day in days if day.travel_minutes is not None]
    open_days = [day for day in days if day.density in ("empty", "light", "balanced")
                 and (day.max_visits is None or day.visit_count < day.max_visits)]
    timed = [day for day in open_days if day.free_minutes is not None]
    best_add = max(timed, key=lambda day: (day.free_minutes, -day.date.toordinal())) if timed else (
        min(open_days, key=lambda day: (day.visit_count, day.date.toordinal())) if open_days else None)
    return ItinerarySummary(
        day_count=len(days), visit_count=sum(day.visit_count for day in days),
        total_travel_minutes=sum(travels) if travels and len(travels) == len(days) else None,
        busiest_day=best(lambda day: day.load_percent if day.load_percent is not None else (
            day.visit_count if day.density_basis == "visit_count" else None)),
        freest_day=best(lambda day: day.free_minutes if day.free_minutes is not None else None),
        most_travel_day=best(lambda day: day.travel_minutes if with_visits and day.visit_count else None),
        best_day_to_add=best_add.day_number if best_add else None,
        best_day_reason=(None if best_add is None else "most_free_time_among_days_below_limit" if timed
                         else "fewest_visits_no_time_window_available"),
        planner_checks_violated=(sum(check.status == "violated" for check in snapshot.proposal.checks) if snapshot else None),
        planner_warnings=[str(item)[:120] for item in (snapshot.proposal.warnings if snapshot else ())][:5],
        planner_assumptions=[str(item)[:120] for item in (snapshot.proposal.assumptions if snapshot else ())][:5])


def overview_view(days: list[DayOverview], summary: ItinerarySummary, complete: bool) -> dict:
    """Compact model-facing projection: provenance, per-day metrics and visits (no identifiers)."""
    def visit(item: VisitOverview) -> dict:
        data = {"name": item.name, "start": item.planned_start.strftime("%H:%M") if item.planned_start else None,
                "end": item.planned_end.strftime("%H:%M") if item.planned_end else None,
                "minutes": item.duration_minutes, "travel_before_min_estimated": item.travel_from_previous_minutes,
                "gap_before_min": item.gap_before_minutes, "slack_after_travel_min": item.slack_after_travel_minutes,
                "opening_status": item.opening_status or "unknown", "category": item.category,
                "setting": item.setting["setting"], "setting_strength": item.setting["strength"],
                "setting_inferred": item.setting["inferred"]}
        if item.setting.get("conflict"):
            data["setting_conflict"] = True
        if item.mandatory is not None:
            data["mandatory"] = item.mandatory
        return data
    return {"complete": complete, "summary": summary.model_dump(mode="json"), "days": [
        {**day.model_dump(mode="json", exclude={"visits", "complete", "window_start", "window_end"}),
         "window": [day.window_start.strftime("%H:%M"), day.window_end.strftime("%H:%M")] if day.window_start else None,
         "visits": [visit(item) for item in day.visits]} for day in days]}
