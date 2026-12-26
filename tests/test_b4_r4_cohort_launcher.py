import asyncio
import json
import os
from types import SimpleNamespace

import httpx
import pytest

from evaluation.agent_stage67b4 import r4_cohort_launcher as r4, runner
import test_local_supabase_b4_evaluation as b4
from test_agents import agent_catalog, setup
from test_local_supabase_extended_replanning import live_backend_env, planning_catalog
from test_local_supabase_itinerary import local_admin
from test_local_supabase_planning import scenario
from test_local_supabase_trips import live
from test_trips import TRIP_ID, mock_token


KEY = "r4-synthetic-credential"
SAFE_ID = "req_0123456789abcdef0123456789abcdef"


def rows(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


@pytest.fixture
def gate(tmp_path, monkeypatch):
    monkeypatch.setattr(r4, "CONTROL", tmp_path / "control")
    monkeypatch.setattr(r4, "LOCK", tmp_path / "lock.json")
    monkeypatch.setattr(r4, "cohort_binding", lambda: {"synthetic": True})
    r4.LOCK.write_text('{"synthetic": true}', encoding="utf-8")


def test_frozen_manifest_and_acceptance():
    assert r4.sha(runner.CASES) == "2f7fe55018d9a404ed2ad05b9ee0140c0ea6d4dd1599a99eae276c0ba8dea51c"
    manifest = runner.load_manifest()
    assert len(manifest["cases"]) == 22
    gate = manifest["acceptance"]
    assert (gate["supported_min"], gate["controls_min"], gate["complete"]) == (11, 10, 22)
    assert len(gate["required_operations"]) == 7


def test_r4_gate_is_bound_and_exclusive(gate, monkeypatch):
    monkeypatch.setattr(r4.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(r4.sys, "argv", ["r4", "--live"])
    monkeypatch.setattr(r4.getpass, "getpass", lambda *_: pytest.fail("Gate must refuse before reading a key."))
    assert r4.main() == 2
    lock_hash = r4.verify_lock()
    with pytest.raises(ValueError):
        r4.authorize("different phrase", lock_hash)
    r4.authorize(r4.PHRASE, lock_hash)
    with pytest.raises(FileExistsError):
        r4.authorize(r4.PHRASE, lock_hash)
    r4.LOCK.write_text('{"synthetic": false}', encoding="utf-8")
    with pytest.raises(ValueError):
        r4.verify_authorization()
    r4.LOCK.write_text('{"synthetic": true}', encoding="utf-8")
    r4.verify_authorization()
    r4.write_once(r4.CONTROL / "consumed.json", {"synthetic": "consumed"})
    with pytest.raises(ValueError, match="consumed"):
        r4.verify_authorization()
    assert r4.main() == 2


@pytest.mark.parametrize(("gate_passed", "teardown_passed", "pytest_exit", "expected"), [
    (True, True, 0, 0), (False, True, 1, 1), (True, False, 1, 1),
])
def test_launcher_status_preserves_gate_and_teardown(gate, monkeypatch, gate_passed, teardown_passed,
                                                    pytest_exit, expected):
    r4.CONTROL.mkdir()
    monkeypatch.delenv("TRAVELMIND_RUN_SUPABASE_INTEGRATION", raising=False)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "prior")

    async def dispatch():
        return {"automated_gate": gate_passed, "completed": 22}

    def fixture(args, *, plugins):
        assert "--show-capture=no" in args
        assert os.environ["TRAVELMIND_RUN_SUPABASE_INTEGRATION"] == "1"
        assert "OPENAI_API_KEY" not in os.environ
        asyncio.run(plugins[0].callback())
        plugins[0].pytest_runtest_logreport(SimpleNamespace(when="teardown", passed=teardown_passed))
        return pytest_exit

    monkeypatch.setattr(r4, "make_dispatch", lambda *_: dispatch)
    monkeypatch.setattr(r4.pytest, "main", fixture)
    assert r4.launch({}, KEY) == expected
    path, = r4.CONTROL.glob("run-*/launcher-status.jsonl")
    assert rows(path) == [{"pytest_exit": pytest_exit, "launcher_exit": expected,
                           "fixture_cleanup_verified": teardown_passed, "automated_gate": gate_passed,
                           "cohort_completed": 22}]
    assert "TRAVELMIND_RUN_SUPABASE_INTEGRATION" not in os.environ
    assert os.environ["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] == "prior"


@pytest.mark.parametrize(("point", "failure", "category"), [
    ("input_count", "http", "invalid_request"),
    ("input_count", "timeout", "transport_failure"),
    ("input_count", "limit", "input_token_limit"),
    ("generation", "http", "provider_failure"),
    ("generation", "connection", "transport_failure"),
    ("generation", "malformed", "response_parsing_failure"),
    ("generation", "hidden_legacy_tool", "response_parsing_failure"),
    ("generation", "unavailable_evidence", "response_parsing_failure"),
    ("generation", "authorization", "authorization_or_fixture_rejection"),
    ("generation", "budget", "accounting_rejection"),
])
def test_observability_failure_stops_real_runner(gate, tmp_path, monkeypatch, setup, point, failure, category):
    r4.authorize(r4.PHRASE, r4.verify_lock())
    authorized = r4.verify_authorization()
    sent = []
    monkeypatch.setattr(runner, "create_app", lambda _settings, agent_provider, **_: setup(agent_provider)[0])

    def transport(request):
        sent.append(request.url.path)
        attempts = rows(tmp_path / "request-attempts.jsonl")
        assert attempts[-1]["attempt"] == len(sent)
        assert request.headers["authorization"] == "Bearer " + KEY
        if request.url.path.endswith("input_tokens"):
            if point == "generation":
                if failure == "authorization":
                    r4.LOCK.write_text('{"synthetic": false}', encoding="utf-8")
                return httpx.Response(200, json={"input_tokens": 1620})
            if failure == "limit":
                return httpx.Response(200, json={"input_tokens": 8129})
            if failure == "timeout":
                raise httpx.ReadTimeout(KEY, request=request)
        if failure == "connection":
            raise httpx.ConnectError(KEY, request=request)
        if failure == "malformed":
            return httpx.Response(200, json={"status": "completed", "usage": {"input_tokens": 120, "output_tokens": 10},
                                             "output": [{"type": "unexpected", "text": KEY}]})
        if failure in ("hidden_legacy_tool", "unavailable_evidence"):
            output = ({"type": "function_call", "call_id": "legacy", "name": "preview_trip_replan",
                       "arguments": '{"operation":"shorten_day","day_number":2,"day_date":null,"end_time":"19:30"}'}
                      if failure == "hidden_legacy_tool" else
                      {"type": "message", "role": "assistant", "phase": "final_answer",
                       "content": [{"type": "output_text", "text": '{"decision":"use_results","evidence":[1]}'}]})
            return httpx.Response(200, json={"status": "completed", "usage": {"input_tokens": 120, "output_tokens": 10},
                                             "output": [output]})
        return httpx.Response(400 if point == "input_count" else 503, headers={"x-request-id": SAFE_ID},
                              json={"error": {"code": "invalid_json_schema", "type": "invalid_request_error",
                                              "message": KEY, "param": "private prompt"}})

    if failure == "budget":
        reserve = runner.Ledger.reserve

        def reserve_only_count(self, case_id, generation):
            if generation:
                raise OSError(KEY)
            reserve(self, case_id, generation)

        monkeypatch.setattr(runner.Ledger, "reserve", reserve_only_count)

    async def snapshot():
        return {"fixture": "synthetic"}

    dispatch = r4.make_dispatch(tmp_path, authorized, KEY, lambda _: httpx.MockTransport(transport))
    summary = asyncio.run(dispatch(r4.Settings(), {"active": f"/trips/{TRIP_ID}"}, mock_token(),
                                   {"days": [runner.paris_today().isoformat()]}, snapshot, ()))
    assert summary["completed"] == 1 and len(summary["unexecuted"]) == 21
    assert summary["stopped"] == "provider_or_accounting_stop" and not summary["automated_gate"]
    expected_total = 1 if point == "input_count" or failure in ("authorization", "budget") else 2
    assert sent == ["/v1/responses/input_tokens", "/v1/responses"][:expected_total]
    assert len(rows(tmp_path / "request-attempts.jsonl")) == expected_total
    result = rows(tmp_path / "provider-events.jsonl")[-1]
    assert result["category"] == category and result["stage"] == point
    assert result["upstream_response_confirmed"] == (failure in (
        "http", "malformed", "limit", "hidden_legacy_tool", "unavailable_evidence",
    ))
    if failure == "http":
        assert result["provider_request_id"] == SAFE_ID and result["provider_error_code"] == "invalid_json_schema"
    if failure == "malformed":
        assert result["parse_stage"] == "output_item"
    if failure in ("hidden_legacy_tool", "unavailable_evidence"):
        assert result["parse_stage"] == ("tool_continuation" if failure == "hidden_legacy_tool" else "evidence_selection")
        case, = rows(tmp_path / "cases.jsonl")
        assert case["observed"]["trace"]["tool_calls"] == 0
    if failure in ("connection", "timeout"):
        assert result["transport_category"] == ("connection_error" if failure == "connection" else "timeout")
    if failure in ("authorization", "budget"):
        assert not result["attempt_recorded"] and "attempt" not in result
    assert all(KEY not in path.read_text(encoding="utf-8") for path in tmp_path.glob("*.jsonl"))
    assert "OPENAI_API_KEY" not in os.environ and "TRAVELMIND_AGENT_ALLOW_LIVE" not in os.environ


def scripted_transport(case, request_paths):
    steps = b4.scripted(case, None).steps

    def respond(request):
        payload = json.loads(request.content)
        request_paths.append((case["id"], request.url.path))
        assert request.method == "POST" and request.url.host == "api.openai.com"
        assert payload["model"] == "gpt-5.4-mini-2026-03-17" and payload["reasoning"] == {"effort": "none"}
        if request.url.path.endswith("input_tokens"):
            return httpx.Response(200, json={"input_tokens": 1620})
        turn = next(steps).turn
        if turn.calls:
            assert len(payload["input"]) == 1
            output = [{"type": "function_call", "call_id": c.id, "name": c.name, "arguments": c.arguments}
                      for c in turn.calls]
        else:
            if turn.decision.decision == "use_results":
                evidence = payload["input"][-1]
                assert evidence["type"] == "function_call_output"
                assert json.loads(evidence["output"])["evidence_number"] == 1
            output = [{"type": "message", "role": "assistant", "phase": "final_answer",
                       "content": [{"type": "output_text", "text": turn.decision.model_dump_json()}]}]
        return httpx.Response(200, json={"status": "completed", "usage": {"input_tokens": 120, "output_tokens": 10},
                                         "output": output})

    return httpx.MockTransport(respond)


@pytest.mark.skipif(os.environ.get("TRAVELMIND_RUN_SUPABASE_INTEGRATION") != "1",
                    reason="R4 mock transport rehearsal requires opt-in local Docker Supabase")
def test_local_mocked_cohort(gate, live, scenario, local_admin, planning_catalog, live_backend_env, tmp_path):
    r4.authorize(r4.PHRASE, r4.verify_lock())
    directory = tmp_path / "run-offline"
    directory.mkdir()
    sent = []
    dispatch = r4.make_dispatch(directory, r4.verify_authorization(), KEY, lambda case: scripted_transport(case, sent))
    b4.test_b4_fixture_cohort(live, scenario, local_admin, planning_catalog, live_backend_env, tmp_path,
                             SimpleNamespace(b4_owner_dispatch=dispatch))
    summary, = rows(directory / "summary.jsonl")
    cases = rows(directory / "cases.jsonl")
    attempts = rows(directory / "request-attempts.jsonl")
    events = rows(directory / "provider-events.jsonl")
    assert summary["completed"] == 22 and summary["automated_gate"] and summary["owner_review_required"]
    assert summary["critical_failures"] == [] and all(case["unchanged"] for case in cases)
    assert len(sent) == len(attempts) == len(events)
    assert [e["attempt"] for e in events] == [a["attempt"] for a in attempts]
    assert {event["category"] for event in events} == {"count_accepted", "generation_accepted"}
    assert all(event["upstream_response_confirmed"] and event["http_status"] == 200 for event in events)
    assert not any(case_id == "B3-18" for case_id, _ in sent)
    assert all(KEY not in path.read_text(encoding="utf-8") for path in directory.glob("*.jsonl"))
