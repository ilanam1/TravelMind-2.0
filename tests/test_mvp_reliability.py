from datetime import UTC, datetime
import json
import os
from types import SimpleNamespace

import httpx
import pytest

from backend.agents.planning_agent import PlanningAgent
from backend.agents.replan_changes import resolve_window
from backend.agents.replan_contracts import ChangeWindow, ReplanResult
from backend.agents.replan_entities import ReplanRejected
from backend.planning.evaluation_fixtures import days_for, fixture
from evaluation.agent_stage67b4 import mvp_launcher as mvp
import test_local_supabase_b4_evaluation as b4
from test_agents import READ, Script, action, agent_catalog, chat, setup
from test_b4_r4_cohort_launcher import KEY, rows
from test_extended_replanning import CHANGES, changes, window
from test_local_supabase_extended_replanning import live_backend_env, planning_catalog
from test_local_supabase_itinerary import local_admin
from test_local_supabase_planning import scenario
from test_local_supabase_trips import live


@pytest.mark.parametrize(("selectors", "expected"), [
    ({"day_number": 2}, "ok"),
    ({"day_date": "second"}, "ok"),
    ({"relative_day": "today"}, "ok"),
    ({"day_number": 2, "day_date": "second"}, "ok"),
    ({"day_number": 2, "day_date": "second", "relative_day": "today"}, "ok"),
    ({"day_number": 2, "day_date": "first"}, "conflicting_day_selectors"),
    ({"day_date": "first", "relative_day": "today"}, "conflicting_day_selectors"),
    ({"day_number": 2, "day_date": "2026-02-30"}, "day_unavailable"),
    ({"day_number": 2, "relative_day": "tomorrow"}, "day_unavailable"),
    ({"day_number": 99999, "day_date": "second"}, "day_unavailable"),
])
def test_resolve_all_supplied_day_selectors(selectors, expected):
    plan = fixture(days=days_for(2))
    first, second = (item.date for item in plan.request.days)
    # Still the first day in UTC, already the second day in Paris.
    now = datetime.combine(first, datetime.min.time(), UTC).replace(hour=23, minute=30)
    selectors = {key: {"first": first.isoformat(), "second": second.isoformat()}.get(value, value)
                 for key, value in selectors.items()}
    edit = ChangeWindow.model_validate(window("extend_day", day_number=None, at="13:15") | selectors)
    if expected == "ok":
        resolved = resolve_window(plan.request, plan.trip, edit, "Europe/Paris", now)
        assert (resolved.operation, resolved.day_number, resolved.date, resolved.time) == ("extend_day", 2, second, "13:15")
    else:
        with pytest.raises(ReplanRejected) as error:
            resolve_window(plan.request, plan.trip, edit, "Europe/Paris", now)
        assert error.value.result.reason == expected


@pytest.mark.parametrize("with_read", [False, True])
def test_authoritative_group_failure_ends_turns_and_discards_incidental_read(setup, monkeypatch, with_read):
    received = []

    async def reject(_self, _session, _context, edit):
        received.append(edit)
        return ReplanResult(tool=CHANGES, status="infeasible_constraints", planning_outcome="infeasible")

    monkeypatch.setattr(PlanningAgent, "preview_changes", reject)
    group = changes(window("extend_day", at="13:15"), {"operation": "change_pace", "pace": "relaxed"})
    steps = [action(READ)] if with_read else []
    script = Script(*steps, action(CHANGES, group, id="complete_group"))
    app, _ = setup(script)
    reply = chat(app, "Extend day two and relax the pace.").json()
    assert reply["outcome"] == "failed" and len(reply["evidence"]) == 1
    assert reply["evidence"][0]["status"] == "infeasible_constraints"
    assert len(received) == 1 and len(received[0].changes) == 2
    assert reply["trace"]["model_calls"] == 1 + with_read


def test_manifest_budget_and_distinct_gate(tmp_path, monkeypatch):
    manifest = mvp.load_manifest()
    assert manifest["reasoning"] == "low" and len(manifest["cases"]) == 6
    assert manifest["budget"]["total_attempts_max"] == 36
    monkeypatch.setattr(mvp, "CONTROL", tmp_path)
    monkeypatch.setattr(mvp, "verify_lock", lambda: "synthetic")
    with pytest.raises(FileNotFoundError):
        mvp.verify_authorization()
    with pytest.raises(ValueError):
        mvp.authorize("wrong", "synthetic")
    mvp.authorize(mvp.PHRASE, "synthetic")
    mvp.verify_authorization()
    (tmp_path / "consumed.json").touch()
    with pytest.raises(ValueError, match="consumed"):
        mvp.verify_authorization()


@pytest.mark.skipif(os.environ.get("TRAVELMIND_RUN_SUPABASE_INTEGRATION") != "1", reason="Local Supabase opt-in")
def test_mvp_six_mocked_cases(live, scenario, local_admin, planning_catalog, live_backend_env, tmp_path, monkeypatch):
    control = tmp_path / "control"
    monkeypatch.setattr(mvp, "CONTROL", control)
    monkeypatch.setattr(mvp, "verify_lock", lambda: "fixture-test")
    mvp.authorize(mvp.PHRASE, "fixture-test")
    directory = tmp_path / "mvp"
    directory.mkdir()
    sent = []

    def transport(case, dates):
        script = b4.scripted(case, None)
        def respond(request):
            payload = json.loads(request.content)
            assert payload["reasoning"] == {"effort": "low"}
            assert [t["name"] for t in payload["tools"]] == [
                READ, "search_trip_pois", CHANGES, "propose_preference_changes", "recommend_trip_pois",
                "get_trip_weather", "get_trip_knowledge",
            ]
            sent.append(request.url.path)
            if request.url.path.endswith("/input_tokens"):
                return httpx.Response(200, json={"input_tokens": 2000})
            assert payload["max_output_tokens"] == 768
            if case["id"] == "R5A-03" and len(payload["input"]) == 1:
                turn = action(READ, id="read_before_extension").turn
            else:
                turn = next(script.steps).turn
            outputs = []
            for tool in turn.calls:
                args = json.loads(tool.arguments)
                if tool.name == CHANGES:
                    edit, = args["changes"]
                    day = edit["day_number"]
                    edit["day_date"] = dates[day - 1]
                    if day == 1:
                        edit["relative_day"] = "today"
                outputs.append({"type": "function_call", "call_id": tool.id, "name": tool.name,
                                "arguments": json.dumps(args)})
            if turn.decision:
                outputs.append({"type": "message", "role": "assistant", "phase": "final_answer",
                                "content": [{"type": "output_text", "text": turn.decision.model_dump_json()}]})
            return httpx.Response(200, json={"status": "completed", "output": outputs,
                                            "usage": {"input_tokens": 1600, "output_tokens": 256,
                                                      "output_tokens_details": {"reasoning_tokens": 180}}})
        return httpx.MockTransport(respond)

    async def dispatch(settings, paths, owner, reference, snapshot, protected):
        run = mvp.make_dispatch(directory, mvp.verify_authorization(), KEY,
                                lambda case: transport(case, reference["days"]), rehearsal=True)
        summary = await run(settings, paths, owner, reference, snapshot, protected)
        records = rows(directory / "cases.jsonl")
        assert summary["completed"] == summary["passed"] == 6 and summary["automated_gate"]
        assert all(record["unchanged"] for record in records)
        by_id = {row["case_id"]: row for row in records}
        final = by_id["R5A-03"]
        assert [call["name"] for call in final["calls"]] == [READ, CHANGES]
        assert final["decisions"] == [] and final["domain_change"]["time"] == "18:30"
        assert final["observed"]["evidence"][0]["status"] == "preview_ready"
        assert by_id["B3-01"]["provider_turns"] == 1 and by_id["B3-01"]["decisions"] == []
        assert by_id["R5A-02"]["observed"]["evidence"][0]["preview"] is None
        assert by_id["B3-02"]["calls"][0]["arguments"]["changes"][0]["relative_day"] == "today"
        assert by_id["B3-02"]["normalized_window_arguments"]["changes"][0]["relative_day"] is None
        assert len(sent) == len(rows(directory / "request-attempts.jsonl")) == 16
        return summary

    b4.test_b4_fixture_cohort(live, scenario, local_admin, planning_catalog, live_backend_env, tmp_path,
                             SimpleNamespace(b4_owner_dispatch=dispatch))
