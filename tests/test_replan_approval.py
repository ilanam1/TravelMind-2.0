import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from backend.planning.api import ApproveProposal, PlanningAPI, PreparedApproval, ReplanSolve
from backend.planning.evaluation_fixtures import fixture
from backend.planning.hybrid import optimize_hybrid
from backend.planning.models import ConstraintCheck
from backend.planning.proposal_store import BaselineReference, ProposalStore
from backend.planning.validator import validate
from backend.supabase import SupabaseError


@pytest.fixture
def held_replan():
    now = [datetime.now(UTC)]
    persistence = SimpleNamespace(receipt=AsyncMock(return_value=None), commit=AsyncMock())
    service = PlanningAPI(None, persistence, ProposalStore(clock=lambda: now[0]))
    plan = fixture()
    candidate = optimize_hybrid(plan)
    api_state = SimpleNamespace(fingerprint="a" * 64)
    current = PreparedApproval(plan, api_state, [], now[0] + timedelta(seconds=30))
    solved = ReplanSolve(candidate, validate(plan, candidate), {}, {}, current)
    session = SimpleNamespace(user=SimpleNamespace(id=plan.trip.user_id), trip=AsyncMock(return_value=plan.trip))
    baseline = BaselineReference(version_id=uuid4(), version_number=3, input_sha256="b" * 64)
    differences = {"other_changed_dates": [], "mandatory_preserved": True}
    review = service.hold_replan(session, plan.trip.id, baseline, plan.request, solved, {"diff": differences})
    body = ApproveProposal(input_sha256=candidate.input_sha256, review_sha256=review.review_sha256,
                           idempotency_key=uuid4(), acknowledge_assumptions=True)
    return SimpleNamespace(now=now, service=service, session=session, plan=plan, persistence=persistence,
                           review=review, baseline=baseline, solved=solved, body=body)


def test_review_binding_holds_exact_candidate_and_expires_with_evidence(held_replan):
    test = held_replan
    candidate = test.solved.proposal
    store = test.service.store
    entry = store.get(test.session.user.id, test.plan.trip.id, candidate.proposal_id)
    assert entry.proposal() == candidate and entry.request() == test.plan.request
    assert entry.replan.baseline == test.baseline
    assert entry.replan.review == test.review
    assert test.review.candidate_sha256 != test.review.review_sha256
    assert test.review.expires_at == test.solved.prepared.evidence_deadline
    with pytest.raises(SupabaseError) as duplicate:
        store.add(entry)
    assert duplicate.value.code == "planning_proposal_stale"
    for owner, trip in ((uuid4(), test.plan.trip.id), (test.session.user.id, uuid4())):
        with pytest.raises(SupabaseError) as rejected:
            store.get(owner, trip, candidate.proposal_id)
        assert rejected.value.code == "planning_proposal_not_found"
    test.now[0] = test.review.expires_at
    with pytest.raises(SupabaseError) as rejected:
        asyncio.run(test.service.approve(test.session, test.plan.trip.id, candidate.proposal_id, test.body))
    assert rejected.value.code == "planning_proposal_not_found"
    test.persistence.commit.assert_not_awaited()


def test_tampered_held_candidate_is_rejected_before_validation_or_write(held_replan, monkeypatch):
    test = held_replan
    candidate = test.solved.proposal
    owner, trip_id = test.session.user.id, test.plan.trip.id
    entry = test.service.store.get(owner, trip_id, candidate.proposal_id)
    tampered = candidate.model_copy(update={"utility_points": candidate.utility_points + 1})
    monkeypatch.setattr(test.service.store, "get", lambda *_: replace(entry, proposal_json=tampered.model_dump_json()))
    with pytest.raises(SupabaseError) as rejected:
        asyncio.run(test.service.approve(test.session, trip_id, candidate.proposal_id, test.body))
    assert rejected.value.code == "planning_proposal_stale"
    test.persistence.commit.assert_not_awaited()


def test_replan_registration_rejects_violated_constraints(held_replan):
    test = held_replan
    invalid = replace(test.solved, checks=(ConstraintCheck(constraint="mandatory_membership", status="violated"),))
    with pytest.raises(SupabaseError) as rejected:
        test.service.hold_replan(test.session, test.plan.trip.id, test.baseline, test.plan.request, invalid, {})
    assert rejected.value.code == "planning_proposal_stale"
    test.persistence.commit.assert_not_awaited()


def test_approval_revalidates_against_current_deterministic_inputs(held_replan, monkeypatch):
    test = held_replan
    original = test.solved.prepared
    changed_plan = replace(test.plan, preferences=tuple(value + 1 for value in test.plan.preferences) or (1,))
    current = replace(original, plan=changed_plan)
    monkeypatch.setattr(test.service, "_prepare", AsyncMock(return_value=current))
    with pytest.raises(SupabaseError) as rejected:
        asyncio.run(test.service.approve(test.session, test.plan.trip.id, test.solved.proposal.proposal_id, test.body))
    assert rejected.value.code == "planning_proposal_stale"
    test.persistence.commit.assert_not_awaited()
