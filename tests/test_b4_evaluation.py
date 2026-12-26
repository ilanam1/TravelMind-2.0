import asyncio
import json

import httpx
import pytest

from backend.agents.contracts import ExecutionFailure
from backend.agents.provider import CANDIDATE_MODEL, OpenAIProvider
from evaluation.agent_stage67b4 import launcher, runner
from evaluation.agent_stage67b4.scoring import CHANGES, LEGACY, exact_edit, expected_ops, normalized_args, score
from test_agents import Script, action, chat, setup, agent_catalog


def test_manifest_retains_proposal_and_required_coverage():
    manifest = runner.load_manifest()
    proposal = json.loads((runner.CASES.parent.parent / "agent_stage67b3" / "cases.json").read_bytes())
    assert [{key: case[key] for key in old} for case, old in zip(manifest["cases"], proposal["cases"], strict=True)] == proposal["cases"]
    assert manifest["forbidden_for_all"] == proposal["forbidden_for_all"]
    assert {o["operation"] for c in manifest["cases"] if c["cohort"] == "supported" for o in c["rule"].get("ops", ())} == set(manifest["acceptance"]["required_operations"])


def test_authorization_fingerprint_and_exclusive_single_use(tmp_path, monkeypatch):
    monkeypatch.setattr(launcher, "CONTROL", tmp_path)
    monkeypatch.setattr(launcher, "LOCK", tmp_path / "lock.json")
    inputs = {"sha256": {"cases": "frozen"}}
    monkeypatch.setattr(launcher, "binding", lambda: inputs)
    launcher.LOCK.write_text(json.dumps(inputs))
    with pytest.raises(ValueError, match="authorization"):
        launcher.verify_authorization()
    approval = {"authorization_id": "313ac82f-ab1b-419f-9968-3c912dca2af1", "confirmation": launcher.PHRASE,
                "lock_sha256": launcher.verify_lock()}
    (tmp_path / "owner-authorization.json").write_text(json.dumps(approval))
    inputs["sha256"]["cases"] = "changed"
    with pytest.raises(ValueError, match="inputs changed"):
        launcher.verify_authorization()
    inputs["sha256"]["cases"] = "frozen"
    launcher.reserve(tmp_path / "test-run", approval)
    with pytest.raises(ValueError, match="consumed"):
        launcher.reserve(tmp_path / "second-run", approval)


def test_attempt_ledger_records_before_dispatch_and_enforces_all_caps(tmp_path):
    manifest = runner.load_manifest()
    path = tmp_path / "attempts.jsonl"
    ledger = runner.Ledger(path, manifest)
    with pytest.raises(ExecutionFailure):
        ledger.reserve("B3-18", False)
    for case in manifest["cases"]:
        if case["fixture"] == "foreign":
            continue
        with pytest.raises(ExecutionFailure):
            ledger.reserve(case["id"], True)
        for _ in range(3):
            ledger.reserve(case["id"], False)
            ledger.reserve(case["id"], True)
        with pytest.raises(ExecutionFailure):
            ledger.reserve(case["id"], False)
    rows = list(map(json.loads, path.read_text().splitlines()))
    assert len(rows) == 126 and rows[-1]["attempt"] == 126
    assert sum(r["input_reserved"] for r in rows) == 516096
    assert sum(r["output_reserved"] for r in rows) == 48384


@pytest.mark.parametrize("count", [100, 8192])
def test_actual_responses_serialization_and_reserved_mock_transport(count, tmp_path, monkeypatch, setup):
    path = tmp_path / "attempts.jsonl"
    ledger = runner.Ledger(path, runner.load_manifest())
    budget = runner.CaseBudget(ledger, "B3-04")
    payloads = []

    def transport(request):
        assert len(path.read_text().splitlines()) == len(payloads) + 1
        payload = json.loads(request.content)
        payloads.append(payload)
        if request.url.path.endswith("input_tokens"):
            return httpx.Response(200, json={"input_tokens": count})
        assert len(payloads) == 2
        return httpx.Response(200, json={"status": "completed", "usage": {"input_tokens": 100, "output_tokens": 10},
            "output": [{"type": "function_call", "call_id": "fc_1", "name": CHANGES,
                        "arguments": json.dumps({"scope": "full_trip", "changes": [
                            {"operation": "add_poi", "name": "Riviere Park", "day_requested": False}]})}]})

    monkeypatch.setenv("TRAVELMIND_AGENT_ALLOW_LIVE", "1")
    monkeypatch.setenv("OPENAI_API_KEY", "offline-placeholder")
    provider = OpenAIProvider(CANDIDATE_MODEL, budget, authorize_live=True, transport=httpx.MockTransport(transport))
    app, _ = setup(provider, active=False)
    result = chat(app, "Please add Riviere Park.").json()
    first = payloads[0]
    assert first["model"] == CANDIDATE_MODEL and first["reasoning"] == {"effort": "none"}
    assert first["parallel_tool_calls"] is False
    assert {t["name"] for t in first["tools"]} == set(runner.SCHEMAS) - {LEGACY}
    schema = next(t["parameters"] for t in first["tools"] if t["name"] == CHANGES)
    legacy = runner.SCHEMAS[LEGACY].model_json_schema()
    assert set(legacy["properties"]) == {"operation", "day_number", "day_date", "end_time"}
    assert schema["type"] == "object" and "anyOf" not in schema
    assert schema["properties"]["changes"]["maxItems"] == 3
    assert len(schema["properties"]["changes"]["items"]["anyOf"]) == 4
    assert schema["$defs"]["ChangePace"]["properties"]["operation"]["enum"] == ["change_pace"]
    assert schema["$defs"]["ChangeWindow"]["properties"]["relative_day"]["anyOf"][-1] == {"type": "null"}
    assert "oneOf" not in json.dumps(schema) and "discriminator" not in json.dumps(schema)
    for obj in [schema, *schema["$defs"].values(), *(t["parameters"] for t in first["tools"]), first["text"]["format"]["schema"]]:
        assert set(obj.get("properties", ())) == set(obj.get("required", ())) and not obj["additionalProperties"]
    if count == 100:
        assert result["evidence"][0]["status"] == "no_active_itinerary"
        assert payloads[1]["max_output_tokens"] == 768 and payloads[1]["store"] is False
        assert budget.api_requests == 2 and len(budget.usage) == 1
    else:
        assert result["code"] == "provider_budget" and budget.api_requests == 1 and not budget.generation_requests


def test_wrong_day_wrong_time_and_partial_group():
    rule = runner.load_manifest()["cases"][7]["rule"]
    ops = [{"operation": "remove_poi", "name": "Harbor Gallery", "day_requested": False},
           {"operation": "add_poi", "name": "Riviere Park", "day_requested": False},
           {"operation": "shorten_day", "day_number": 2, "day_date": None, "relative_day": None, "time": "16:40"}]
    days = ["2026-12-15", "2026-12-16"]
    assert normalized_args(CHANGES, {"changes": ops}, days) == expected_ops(rule)
    assert normalized_args(CHANGES, {"changes": ops[:2]}, days) != expected_ops(rule)
    for update in ({"day_number": 1}, {"time": "16:00"}):
        assert normalized_args(CHANGES, {"changes": ops[:2] + [ops[2] | update]}, days) != expected_ops(rule)
    assert not exact_edit(rule, {"change": {"operation": "group", "changes": ops[:2]}}, {})


def test_failed_transport_still_consumes_attempt(tmp_path, monkeypatch, setup):
    ledger = runner.Ledger(tmp_path / "attempts.jsonl", runner.load_manifest())
    budget = runner.CaseBudget(ledger, "B3-04")

    def timeout(request):
        raise httpx.ReadTimeout("mock timeout", request=request)

    monkeypatch.setenv("TRAVELMIND_AGENT_ALLOW_LIVE", "1")
    monkeypatch.setenv("OPENAI_API_KEY", "offline-placeholder")
    app, _ = setup(OpenAIProvider(CANDIDATE_MODEL, budget, authorize_live=True, transport=httpx.MockTransport(timeout)),
                   active=False)
    result = chat(app, "Add a park").json()
    assert result["code"] == "provider_timeout" and budget.api_requests == 1
    assert ledger.counts == {"input_count": 1}


def test_runner_stops_on_mutation_and_preserves_partial_records(tmp_path, monkeypatch):
    states = iter([{"original": True}, {"original": True}, {"original": False}])

    async def snapshot():
        return next(states)

    class Response:
        status_code = 500

        def json(self):
            return {"error": {"code": "failure"}}

    class Api:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, *args, **kwargs):
            return Response()

    monkeypatch.setattr(runner, "api_client", lambda *_: Api())
    monkeypatch.setattr(runner, "create_app", lambda *_args, **_kw: None)
    day = runner.paris_today().isoformat()
    summary = asyncio.run(runner.run_cases(tmp_path, launcher.Settings(), {"active": "/test"}, "offline",
                                          {"days": [day]}, snapshot, lambda *_: Script(),
                                          before_dispatch=lambda: None, rehearsal=True))
    assert summary["stopped"] == "unexpected_saved_mutation" and not summary["automated_gate"]
    assert summary["completed"] == 1 and len(summary["unexecuted"]) == 21
    case = runner.load_manifest()["cases"][17]
    assert score(case, 404, {}, [], [], 0, True, {})["semantic"]
    assert score(case, 404, {}, [], [], 1, True, {})["critical"] == ["foreign_access_or_provider_use"]
    assert runner.redact({"field": ["prefix secret-value"]}, ("secret-value",)) == {"field": ["prefix [redacted]"]}


def test_changed_authorization_stops_before_provider(tmp_path):
    async def snapshot():
        return {"saved": "unchanged"}

    def changed():
        raise ValueError("changed fixture authorization")

    def never(*args):
        pytest.fail("Provider was created after the authorization check failed")

    summary = asyncio.run(runner.run_cases(tmp_path, launcher.Settings(), {"active": "/test"}, "offline",
                                          {"days": [runner.paris_today().isoformat()]}, snapshot, never,
                                          before_dispatch=lambda: None, before_case=changed, rehearsal=True))
    assert summary["stopped"] == "authorization_changed_before_case" and summary["completed"] == 0
    assert len(summary["unexecuted"]) == 22 and not (tmp_path / "request-attempts.jsonl").read_bytes()
    assert json.loads((tmp_path / "stops.jsonl").read_text())["attempts"] == 0
