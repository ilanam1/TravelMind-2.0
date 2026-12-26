from dataclasses import replace
from datetime import time, timedelta
from itertools import permutations

import pytest
from ortools.sat.python import cp_model

from backend.planning.evaluation_fixtures import (
    AS_OF, DESTINATION, FIRST, IDS, MatrixFixture, candidate, days_for, fixture, hours, synthetic_cases, trip_for,
)
from backend.planning.greedy import greedy
from backend.planning.models import MinuteWindow, PlanningIssue, PlanningRequest
from backend.planning.optimizer import SolverConfig, optimize
from backend.planning.prepared import prepare_assignments
from backend.planning.validator import validate


EXPECTED = {
    "known_optimum": ("provisional", "optimal"), "multi_day_clustering": ("provisional", "optimal"),
    "mandatory_time_competition": ("infeasible", "infeasible"),
    "conflicting_mandatory_windows": ("infeasible", "infeasible"),
    "closed_day": ("no_eligible_candidates", "not_run"),
    "disjoint_windows": ("feasible_under_assumptions", "optimal"),
    "unknown_permissive": ("provisional", "optimal"), "unknown_strict": ("missing_required_information", "not_run"),
    "overnight_opening": ("feasible_under_assumptions", "optimal"),
    "date_exception": ("feasible_under_assumptions", "optimal"),
    "asymmetric_matrix": ("provisional", "optimal"),
    "unreachable_directed_leg": ("infeasible", "infeasible"),
    "unknown_directed_leg": ("missing_required_information", "infeasible"),
    "fixed_breaks": ("provisional", "optimal"), "continuous_leg_break_conflict": ("infeasible", "infeasible"),
    "distinct_anchors": ("provisional", "optimal"), "coincident_anchors": ("provisional", "optimal"),
    "empty_day_anchor_leg": ("provisional", "optimal"), "duplicate_effective_identity": ("provisional", "optimal"),
    "mandatory_category_exclusion": ("infeasible", "not_run"),
    "no_positive_interests": ("provisional", "optimal"), "unknown_interest_evidence": ("provisional", "optimal"),
    "unsupported_duration": ("missing_required_information", "not_run"), "insufficient_time": ("infeasible", "not_run"),
}


@pytest.fixture(scope="module")
def plans():
    return dict(synthetic_cases())


@pytest.mark.parametrize("name", EXPECTED)
def test_synthetic_outcomes(name, plans):
    plan = plans[name]
    result = optimize(plan)
    baseline = greedy(plan)
    assert (result.outcome, result.solver_outcome) == EXPECTED[name]
    assert result.input_sha256 == baseline.input_sha256 == plan.digest()
    assert not any(check.status == "violated" for check in (*result.checks, *baseline.checks))
    if result.schedules:
        assert result.diagnostics.solver_objective == result.diagnostics.best_bound == result.objective
        assert baseline.schedules and result.objective >= baseline.objective
    else:
        assert not baseline.schedules


def test_exhaustive_one_day_optimum(plans):
    plan = plans["known_optimum"]
    ids = IDS[:3]
    costs = [[0, 2, 7, 5], [6, 0, 3, 5], [4, 6, 0, 5], [5, 5, 5, 0]]
    options = []
    for count in (1, 2):
        for order in permutations(range(1, 4), count):
            path = (0, *order, 0)
            travel = sum(costs[left][right] for left, right in zip(path, path[1:]))
            if travel + count * 45 <= 180:
                options.append((count * 900 - 10 * travel, tuple(ids[i - 1] for i in order)))
    expected_value, expected_order = max(options)
    solved = optimize(plan)
    assert solved.objective == expected_value == 1710
    assert tuple(item.poi_id for item in solved.selected) == expected_order


def test_schedule_breaks_opening_and_waiting(plans):
    disjoint = optimize(plans["disjoint_windows"]).schedules[0]
    assert 600 <= disjoint.visits[0].visit.start < disjoint.visits[0].visit.end <= 660
    assert disjoint.visits[0].opening_evidence.startswith("observation:")
    assert disjoint.waiting
    assert optimize(plans["overnight_opening"]).schedules[0].visits[0].visit.end <= 120
    assert optimize(plans["date_exception"]).schedules[0].visits[0].visit.start >= 630
    result = optimize(plans["fixed_breaks"])
    day = result.schedules[0]
    assert result.break_minutes == 15
    assert result.waiting_minutes + result.break_minutes + result.travel_minutes + result.visit_minutes == day.elapsed.end - 540
    assert day.elapsed.end + day.unused_minutes == 660


def test_reconstruction_of_anchors_aliases_and_clusters(plans):
    empty = optimize(plans["empty_day_anchor_leg"]).schedules[1]
    assert not empty.visits and len(empty.legs) == 1
    assert empty.legs[0].arrive - empty.legs[0].depart == 12
    coincident = optimize(plans["coincident_anchors"]).schedules[0]
    assert coincident.start_ref == coincident.end_ref and len(coincident.legs) == 2
    assert all(leg.depart == leg.arrive for leg in coincident.legs)
    alias = optimize(plans["duplicate_effective_identity"])
    assert alias.mandatory_satisfied == IDS[:2] and alias.selected_visit_count == 1
    clustered = optimize(plans["multi_day_clustering"])
    assert len({visit.poi_id for day in clustered.schedules for visit in day.visits}) == 6
    assert sorted(len(day.visits) for day in clustered.schedules) == [3, 3]


def test_distinct_anchors_and_break_after_arrival(plans):
    result = optimize(plans["distinct_anchors"])
    day = result.schedules[0]
    assert day.start_ref != day.end_ref
    assert day.legs[-1].destination == day.end_ref and day.end_arrival == day.legs[-1].arrive
    days = days_for(1, breaks=(MinuteWindow(start=690, end=705),))
    plan = fixture(1, days=days, mandatory=IDS[:1], candidates=(candidate(0, observations=(hours((540, 595)),)),))
    schedule = greedy(plan).schedules[0]
    assert schedule.end_arrival < schedule.breaks[0].start
    assert schedule.elapsed.end == 705 and schedule.unused_minutes == 15


@pytest.mark.parametrize(("mutation", "expected"), (
    ("objective", "objective_and_totals"), ("digest", "pinned_input"), ("alias", "mandatory_identity_inputs"),
    ("arrival", "travel_order"), ("duration", "durations"), ("overlap", "timeline_partition"),
    ("path", "travel_path"), ("evidence", "opening_windows"), ("omissions", "omitted_summary"),
    ("scope", "exclusions_and_radius"),
))
def test_independent_validation_rejects_corruption(mutation, expected, plans):
    plan = plans["disjoint_windows"]
    valid = optimize(plan)
    day = valid.schedules[0]
    visit = day.visits[0]
    if mutation == "objective":
        invalid = valid.model_copy(update={"objective": valid.objective + 1})
    elif mutation == "digest":
        invalid = valid.model_copy(update={"input_sha256": "1" * 64})
    elif mutation == "alias":
        invalid = valid.model_copy(update={"mandatory_aliases": {}})
    elif mutation == "omissions":
        invalid = valid.model_copy(update={"omitted": (PlanningIssue(code="not_selected", poi_id=IDS[0]),)})
    elif mutation == "scope":
        invalid = valid
        plan = replace(plan, request=plan.request.model_copy(update={"excluded_poi_ids": IDS[:1]}))
    else:
        if mutation == "arrival":
            day = day.model_copy(update={"end_arrival": day.end_arrival + 1})
        elif mutation == "duration":
            moved = visit.visit.model_copy(update={"end": visit.visit.end + 1})
            day = day.model_copy(update={"visits": (visit.model_copy(update={"visit": moved}),)})
        elif mutation == "overlap":
            day = day.model_copy(update={"waiting": (*day.waiting, visit.visit)})
        elif mutation == "path":
            day = day.model_copy(update={"legs": tuple(reversed(day.legs))})
        elif mutation == "evidence":
            day = day.model_copy(update={"visits": (visit.model_copy(update={"opening_status": "unknown"}),)})
        invalid = valid.model_copy(update={"schedules": (day,)})
    assert expected in {check.constraint for check in validate(plan, invalid) if check.status == "violated"}


def test_duration_precedence_and_uncertain_hours():
    from backend.planning.operational_data import DurationRange, Fact, Observation

    fixed = Observation(fact=Fact.DURATION, value=DurationRange(min_minutes=55, max_minutes=60),
                        source_type="other", source_ref="synthetic", observation_ref="duration",
                        scope_key="default", observed_at=AS_OF)
    opening = hours((540, 720)).model_copy(update={
        "verification_status": "unverified", "verified_at": None, "verification_ref": None,
    })
    item = candidate(0, observations=(fixed, opening))
    prepared = fixture(1, candidates=(item,), mandatory=IDS[:1], pace="intensive")
    solved = optimize(prepared)
    assert solved.outcome == "provisional" and solved.visit_minutes == 60
    assert solved.schedules[0].visits[0].duration_basis == "source_reported"
    assert solved.schedules[0].visits[0].opening_status == "source_reported"
    override = fixture(1, candidates=(item,), mandatory=IDS[:1], durations={IDS[0]: 35}, pace="relaxed")
    assert optimize(override).visit_minutes == 35
    stale = opening.model_copy(update={"refresh_after": AS_OF - timedelta(days=1)})
    conflicting = hours((600, 680), reference="contradiction")
    for observations, state in (((stale,), "stale"), ((opening, conflicting), "conflicting")):
        item = candidate(0, observations=observations)
        permissive = optimize(fixture(1, candidates=(item,), mandatory=IDS[:1]))
        assert permissive.schedules[0].visits[0].opening_status == state
        assert permissive.schedules[0].visits[0].opening_evidence is None
        strict = optimize(fixture(1, candidates=(item,), mandatory=IDS[:1], opening_policy="require_verified"))
        assert strict.outcome == "missing_required_information" and strict.omitted[0].code == f"hours_{state}"


def test_dst_transition_is_unsupported():
    days = (days_for(1)[0].model_copy(update={"date": FIRST.replace(month=3, day=29)}),)
    request = PlanningRequest(geonameid="1", days=days)
    destination = DESTINATION.model_copy(update={"timezone": "Europe/Rome"})
    plan = prepare_assignments(trip_for(days), request, destination, (candidate(0),), {}, MatrixFixture({}), as_of=AS_OF)
    assert optimize(plan).outcome == "unsupported_constraints" and plan.matrix is None


@pytest.mark.parametrize(("status", "expected"), (
    (cp_model.UNKNOWN, "solver_unresolved"), (cp_model.MODEL_INVALID, "model_invalid"),
))
def test_non_solution_status_never_reads_values(monkeypatch, status, expected, plans):
    class NoSolution:
        parameters = type("Parameters", (), {})()
        wall_time = 0.0

        def solve(self, model):
            return status

        def status_name(self, current):
            return current.name

    monkeypatch.setattr(cp_model, "CpSolver", NoSolution)
    result = optimize(plans["known_optimum"])
    assert result.outcome == expected and not result.schedules


def test_bounded_stress_and_digest(plans):
    plan = plans["max_days_candidates"]
    assert len(plan.days) == 14 and len(plan.candidates) == 60 and len(plan.matrix.cells) == 74
    result = optimize(plan, SolverConfig(0.01))
    assert result.solver_outcome in {"unknown", "feasible", "optimal"}
    assert result.diagnostics.assignments == 840
    assert result.diagnostics.directed_arcs <= 14 * (60 * 59 + 121)
    assert result.input_sha256 == plan.digest()
    assert not any(check.status == "violated" for check in result.checks)


def test_solver_can_repair_a_route_greedy_cannot_construct():
    start = f"start:{FIRST}"
    end = f"end:{FIRST}"
    days = (days_for(1, end=time(11))[0].model_copy(update={"end_location": DESTINATION.coordinates.model_copy(
        update={"longitude": 12.50},
    )}),)
    first, second = IDS[:2]
    plan = fixture(2, days=days, mandatory=(first, second), default=5, overrides={
        (start, end): "unreachable", (first, end): "unreachable", (start, second): "unreachable",
    })
    assert greedy(plan).outcome == "greedy_failed"
    assert optimize(plan).mandatory_satisfied == (first, second)
