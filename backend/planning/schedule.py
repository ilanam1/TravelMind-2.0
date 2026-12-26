from uuid import uuid4

from .models import (
    DailySchedule, MinuteWindow, PlanningIssue, PlanningProposal, ScheduleSpan, ScheduledVisit, SelectedPOI, TravelLeg,
)
from .prepared import BASE_REWARD, MISSING_CODES, TRAVEL_COST, PreparedDay, PreparedPlan


def reconstruct_day(
    day: PreparedDay, legs: tuple[TravelLeg, ...], visits: tuple[ScheduledVisit, ...], end_arrival: int,
) -> DailySchedule:
    elapsed_end = max(end_arrival, *(slot.end for slot in day.breaks)) if day.breaks else end_arrival
    busy = [(leg.depart, leg.arrive) for leg in legs if leg.arrive > leg.depart]
    busy += [(item.visit.start, item.visit.end) for item in visits]
    busy += [(slot.start, slot.end) for slot in day.breaks]
    cursor, waiting = day.window.start, []
    for start, end in sorted(busy):
        if cursor < start:
            waiting.append(MinuteWindow(start=cursor, end=start))
        cursor = max(cursor, end)
    if cursor < elapsed_end:
        waiting.append(MinuteWindow(start=cursor, end=elapsed_end))
    return DailySchedule(
        date=day.date, start_location=day.start_location, end_location=day.end_location,
        start_ref=day.start_ref, end_ref=day.end_ref, end_arrival=end_arrival,
        elapsed=ScheduleSpan(start=day.window.start, end=elapsed_end), unused_minutes=day.window.end - elapsed_end,
        legs=legs, visits=visits, waiting=tuple(waiting), breaks=day.breaks,
    )


def preflight(plan: PreparedPlan) -> str | None:
    if plan.blockers:
        if any(item.code == "timezone_unavailable" for item in plan.blockers):
            return "unsupported_constraints"
        if any(item.code in MISSING_CODES | {"identity_unresolved", "identity_conflict"} for item in plan.blockers):
            return "missing_required_information"
        return "infeasible"
    if not any(day.assignments for day in plan.days):
        return "no_eligible_candidates"
    return None


def proposal(
    plan: PreparedPlan, *, algorithm: str, outcome: str, solver: str = "not_run",
    schedules: tuple[DailySchedule, ...] = (), diagnostics=None, extra: tuple[PlanningIssue, ...] = (),
) -> PlanningProposal:
    by_id = {item.poi_id: item for item in plan.candidates}
    selected_ids = [visit.poi_id for day in schedules for visit in day.visits]
    selected = tuple(SelectedPOI(
        poi_id=poi_id, name=by_id[poi_id].name, category=by_id[poi_id].category,
        recommendation_score=by_id[poi_id].final_score, matched_interests=tuple(sorted(by_id[poi_id].matched_interests)),
        coordinates=by_id[poi_id].coordinates,
    ) for poi_id in selected_ids)
    selected_set = set(selected_ids)
    omissions = list(dict.fromkeys(
        (item.code, item.poi_id, item.date) for item in (*plan.issues, *plan.blockers, *extra)
        if item.poi_id not in selected_set
    ))
    accounted = {poi_id for _, poi_id, _ in omissions}
    omitted = set(by_id) | set(plan.request.mandatory_poi_ids)
    satisfied = tuple(poi_id for poi_id in plan.request.mandatory_poi_ids
                      if plan.mandatory_aliases.get(poi_id) in selected_set)
    omitted -= selected_set | set(satisfied) | accounted
    omissions.extend(("not_selected", poi_id, None) for poi_id in sorted(omitted))
    travel = sum(leg.arrive - leg.depart for day in schedules for leg in day.legs)
    visits = sum(visit.visit.end - visit.visit.start for day in schedules for visit in day.visits)
    waiting = sum(slot.end - slot.start for day in schedules for slot in day.waiting)
    breaks = sum(slot.end - slot.start for day in schedules for slot in day.breaks)
    base = BASE_REWARD * len(selected)
    bonus = sum(plan.interest_bonus(by_id[poi_id]) for poi_id in selected_ids)
    penalty = TRAVEL_COST * travel
    assumptions = []
    warnings = []
    if schedules:
        if plan.matrix.estimated and any(day.legs for day in schedules):
            assumptions.append("Travel minutes are estimates from " + plan.matrix.provider + ".")
        if any(visit.duration_basis == "estimated" for day in schedules for visit in day.visits):
            assumptions.append("Some visit durations use category estimates.")
        if any(visit.duration_basis == "user" for day in schedules for visit in day.visits):
            assumptions.append("Some visit durations were supplied by the traveler.")
        if any(visit.duration_basis == "source_reported" for day in schedules for visit in day.visits):
            assumptions.append("Some visit durations use source-reported estimates.")
        if any(visit.opening_status != "verified" for day in schedules for visit in day.visits):
            warnings.append("Some opening hours remain unverified. Check venue hours before visiting.")
            outcome = "provisional"
        elif assumptions:
            outcome = "feasible_under_assumptions"
    return PlanningProposal(
        proposal_id=uuid4(), trip_id=plan.trip.id, trip_revision=plan.trip.updated_at, input_sha256=plan.digest(),
        destination=plan.destination, algorithm_version=algorithm, outcome=outcome, solver_outcome=solver,
        selected=selected, utility_points=base + bonus, travel_minutes=travel, visit_minutes=visits,
        waiting_minutes=waiting, break_minutes=breaks, schedules=schedules, mandatory_poi_ids=plan.request.mandatory_poi_ids,
        mandatory_aliases=plan.mandatory_aliases, mandatory_satisfied=satisfied,
        omitted=tuple(PlanningIssue(code=code, poi_id=poi_id, date=day) for code, poi_id, day in omissions),
        base_reward=base, interest_bonus=bonus, travel_penalty=penalty, objective=base + bonus - penalty,
        selected_visit_count=len(selected), assumptions=tuple(assumptions), warnings=tuple(warnings), diagnostics=diagnostics,
    )


def validated(plan: PreparedPlan, result: PlanningProposal) -> PlanningProposal:
    from .validator import validate

    checks = validate(plan, result)
    if any(item.status == "violated" for item in checks):
        failed = proposal(plan, algorithm=result.algorithm_version, outcome="validation_failed",
                          solver=result.solver_outcome, diagnostics=result.diagnostics)
        return failed.model_copy(update={"checks": checks, "warnings": ("The proposed schedule failed validation.",)})
    return result.model_copy(update={"checks": checks})
