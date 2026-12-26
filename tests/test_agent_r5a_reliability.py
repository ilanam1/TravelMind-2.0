import pytest

from backend.agents.provider import OpenAIProvider, ProviderOutputFailure
from backend.agents.planning_agent import PlanningAgent
from backend.agents.replan_changes import resolve_window
from backend.agents.replan_contracts import ChangeWindow, ReplanResult
from backend.agents.replan_entities import ReplanRejected
from backend.planning.evaluation_fixtures import days_for, fixture
from test_agents import READ, Script, action, agent_catalog, chat, final_decision, setup
from test_extended_replanning import CHANGES, changes, window


def test_read_as_intermediate_cannot_hide_a_known_preview_failure(setup, monkeypatch):
    async def preview(_agent, _session, _context, args):
        assert args.scope == "localized"
        return ReplanResult(tool=CHANGES, status="unsupported_change", reason="localized_unsupported")

    monkeypatch.setattr(PlanningAgent, "preview_changes", preview)
    provider = Script(action(READ), action(CHANGES, changes(window("change_day_start", at="09:30"),
                                                            scope="localized"), id="preview"))
    app, _ = setup(provider)
    result = chat(app, "Could we start later on the second day while keeping the rest of the trip fixed?").json()
    assert result["outcome"] == "unsupported" and result["trace"]["tool_calls"] == 2
    assert "preview_trip_replan" not in {tool["name"] for tool in provider.requests[0].tools}
    evidence, = result["evidence"]
    assert evidence["reason"] == "localized_unsupported"


@pytest.mark.parametrize(("operation", "at", "expected"), [
    ("shorten_day", "11:30", "shorten_day"),
    ("extend_day", "13:15", "extend_day"),
    ("change_day_start", "09:15", "change_day_start"),
    ("shorten_day", "13:15", "not_shorter"),
    ("extend_day", "11:30", "not_longer"),
])
def test_verified_calendar_does_not_reverse_typed_direction(operation, at, expected):
    plan = fixture(days=days_for(2))
    edit = ChangeWindow.model_validate(window(operation, at=at))
    if expected.startswith("not_"):
        with pytest.raises(ReplanRejected) as rejected:
            resolve_window(plan.request, plan.trip, edit)
        assert rejected.value.result.reason == expected
    else:
        resolved = resolve_window(plan.request, plan.trip, edit)
        assert resolved.operation == expected and resolved.date == plan.request.days[1].date


def message(part):
    return {"type": "message", "role": "assistant", "phase": "final_answer", "content": [part]}


@pytest.mark.parametrize(("envelope", "stage"), [
    ({"status": "incomplete", "output": []}, "incomplete"),
    ({"status": "completed", "output": {}}, "response_envelope"),
    ({"status": "completed", "output": [None]}, "output_item"),
    ({"status": "completed", "output": []}, "missing_output"),
    ({"status": "completed", "output": [message({"type": "refusal", "refusal": "private"})]}, "refusal"),
    ({"status": "completed", "output": [message({"type": "output_text", "text": "private"})]}, "decision_json"),
    ({"status": "completed", "output": [message({"type": "output_text", "text": '{"decision":"use_results"}'})]},
     "decision_schema"),
    ({"status": "completed", "output": [{"type": "function_call", "call_id": "x", "status": "incomplete"}]},
     "tool_continuation"),
])
def test_output_failures_have_finite_stages(envelope, stage):
    with pytest.raises(ProviderOutputFailure) as error:
        OpenAIProvider._turn(envelope)
    assert error.value.stage == stage and str(error.value) == "invalid_model_output"
