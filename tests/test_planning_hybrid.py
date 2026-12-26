from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from backend.planning import hybrid
from backend.planning.evaluation_fixtures import IDS, synthetic_cases
from backend.planning.greedy import greedy
from backend.planning.models import PlanningRequest
from backend.planning.optimizer import SolverConfig, optimize
from backend.planning.proposal_store import HeldProposal, ProposalStore
from backend.planning.schedule import proposal, validated
from backend.supabase import SupabaseError


@pytest.fixture
def options():
    _, plan = next(synthetic_cases())
    smaller = replace(plan, days=(replace(plan.days[0], assignments={IDS[0]: plan.days[0].assignments[IDS[0]]}),))
    alternative = greedy(smaller)
    low = validated(plan, proposal(plan, algorithm=alternative.algorithm_version, outcome="feasible",
                                   schedules=alternative.schedules))
    high = optimize(plan)
    assert low.schedules and high.objective > low.objective
    return plan, low, high


@pytest.mark.parametrize(("g", "c", "solver_outcome", "selected", "reason"), (
    ("low", "high", "optimal", "cp_sat", "higher_objective"),
    ("high", "low", "feasible", "greedy", "higher_objective"),
    ("high", "high", "optimal", "cp_sat", "objective_tie_prefers_cp_sat"),
    ("low", None, "unknown", "greedy", "only_valid_schedule"),
    (None, "high", "optimal", "cp_sat", "only_valid_schedule"),
    ("high", "low", "optimal", None, "solver_contradicts_valid_greedy"),
    ("high", None, "infeasible", None, "solver_contradicts_valid_greedy"),
    (None, None, "unknown", None, "no_valid_schedule"),
))
def test_hybrid_selection(monkeypatch, options, g, c, solver_outcome, selected, reason):
    plan, low, high = options
    results = {"low": low, "high": high}
    greedy_result = results.get(g) or proposal(plan, algorithm="greedy", outcome="greedy_failed")
    cp = (results[c].model_copy(update={"solver_outcome": solver_outcome}) if c else
          proposal(plan, algorithm="cp", outcome="infeasible" if solver_outcome == "infeasible" else "timeout_without_solution",
                   solver=solver_outcome))
    monkeypatch.setattr(hybrid, "greedy", lambda _: greedy_result)
    hinted = []

    def run(inputs, config, *, hint=None):
        assert inputs is plan
        hinted.append(hint)
        return cp

    monkeypatch.setattr(hybrid, "optimize", run)
    result = hybrid.optimize_hybrid(plan)
    assert result.hybrid.selected_algorithm == selected
    assert result.hybrid.selection_reason == reason and result.solver_outcome == solver_outcome
    assert result.hybrid.modeled_optimality == (selected == "cp_sat" and solver_outcome == "optimal")
    assert hinted == [greedy_result if g else None]
    if reason == "solver_contradicts_valid_greedy":
        assert result.outcome == "model_inconsistent" and not result.schedules


def test_hybrid_rejects_corrupt_incumbent(monkeypatch, options):
    plan, _, high = options
    monkeypatch.setattr(hybrid, "optimize", lambda *args, **kwargs: high.model_copy(update={"objective": 100000}))
    result = hybrid.optimize_hybrid(plan)
    assert result.hybrid.selected_algorithm == "greedy" and result.hybrid.cp_sat.validation == "rejected"


def test_hints_are_used_only_for_valid_inputs(options):
    plan, low, high = options
    result = optimize(plan, SolverConfig(), hint=low)
    assert result.diagnostics.hint_supplied and result.objective == high.objective
    result = optimize(plan, hint=low.model_copy(update={"input_sha256": "3" * 64}))
    assert not result.diagnostics.hint_supplied


def test_request_defaults_keep_the_same_pinned_input_after_serialization(options):
    plan, _, _ = options
    reopened = PlanningRequest.model_validate_json(plan.request.model_dump_json())
    assert replace(plan, request=reopened).digest() == plan.digest()


def test_proposal_store_ownership_expiry_and_capacity(options):
    plan, _, result = options
    clock = [datetime(2026, 12, 8, tzinfo=UTC)]
    store = ProposalStore(per_owner=1, capacity=2, clock=lambda: clock[0])
    owner, other, third = uuid4(), uuid4(), uuid4()
    entry = HeldProposal(owner, plan.trip.id, result.proposal_id, clock[0], clock[0] + store.ttl, "digest", (),
                         plan.request.model_dump_json(), result.model_dump_json())
    store.add(entry)
    assert store.get(owner, plan.trip.id, result.proposal_id).proposal() == result
    with pytest.raises(SupabaseError) as error:
        store.get(other, plan.trip.id, result.proposal_id)
    assert error.value.status == 404
    with pytest.raises(SupabaseError) as error:
        store.check_capacity(owner)
    assert error.value.status == 429
    store.add(replace(entry, owner_id=other, proposal_id=uuid4()))
    with pytest.raises(SupabaseError) as error:
        store.check_capacity(third)
    assert error.value.status == 429
    clock[0] = entry.expires_at
    store.check_capacity(owner)
    with pytest.raises(SupabaseError) as error:
        store.get(owner, plan.trip.id, result.proposal_id)
    assert error.value.status == 404
