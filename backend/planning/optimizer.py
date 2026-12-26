from collections import defaultdict
from dataclasses import dataclass
from math import isfinite
from time import perf_counter

import ortools
from ortools.sat.python import cp_model

from .models import MinuteWindow, PlanningIssue, PlanningProposal, ScheduledVisit, SolverDiagnostics, TravelLeg
from .prepared import BASE_REWARD, MISSING_CODES, TRAVEL_COST, PreparedDay, PreparedPlan
from .schedule import preflight, proposal, reconstruct_day, validated

ALGORITHM = "cp-sat-circuit-v1"


@dataclass(frozen=True)
class SolverConfig:
    time_limit_seconds: float = 5.0
    seed: int = 0
    workers: int = 1

    def __post_init__(self):
        if not isfinite(self.time_limit_seconds) or not 0 < self.time_limit_seconds <= 60:
            raise ValueError("Solver time limit must be positive and at most 60 seconds.")
        if not 0 <= self.seed < 2**31 or not 1 <= self.workers <= 8:
            raise ValueError("Solver seed or worker count is outside the supported range.")


@dataclass
class DayModel:
    day: PreparedDay
    refs: tuple[str, ...]
    starts: dict
    arrivals: dict
    departures: dict
    arcs: dict
    active: dict
    has_unknown_travel: bool


def _build_day(model, day, cells, rewards, selections, objective):
    refs = (day.start_ref, day.end_ref, *day.assignments)
    low, high = day.window.start, day.window.end
    def local(name):
        return f"{day.date}:{name}"

    durations = {0: 0}
    earliest = {0: low}
    latest = {1: high}
    starts, arrivals, departures, arcs, active_by_node = {}, {}, {}, {}, {}
    intervals = [model.new_fixed_size_interval_var(slot.start, slot.end - slot.start, local(f"break:{i}"))
                 for i, slot in enumerate(day.breaks)]
    circuit = [(1, 0, model.new_constant(1))]
    daily_selections = []
    for index, poi_id in enumerate(refs[2:], 2):
        assignment = day.assignments[poi_id]
        duration = durations[index] = assignment.duration.minutes
        earliest[index] = min(window.start for window in assignment.windows)
        latest[index] = max(window.end for window in assignment.windows) - duration
        active = model.new_bool_var(local(f"x:{index}"))
        active_by_node[index] = active
        start = starts[index] = model.new_int_var(earliest[index], latest[index], local(f"visit:{index}"))
        arrival = arrivals[index] = model.new_int_var(low, high, local(f"arrival:{index}"))
        model.add(start >= arrival).only_enforce_if(active)
        intervals.append(model.new_optional_fixed_size_interval_var(start, duration, active, local(f"stay:{index}")))
        circuit.append((index, index, active.Not()))
        selectors = []
        for j, window in enumerate(assignment.windows):
            selected = model.new_bool_var(local(f"window:{index}:{j}"))
            model.add(start >= window.start).only_enforce_if(selected)
            model.add(start + duration <= window.end).only_enforce_if(selected)
            selectors.append(selected)
        model.add(sum(selectors) == active)
        selections[poi_id].append(active)
        daily_selections.append(active)
        objective.append(rewards[poi_id] * active)
    model.add(sum(daily_selections) <= day.max_visits)
    arrivals[1] = model.new_int_var(low, high, local("end-arrival"))
    has_unknown = False
    for origin in (0, *starts):
        depart = departures[origin] = model.new_int_var(low, high, local(f"departure:{origin}"))
        outgoing, positive = [], []
        for target in arrivals:
            if origin == target:
                continue
            if earliest[origin] + durations[origin] > latest[target]:
                continue
            cell = cells[refs[origin]][refs[target]]
            if cell.status != "available":
                has_unknown |= cell.status == "unknown"
                continue
            minutes = cell.minutes
            if earliest[origin] + durations[origin] + minutes > latest[target]:
                continue
            arc = model.new_bool_var(local(f"arc:{origin}:{target}"))
            arcs[origin, target] = arc
            circuit.append((origin, target, arc))
            model.add(arrivals[target] == depart + minutes).only_enforce_if(arc)
            if origin:
                model.add(depart >= starts[origin] + durations[origin]).only_enforce_if(arc)
            elif target == 1 and day.start_ref == day.end_ref:
                model.add(depart == low).only_enforce_if(arc)
            if minutes:
                positive.append(arc)
                outgoing.append(minutes * arc)
                objective.append(-TRAVEL_COST * minutes * arc)
        if outgoing:
            moving = model.new_bool_var(local(f"moving:{origin}"))
            model.add(moving == sum(positive))
            duration = model.new_int_var(0, high - low, local(f"travel-minutes:{origin}"))
            model.add(duration == sum(outgoing))
            arrival = model.new_int_var(low, high, local(f"travel-end:{origin}"))
            intervals.append(model.new_optional_interval_var(depart, duration, arrival, moving, local(f"travel:{origin}")))
    model.add_circuit(circuit)
    model.add_no_overlap(intervals)
    return DayModel(day, refs, starts, arrivals, departures, arcs, active_by_node, has_unknown)


def _hint(model, days, schedules):
    values = []
    for day, schedule in zip(days, schedules, strict=True):
        indices = {poi_id: index for index, poi_id in enumerate(day.refs[2:], 2)}
        stops = {indices[visit.poi_id]: visit for visit in schedule.visits}
        path = (0, *stops, 1)
        edges = tuple(zip(path, path[1:]))
        if any(edge not in day.arcs for edge in edges):
            return False
        values.extend((var, int(index in stops)) for index, var in day.active.items())
        used = set(edges)
        values.extend((var, int(edge in used)) for edge, var in day.arcs.items())
        for index, visit in stops.items():
            values.extend(((day.starts[index], visit.visit.start), (day.arrivals[index], visit.arrival)))
        values.append((day.arrivals[1], schedule.end_arrival))
        if schedule.legs:
            values.extend((day.departures[origin], leg.depart)
                          for (origin, _), leg in zip(edges, schedule.legs, strict=True))
        else:
            values.append((day.departures[0], day.day.window.start))
    for var, value in values:
        model.add_hint(var, value)
    return bool(values)


def _extract(model, solver, basis):
    successor = {origin: target for (origin, target), arc in model.arcs.items() if solver.boolean_value(arc)}
    cursor, legs, visits = 0, [], []
    end_arrival = solver.value(model.arrivals[1])
    while cursor != 1:
        target = successor[cursor]
        origin_ref, target_ref = model.refs[cursor], model.refs[target]
        arrive = solver.value(model.arrivals[target])
        if origin_ref != target_ref:
            legs.append(TravelLeg(origin=origin_ref, destination=target_ref, depart=solver.value(model.departures[cursor]),
                                  arrive=arrive, basis=basis))
        if target != 1:
            assignment = model.day.assignments[target_ref]
            start = solver.value(model.starts[target])
            visits.append(ScheduledVisit(poi_id=target_ref, order=len(visits) + 1, arrival=arrive,
                                         visit=MinuteWindow(start=start, end=start + assignment.duration.minutes),
                                         duration_basis=assignment.duration.basis,
                                         opening_status=assignment.opening_status, opening_evidence=assignment.opening_evidence))
        cursor = target
    return reconstruct_day(model.day, tuple(legs), tuple(visits), end_arrival)


def optimize(plan: PreparedPlan, config: SolverConfig = SolverConfig(), *, hint: PlanningProposal | None = None):
    outcome = preflight(plan)
    if outcome:
        return validated(plan, proposal(plan, algorithm=ALGORITHM, outcome=outcome))

    start = perf_counter()
    model, selections, terms = cp_model.CpModel(), defaultdict(list), []
    cells = plan.cells()
    rewards = {item.poi_id: BASE_REWARD + plan.interest_bonus(item) for item in plan.candidates}
    days = [_build_day(model, day, cells, rewards, selections, terms) for day in plan.days]
    for poi_id, chosen in selections.items():
        if poi_id in plan.required:
            model.add(sum(chosen) == 1)
        else:
            model.add(sum(chosen) <= 1)
    model.add(sum(var for chosen in selections.values() for var in chosen) >= 1)
    model.maximize(sum(terms))
    hint_supplied = False
    if hint and hint.schedules:
        from .validator import validate

        if all(check.status != "violated" for check in validate(plan, hint)):
            hint_supplied = _hint(model, days, hint.schedules)
    build_seconds = perf_counter() - start

    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = config.time_limit_seconds
    solver.parameters.num_search_workers = config.workers
    solver.parameters.random_seed = config.seed
    start = perf_counter()
    status = solver.solve(model)
    solve_seconds = perf_counter() - start
    solved = status in (cp_model.OPTIMAL, cp_model.FEASIBLE)
    diagnostics = SolverDiagnostics(
        engine_version=ortools.__version__, status=solver.status_name(status), time_limit_seconds=config.time_limit_seconds,
        workers=config.workers, seed=config.seed, model_seconds=build_seconds, solve_seconds=solve_seconds,
        variables=len(model.proto.variables), constraints=len(model.proto.constraints),
        assignments=sum(map(len, selections.values())), directed_arcs=sum(len(day.arcs) for day in days),
        solver_objective=solver.objective_value if solved else None,
        best_bound=solver.best_objective_bound if solved else None,
        hint_supplied=hint_supplied,
    )
    kwargs = {"algorithm": ALGORITHM, "diagnostics": diagnostics, "solver": diagnostics.status.lower()}
    if solved:
        basis = "estimated" if plan.matrix.estimated else "source_reported"
        schedules = tuple(_extract(day, solver, basis) for day in days)
        result = proposal(plan, outcome="feasible", schedules=schedules, **kwargs)
    elif status == cp_model.INFEASIBLE:
        if any(day.has_unknown_travel for day in days):
            result = proposal(plan, outcome="missing_required_information",
                              extra=(PlanningIssue(code="travel_unknown"),), **kwargs)
        elif any(item.code in MISSING_CODES for item in plan.issues):
            result = proposal(plan, outcome="missing_required_information", **kwargs)
        else:
            result = proposal(plan, outcome="infeasible", **kwargs)
    elif status == cp_model.MODEL_INVALID:
        result = proposal(plan, outcome="model_invalid", **kwargs)
    else:
        outcome = "timeout_without_solution" if solver.wall_time >= 0.95 * config.time_limit_seconds else "solver_unresolved"
        result = proposal(plan, outcome=outcome, extra=(PlanningIssue(code="solver_unresolved"),), **kwargs)
    return validated(plan, result)
