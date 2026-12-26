import asyncio
import json
import os
from types import SimpleNamespace

import httpx
import pytest

from backend.agents.contracts import ExecutionFailure, ModelDecision
from backend.agents.provider import INSTRUCTIONS
from backend.config import Settings
from evaluation.agent_stage67b4 import r2_input_count_launcher as r2
import test_local_supabase_b4_evaluation as b4
from test_agents import agent_catalog, setup
from test_local_supabase_extended_replanning import live_backend_env, planning_catalog
from test_local_supabase_itinerary import local_admin
from test_local_supabase_planning import scenario
from test_local_supabase_trips import live
from test_trips import TRIP_ID, mock_token


SYNTHETIC_KEY = "r2-mock-credential-not-an-api-key"


@pytest.fixture
def gate(tmp_path, monkeypatch):
    control = tmp_path / "test-gate"
    monkeypatch.setattr(r2, "CONTROL", control)
    lock = tmp_path / "test-lock.json"
    lock.write_text('{"test": true}', encoding="utf-8")
    monkeypatch.setattr(r2, "LOCK", lock)
    monkeypatch.setattr(r2, "diagnostic_binding", lambda: {"test": True})
    return control


def test_authorization_is_required_bound_and_exclusive(gate):
    locked = r2.verify_lock()
    with pytest.raises(FileNotFoundError):
        r2.verify_authorization()
    with pytest.raises(ValueError):
        r2.authorize("wrong phrase", locked)
    assert not gate.exists()
    r2.authorize(r2.PHRASE, locked)
    authorized = r2.verify_authorization()
    with pytest.raises(FileExistsError):
        r2.authorize(r2.PHRASE, locked)
    r2.LOCK.write_text('{"test": false}', encoding="utf-8")
    with pytest.raises(ValueError):
        r2.verify_authorization()
    r2.LOCK.write_text('{"test": true}', encoding="utf-8")
    r2.consume(gate / "run-test", authorized)
    with pytest.raises(ValueError, match="consumed"):
        r2.verify_authorization()
    # Simulate another process passing the preliminary check before the first write.
    original = r2.CONTROL / "consumed.json"
    before = original.read_bytes()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(r2, "verify_authorization", lambda: authorized)
        with pytest.raises(FileExistsError):
            r2.consume(gate / "other-run", authorized)
    assert original.read_bytes() == before


def test_closed_and_unmasked_entry_refuse_before_launch(gate, monkeypatch, capsys):
    monkeypatch.setattr(r2.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(r2.sys, "argv", ["launcher", "--live"])
    monkeypatch.setattr(r2, "launch", lambda *_: pytest.fail("Live launch must remain closed"))
    monkeypatch.setattr(r2.getpass, "getpass", lambda *_: pytest.fail("Missing authorization must precede key entry"))
    assert r2.main() == 2
    r2.authorize(r2.PHRASE, r2.verify_lock())

    def unmasked(*_):
        r2.warnings.warn(SYNTHETIC_KEY, r2.getpass.GetPassWarning)

    monkeypatch.setattr(r2.getpass, "getpass", unmasked)
    assert r2.main() == 2
    assert SYNTHETIC_KEY not in capsys.readouterr().err
    assert not (gate / "consumed.json").exists()


def test_reservation_failures_do_not_allow_dispatch(tmp_path):
    attempts = []
    budget = r2.CountBudget(tmp_path, lambda: attempts.append("guard"))
    with pytest.raises(ExecutionFailure):
        budget.reserve(generation=True)
    assert not attempts and not budget.path.exists()
    budget.reserve(generation=False)
    with pytest.raises(ExecutionFailure):
        budget.reserve(generation=False)
    assert attempts == ["guard"] and budget.api_requests == 1

    budget = r2.CountBudget(tmp_path, lambda: None)
    with pytest.raises(ExecutionFailure):
        budget.reserve(generation=False)
    assert budget.api_requests == 0 and budget.local_failure == "durable_reservation"
    assert json.loads(budget.path.read_bytes())["attempt"] == 1


@pytest.mark.parametrize(("diagnostic_ok", "fixture_exit", "expected"), [
    (True, 0, 0), (False, 0, 1), (True, 1, 1),
])
def test_launcher_status_requires_fixture_teardown_and_restores_flags(
        gate, monkeypatch, diagnostic_ok, fixture_exit, expected):
    gate.mkdir()
    monkeypatch.delenv("TRAVELMIND_RUN_SUPABASE_INTEGRATION", raising=False)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "prior")

    async def probe(*_args, **_kwargs):
        return diagnostic_ok

    def fixture_workflow(args, *, plugins):
        assert r2.FIXTURE in args and "--show-capture=no" in args
        assert os.environ["TRAVELMIND_RUN_SUPABASE_INTEGRATION"] == "1"
        assert os.environ["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] == "1"
        assert "OPENAI_API_KEY" not in os.environ
        asyncio.run(plugins[0].callback(None, None, None, None, None, None))
        return fixture_exit

    monkeypatch.setattr(r2, "run_probe", probe)
    monkeypatch.setattr(r2.httpx, "AsyncHTTPTransport", lambda **_: None)
    monkeypatch.setattr(r2.pytest, "main", fixture_workflow)
    assert r2.launch({}, SYNTHETIC_KEY) == expected
    status, = gate.glob("run-*/launcher-status.json")
    assert json.loads(status.read_bytes()) == {
        "fixture_workflow_completed": True, "fixture_cleanup_verified": fixture_exit == 0,
        "pytest_exit": fixture_exit, "launcher_exit": expected,
    }
    assert "TRAVELMIND_RUN_SUPABASE_INTEGRATION" not in os.environ
    assert os.environ["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] == "prior"


@pytest.mark.parametrize(("status", "body", "outcome"), [
    (200, {"input_tokens": 8128}, "counted"),
    (200, {"input_tokens": 8129}, "input_token_limit"),
    (400, {"error": {"code": "invalid_json_schema", "type": "invalid_request_error",
                     "message": SYNTHETIC_KEY}}, "invalid_request"),
    (None, None, "transport_failure"),
])
def test_probe_keeps_one_durable_attempt_and_only_safe_result(tmp_path, setup, monkeypatch, status, body, outcome):
    monkeypatch.setattr(r2, "create_app", lambda _settings, *, agent_provider, **_: setup(agent_provider)[0])
    calls = []
    fsynced = []
    real_fsync = r2.os.fsync

    def fsync(fd):
        real_fsync(fd)
        fsynced.append(fd)

    monkeypatch.setattr(r2.os, "fsync", fsync)

    def response(request):
        calls.append(str(request.url))
        assert len(fsynced) == 2  # Before snapshot and attempt, both durable at transport entry.
        assert json.loads((tmp_path / "attempt.json").read_bytes())["state"] == "reserved_before_transport"
        assert request.headers["Authorization"] == "Bearer " + SYNTHETIC_KEY
        if status is None:
            raise httpx.ReadTimeout(SYNTHETIC_KEY, request=request)
        return httpx.Response(status, json=body)

    async def snapshot():
        return {"fixture": "synthetic"}

    ok = asyncio.run(r2.run_probe(
        tmp_path, Settings(), {"active": f"/trips/{TRIP_ID}"}, mock_token(),
        {"days": [r2.paris_today().isoformat()]}, snapshot,
        credential=SYNTHETIC_KEY, transport=httpx.MockTransport(response), before_dispatch=lambda: None,
    ))
    assert ok == (outcome == "counted")
    assert calls == ["https://api.openai.com/v1/responses/input_tokens"]
    evidence = json.loads((tmp_path / "diagnostic.json").read_bytes())
    assert evidence["outcome"] == outcome
    assert evidence["upstream_response_confirmed"] == (status is not None)
    assert evidence["attempts"] == 1 and evidence["generation_attempts"] == 0
    assert evidence["generation_input_reservation"] == evidence["generation_output_reservation"] == 0
    assert json.loads((tmp_path / "fixture-after.json").read_bytes())["unchanged"]
    assert all(SYNTHETIC_KEY not in p.read_text(encoding="utf-8") for p in tmp_path.glob("*.json"))
    assert "OPENAI_API_KEY" not in os.environ and "TRAVELMIND_AGENT_ALLOW_LIVE" not in os.environ


def test_outside_fixture_never_reaches_transport(tmp_path):
    async def unexpected_snapshot():
        pytest.fail("Unverified origin must fail before snapshot")

    with pytest.raises(Exception, match="local"):
        asyncio.run(r2.run_probe(tmp_path, Settings(supabase_url="https://example.test"), {}, "", {},
                                 unexpected_snapshot, credential=SYNTHETIC_KEY, transport=None,
                                 before_dispatch=None))
    assert not list(tmp_path.iterdir())


@pytest.mark.skipif(os.environ.get("TRAVELMIND_RUN_SUPABASE_INTEGRATION") != "1",
                    reason="R2 local fixture requires opt-in local Docker Supabase")
def test_real_local_fixture_with_mocked_input_count(live, scenario, local_admin, planning_catalog, live_backend_env,
                                                  tmp_path):
    calls = []

    def response(request):
        calls.append(request.url.path)
        assert request.method == "POST" and request.url.host == "api.openai.com"
        payload = json.loads(request.content)
        case = r2.load_manifest()["cases"][0]
        assert set(payload) == {"model", "instructions", "input", "tools", "parallel_tool_calls", "text", "reasoning"}
        assert payload["instructions"] == INSTRUCTIONS
        assert payload["model"] == r2.CONTRACT["model"] and payload["reasoning"] == {"effort": "none"}
        assert payload["parallel_tool_calls"] is False
        assert [item["name"] for item in payload["tools"]] == [
            "get_current_itinerary", "search_trip_pois", "preview_trip_changes",
        ]
        assert all(item["type"] == "function" and item["strict"] for item in payload["tools"])
        schema = ModelDecision.model_json_schema()
        decisions = schema["properties"]["decision"]["enum"]
        decisions.remove("use_results")
        decisions.remove("clarify_destination")
        schema["properties"]["evidence"]["maxItems"] = 0
        assert payload["text"] == {"format": {"type": "json_schema", "name": "agent_decision",
                                               "strict": True, "schema": schema}}
        user, = payload["input"]
        assert user["role"] == "user"
        content = json.loads(user["content"])
        assert content["message"] == case["message"]
        assert content["trip_context"]["destination"]["status"] == "verified"
        assert all(user.token not in request.content.decode() for user in live.users)
        return httpx.Response(200, json={"input_tokens": 2048})

    async def dispatch(settings, paths, owner, reference, snapshot, protected):
        assert await r2.run_probe(tmp_path, settings, paths, owner, reference, snapshot,
                                  credential=SYNTHETIC_KEY, transport=httpx.MockTransport(response),
                                  before_dispatch=lambda: None)
        for path in tmp_path.glob("*.json"):
            evidence = path.read_text(encoding="utf-8")
            assert all(secret not in evidence for secret in (owner, SYNTHETIC_KEY, *filter(None, protected)))
        return {"automated_gate": True, "completed": 1, "attempts": 1,
                "scores": {"cohort": {"supported": {"passed": 0}, "control": {"passed": 0}}}}

    b4.test_b4_fixture_cohort(live, scenario, local_admin, planning_catalog, live_backend_env, tmp_path,
                             SimpleNamespace(b4_owner_dispatch=dispatch))
    assert calls == ["/v1/responses/input_tokens"]
