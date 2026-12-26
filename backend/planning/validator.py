from .models import ConstraintCheck, PlanningProposal
from .operational_data import local_day_bounds
from .prepared import BASE_REWARD, TRAVEL_COST, PreparedPlan
from .travel_time import _distance_km
from ..recommendations.catalog import INELIGIBLE_CATEGORIES
from ..recommendations.features import category_key


def validate(plan: PreparedPlan, proposal: PlanningProposal) -> tuple[ConstraintCheck, ...]:
    """Validate a proposal against trusted inputs, without importing either planner."""
    checks = {}

    def check(name, condition, status="verified"):
        if checks.get(name) != "violated":
            checks[name] = status if condition else "violated"

    check("pinned_input", (proposal.trip_id, proposal.trip_revision, proposal.input_sha256, proposal.destination)
          == (plan.trip.id, plan.trip.updated_at, plan.digest(), plan.destination)
          and proposal.destination.geonameid == plan.request.geonameid)
    check("mandatory_identity_inputs", proposal.mandatory_poi_ids == plan.request.mandatory_poi_ids
          and proposal.mandatory_aliases == plan.mandatory_aliases)
    if not proposal.schedules:
        check("schedule", proposal.outcome not in ("feasible", "feasible_under_assumptions", "provisional")
              and not proposal.selected and not proposal.mandatory_satisfied
              and not any((proposal.selected_visit_count, proposal.utility_points, proposal.travel_minutes,
                           proposal.visit_minutes, proposal.waiting_minutes, proposal.break_minutes,
                           proposal.base_reward, proposal.interest_bonus, proposal.travel_penalty, proposal.objective)),
              "not_evaluable")
        return tuple(ConstraintCheck(constraint=name, status=status) for name, status in checks.items())

    expected_days = tuple(day.date for day in plan.days)
    check("dates", tuple(day.date for day in proposal.schedules) == expected_days
          and expected_days == tuple(day.date for day in plan.request.days)
          and plan.trip.start_date is not None and plan.trip.end_date is not None
          and all(plan.trip.start_date <= day <= plan.trip.end_date for day in expected_days))
    check("schedule", plan.matrix is not None and not plan.blockers)
    try:
        for day in expected_days:
            local_day_bounds(day, proposal.destination.timezone)
    except ValueError:
        check("timezone", False)
    else:
        check("timezone", True)

    cells = plan.cells()
    inputs = {day.date: day for day in plan.days}
    by_id = {item.poi_id: item for item in plan.candidates}
    excluded_categories = set(INELIGIBLE_CATEGORIES) | plan.request.excluded_categories
    seen, provider_keys, effective_ids, expected_selected = set(), set(), set(), []
    travel = visits = waiting = breaks = interest = 0
    estimated_duration = unverified_hours = has_travel = False
    for schedule in proposal.schedules:
        day = inputs.get(schedule.date)
        if day is None:
            continue
        check("anchors", (schedule.start_ref, schedule.end_ref, schedule.start_location, schedule.end_location)
              == (day.start_ref, day.end_ref, day.start_location, day.end_location))
        check("visit_limits", len(schedule.visits) <= day.max_visits)
        check("breaks", schedule.breaks == day.breaks)
        check("bounds", schedule.elapsed.start == day.window.start
              and day.window.start <= schedule.end_arrival <= day.window.end
              and day.window.start <= schedule.elapsed.end <= day.window.end
              and schedule.unused_minutes == day.window.end - schedule.elapsed.end)
        intervals = [(slot.start, slot.end, "break") for slot in schedule.breaks]
        breaks += sum(end - start for start, end, _ in intervals)
        for index, visit in enumerate(schedule.visits, 1):
            item = by_id.get(visit.poi_id)
            assignment = day.assignments.get(visit.poi_id)
            check("trusted_candidate", item is not None and assignment is not None)
            check("ordering", visit.order == index and visit.arrival <= visit.visit.start)
            if item is None or assignment is None:
                continue
            check("unique_identity", visit.poi_id not in seen and item.provider_key not in provider_keys
                  and (item.effective_poi_id is None or item.effective_poi_id not in effective_ids))
            seen.add(visit.poi_id)
            provider_keys.add(item.provider_key)
            if item.effective_poi_id:
                effective_ids.add(item.effective_poi_id)
            check("exclusions_and_radius", visit.poi_id not in plan.request.excluded_poi_ids
                  and category_key(item.category) not in excluded_categories
                  and _distance_km(plan.destination.coordinates, item.coordinates) <= plan.request.radius_km)
            duration = visit.visit.end - visit.visit.start
            check("durations", duration == assignment.duration.minutes and visit.duration_basis == assignment.duration.basis)
            estimated_duration |= assignment.duration.basis != "verified"
            check("opening_windows", any(slot.start <= visit.visit.start < visit.visit.end <= slot.end
                                        for slot in assignment.windows)
                  and (visit.opening_status, visit.opening_evidence) == (assignment.opening_status, assignment.opening_evidence)
                  and (plan.request.opening_policy != "require_verified" or visit.opening_status == "verified"))
            unverified_hours |= assignment.opening_status != "verified"
            intervals.append((visit.visit.start, visit.visit.end, "visit"))
            visits += duration
            interest += plan.interest_bonus(item)
            expected_selected.append((item.poi_id, item.name, item.category, item.final_score,
                                      tuple(sorted(item.matched_interests)), item.coordinates))
        path = (day.start_ref, *(visit.poi_id for visit in schedule.visits), day.end_ref)
        expected_legs = () if len(path) == 2 and path[0] == path[1] else tuple(zip(path, path[1:]))
        check("travel_path", tuple((leg.origin, leg.destination) for leg in schedule.legs) == expected_legs)
        previous_end = day.window.start
        for index, leg in enumerate(schedule.legs):
            cell = cells.get(leg.origin, {}).get(leg.destination)
            basis = "estimated" if plan.matrix and plan.matrix.estimated else "source_reported"
            minutes = leg.arrive - leg.depart
            check("travel_matrix", cell is not None and cell.status == "available"
                  and cell.minutes == minutes and leg.basis == basis)
            check("travel_order", previous_end <= leg.depart <= leg.arrive <= day.window.end)
            if index < len(schedule.visits):
                visit = schedule.visits[index]
                check("travel_order", visit.arrival == leg.arrive)
                previous_end = visit.visit.end
            else:
                check("travel_order", leg.arrive == schedule.end_arrival)
            if minutes > 0:
                intervals.append((leg.depart, leg.arrive, "travel"))
            has_travel = True
            travel += minutes
        if not expected_legs:
            check("travel_order", schedule.end_arrival == day.window.start)
        for slot in schedule.waiting:
            intervals.append((slot.start, slot.end, "waiting"))
            waiting += slot.end - slot.start
        cursor = day.window.start
        for start, end, _ in sorted(intervals):
            check("timeline_partition", cursor == start < end <= day.window.end)
            cursor = end
        expected_end = max([schedule.end_arrival, *(slot.end for slot in day.breaks)])
        check("timeline_partition", cursor == schedule.elapsed.end == expected_end)

    check("visit_limits", bool(seen) and len(seen) <= plan.request.candidate_limit)
    expected_satisfied = tuple(poi_id for poi_id in plan.request.mandatory_poi_ids
                               if plan.mandatory_aliases.get(poi_id) in seen)
    check("mandatory_coverage", plan.required <= seen
          and proposal.mandatory_satisfied == expected_satisfied == plan.request.mandatory_poi_ids)
    check("selected_summary", tuple((item.poi_id, item.name, item.category, item.recommendation_score, item.matched_interests,
                                    item.coordinates)
                                    for item in proposal.selected) == tuple(expected_selected))
    omitted = {item.poi_id for item in proposal.omitted if item.poi_id is not None}
    check("omitted_summary", omitted == (set(by_id) | set(plan.request.mandatory_poi_ids)) - seen - set(expected_satisfied))
    check("omitted_summary", len(set(proposal.omitted)) == len(proposal.omitted)
          and all(issue.code == "not_selected" or issue in plan.issues for issue in proposal.omitted))
    base, penalty = BASE_REWARD * len(seen), TRAVEL_COST * travel
    check("objective_and_totals", (proposal.base_reward, proposal.interest_bonus, proposal.travel_penalty, proposal.objective,
          proposal.utility_points, proposal.selected_visit_count, proposal.travel_minutes, proposal.visit_minutes,
          proposal.waiting_minutes, proposal.break_minutes)
          == (base, interest, penalty, base + interest - penalty, base + interest, len(seen), travel, visits, waiting, breaks))
    estimated_travel = has_travel and plan.matrix is not None and plan.matrix.estimated
    expected_outcome = ("provisional" if unverified_hours else
                        "feasible_under_assumptions" if estimated_duration or estimated_travel else "feasible")
    check("operational_label_consistency", proposal.outcome == expected_outcome)
    if unverified_hours and checks.get("opening_windows") == "verified":
        checks["opening_windows"] = "not_evaluable"
    if estimated_duration and checks.get("durations") == "verified":
        checks["durations"] = "satisfied_under_estimates"
    if estimated_travel and checks.get("travel_matrix") == "verified":
        checks["travel_matrix"] = "satisfied_under_estimates"
    return tuple(ConstraintCheck(constraint=name, status=status) for name, status in checks.items())
