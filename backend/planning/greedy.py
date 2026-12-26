from dataclasses import dataclass

from .models import MinuteWindow, ScheduledVisit, TravelLeg
from .prepared import BASE_REWARD, TRAVEL_COST, PreparedDay, PreparedPlan
from .schedule import preflight, proposal, reconstruct_day, validated

ALGORITHM = "greedy-best-insertion-v1"


@dataclass(frozen=True)
class Route:
    travel: int
    end_arrival: int
    legs: tuple
    visits: tuple


def _slot(earliest, minutes, windows, breaks):
    for window in windows:
        start = max(earliest, window.start)
        if minutes:
            for pause in breaks:
                if start < pause.end and start + minutes > pause.start:
                    start = pause.end
        if start + minutes <= window.end:
            return start
    return None


def _route(day: PreparedDay, ids, cells) -> Route | None:
    legs, visits = [], []
    origin, cursor, travel = day.start_ref, day.window.start, 0
    for target in (*ids, day.end_ref):
        cell = cells[origin][target]
        if cell.status != "available":
            return None
        depart = _slot(cursor, cell.minutes, (day.window,), day.breaks)
        if depart is None:
            return None
        arrive = depart + cell.minutes
        travel += cell.minutes
        if origin != target:
            legs.append((origin, target, depart, arrive))
        if target == day.end_ref:
            return Route(travel, arrive, tuple(legs), tuple(visits))
        assignment = day.assignments[target]
        start = _slot(arrive, assignment.duration.minutes, assignment.windows, day.breaks)
        if start is None:
            return None
        cursor, origin = start + assignment.duration.minutes, target
        visits.append((target, arrive, start, cursor))
    return None


def _best(ids, orders, routes, plan, cells, rewards, *, repair_only=False):
    best = None
    for poi_id in sorted(ids):
        for day_index, day in enumerate(plan.days):
            order, before = orders[day_index], routes[day_index]
            if len(order) >= day.max_visits or poi_id not in day.assignments or repair_only and before is not None:
                continue
            for index in range(len(order) + 1):
                trial = (*order[:index], poi_id, *order[index:])
                route = _route(day, trial, cells)
                if route is None:
                    continue
                delta = rewards[poi_id] - TRAVEL_COST * (route.travel - (before.travel if before else 0))
                key = (before is not None, -delta, poi_id, day_index, index)
                if best is None or key < best[0]:
                    best = (key, trial, route)
    return best


def greedy(plan: PreparedPlan):
    outcome = preflight(plan)
    if outcome:
        return validated(plan, proposal(plan, algorithm=ALGORITHM, outcome=outcome))

    cells = plan.cells()
    orders = [() for _ in plan.days]
    routes = [_route(day, (), cells) for day in plan.days]
    rewards = {item.poi_id: BASE_REWARD + plan.interest_bonus(item) for item in plan.candidates}
    remaining = set(rewards)

    def accept(best):
        (_, _, poi_id, day_index, _), order, route = best
        orders[day_index], routes[day_index] = order, route
        remaining.remove(poi_id)

    def deadline(poi_id):
        return min((day.date, max(slot.end for slot in day.assignments[poi_id].windows))
                   for day in plan.days if poi_id in day.assignments), poi_id

    def fail():
        return validated(plan, proposal(plan, algorithm=ALGORITHM, outcome="greedy_failed"))

    for poi_id in sorted(plan.required, key=deadline):
        best = _best((poi_id,), orders, routes, plan, cells, rewards)
        if best is None:
            return fail()
        accept(best)
    while any(route is None for route in routes):
        best = _best(remaining, orders, routes, plan, cells, rewards, repair_only=True)
        if best is None:
            return fail()
        accept(best)
    while remaining:
        best = _best(remaining, orders, routes, plan, cells, rewards)
        if best is None or (best[0][1] >= 0 and any(orders)):
            break
        # The shared model requires a visit. If necessary, use the best feasible singleton.
        accept(best)
    if not any(orders):
        return fail()
    basis = "estimated" if plan.matrix.estimated else "source_reported"
    schedules = []
    for day, route in zip(plan.days, routes, strict=True):
        legs = tuple(TravelLeg(origin=origin, destination=target, depart=depart, arrive=arrive, basis=basis)
                     for origin, target, depart, arrive in route.legs)
        visits = []
        for index, (poi_id, arrive, start, end) in enumerate(route.visits, 1):
            assignment = day.assignments[poi_id]
            visits.append(ScheduledVisit(poi_id=poi_id, order=index, arrival=arrive, visit=MinuteWindow(start=start, end=end),
                                         duration_basis=assignment.duration.basis, opening_evidence=assignment.opening_evidence,
                                         opening_status=assignment.opening_status))
        schedules.append(reconstruct_day(day, legs, tuple(visits), route.end_arrival))
    return validated(plan, proposal(plan, algorithm=ALGORITHM, outcome="feasible", schedules=tuple(schedules)))
