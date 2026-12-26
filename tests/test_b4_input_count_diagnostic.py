import asyncio
import json

import httpx
import pytest

from backend.agents.contracts import ExecutionFailure
from backend.agents.provider import CANDIDATE_MODEL, LiveBudget
from evaluation.agent_stage67b4 import runner
from evaluation.agent_stage67b4.input_count_diagnostic import InputCountComplete, InputCountDiagnostic
from test_agents import Script, agent_catalog, chat, final_decision, setup
from test_trips import TRIP_ID, mock_token

SYNTHETIC_KEY = "mock-credential-not-a-real-key"
SAFE_ID = "req_0123456789abcdef0123456789abcdef"


@pytest.fixture
def first_request(setup, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", SYNTHETIC_KEY)
    monkeypatch.setenv("TRAVELMIND_AGENT_ALLOW_LIVE", "1")
    script = Script(final_decision("unsupported"))
    app, _ = setup(script)
    chat(app, runner.load_manifest()["cases"][0]["message"])
    return script.requests[0]


@pytest.mark.parametrize(("status", "kind", "code", "category"), [
    (400, "invalid_request_error", "invalid_json_schema", "invalid_request"),
    (401, "authentication_error", "invalid_api_key", "authentication"),
    (403, "permission_error", "permission_denied", "permission"),
    (404, "not_found_error", "model_not_found", "not_found"),
    (429, "rate_limit_error", "insufficient_quota", "rate_or_quota"),
    (429, "rate_limit_error", "rate_limit_exceeded", "rate_or_quota"),
    (503, "server_error", "server_error", "provider_failure"),
])
def test_http_rejections_preserve_bounded_classes_only(first_request, status, kind, code, category):
    def respond(req):
        assert req.url.path == "/v1/responses/input_tokens"
        return httpx.Response(status, headers={"x-request-id": SAFE_ID}, json={"error": {
            "type": kind, "code": code, "message": f"private prompt {SYNTHETIC_KEY}", "param": "Bearer fake"}})

    budget = LiveBudget(1)
    provider = InputCountDiagnostic(budget, httpx.MockTransport(respond), authorize_live=True)
    with pytest.raises(ExecutionFailure, match="provider_unavailable"):
        asyncio.run(provider.respond(first_request))
    assert budget.api_requests == 1 and budget.generation_requests == 0
    assert provider.diagnostic == {"endpoint": "responses/input_tokens", "stage": "input_count", "http_status": status,
                                   "attempt_recorded": True, "provider_request_id": SAFE_ID,
                                   "provider_error_type": kind, "provider_error_code": code,
                                   "application_code": "provider_unavailable", "category": category}
    assert SYNTHETIC_KEY not in json.dumps(provider.diagnostic)


@pytest.mark.parametrize("oversized", [False, True])
def test_unknown_metadata_and_unbounded_error_body_are_discarded(first_request, oversized):
    def respond(req):
        return httpx.Response(400, headers={"x-request-id": f"req_{SYNTHETIC_KEY}"}, json={"error": {
            "type": SYNTHETIC_KEY, "code": SYNTHETIC_KEY, "message": SYNTHETIC_KEY * (500 if oversized else 1)}})

    provider = InputCountDiagnostic(LiveBudget(1), httpx.MockTransport(respond), authorize_live=True)
    with pytest.raises(ExecutionFailure):
        asyncio.run(provider.respond(first_request))
    assert "provider_request_id" not in provider.diagnostic
    assert provider.diagnostic.get("provider_error_type") is None and provider.diagnostic.get("provider_error_code") is None
    assert SYNTHETIC_KEY not in json.dumps(provider.diagnostic)


@pytest.mark.parametrize(("exception", "category", "code"), [
    (httpx.ConnectError, "connection_error", "provider_unavailable"),
    (httpx.ReadTimeout, "timeout", "provider_timeout"),
])
def test_transport_exception_is_classified_after_counting_the_attempt(first_request, exception, category, code):
    def respond(req):
        raise exception(SYNTHETIC_KEY, request=req)

    budget = LiveBudget(1)
    provider = InputCountDiagnostic(budget, httpx.MockTransport(respond), authorize_live=True)
    with pytest.raises(ExecutionFailure, match=code):
        asyncio.run(provider.respond(first_request))
    assert budget.api_requests == 1 and budget.generation_requests == 0
    assert provider.diagnostic["http_status"] is None and provider.diagnostic["transport_category"] == category
    assert SYNTHETIC_KEY not in json.dumps(provider.diagnostic)


@pytest.mark.parametrize(("raw", "code", "category"), [
    (b"not JSON", "invalid_model_output", "response_parsing_failure"),
    (b"[]", "invalid_model_output", "response_parsing_failure"),
    (b'{"input_tokens":"9"}', "provider_budget", "response_parsing_failure"),
    (b'{}', "provider_budget", "response_parsing_failure"),
    (b'{"input_tokens":8192}', "provider_budget", "input_token_limit"),
])
def test_invalid_or_over_limit_count_never_generates(first_request, raw, code, category):
    budget = LiveBudget(1)
    provider = InputCountDiagnostic(budget, httpx.MockTransport(lambda _: httpx.Response(200, content=raw)),
                                    authorize_live=True)
    with pytest.raises(ExecutionFailure, match=code):
        asyncio.run(provider.respond(first_request))
    assert budget.api_requests == 1 and budget.generation_requests == 0
    assert provider.diagnostic["category"] == category


def test_success_captures_current_wire_shape_and_disallows_second_attempt(first_request):
    requests = []

    def respond(req):
        requests.append((req.url.path, json.loads(req.content)))
        return httpx.Response(200, json={"object": "response.input_tokens", "input_tokens": 2048})

    budget = LiveBudget(1)
    provider = InputCountDiagnostic(budget, httpx.MockTransport(respond), authorize_live=True)
    with pytest.raises(InputCountComplete):
        asyncio.run(provider.respond(first_request))
    with pytest.raises(ExecutionFailure, match="provider_budget"):
        asyncio.run(provider.respond(first_request))
    (endpoint, payload), = requests
    assert endpoint == "/v1/responses/input_tokens"
    assert set(payload) == {"model", "instructions", "input", "tools", "parallel_tool_calls", "text", "reasoning"}
    assert payload["model"] == CANDIDATE_MODEL and payload["reasoning"] == {"effort": "none"}
    assert payload["parallel_tool_calls"] is False
    assert [item["name"] for item in payload["tools"]] == ["get_current_itinerary", "search_trip_pois",
                                                            "preview_trip_changes"]
    assert provider.diagnostic["category"] == "counted" and provider.diagnostic["input_tokens"] == 2048
    assert budget.api_requests == 1 and budget.generation_requests == 0


def test_accounting_rejection_does_not_touch_transport(first_request):
    def unexpected(_):
        pytest.fail("Accounting rejection must precede transport")

    budget = LiveBudget(0)
    provider = InputCountDiagnostic(budget, httpx.MockTransport(unexpected), authorize_live=True)
    with pytest.raises(ExecutionFailure, match="provider_budget"):
        asyncio.run(provider.respond(first_request))
    assert provider.diagnostic["category"] == "accounting_rejection"
    assert provider.diagnostic["attempt_recorded"] is False and budget.api_requests == 0


def test_real_orchestrator_and_b4_runner_keep_critical_stop(first_request, tmp_path, setup, monkeypatch):
    diagnostics = []

    def respond(req):
        assert req.url.path == "/v1/responses/input_tokens"
        return httpx.Response(429, json={"error": {"code": "insufficient_quota"}})

    def make_provider(_case, budget):
        provider = InputCountDiagnostic(budget, httpx.MockTransport(respond), authorize_live=True)
        diagnostics.append(provider)
        return provider

    monkeypatch.setattr(runner, "create_app", lambda _settings, agent_provider, **_: setup(agent_provider)[0])

    async def snapshot():
        return {"synthetic": "unchanged"}

    from backend.config import Settings
    summary = asyncio.run(runner.run_cases(tmp_path, Settings(), {"active": f"/trips/{TRIP_ID}"}, mock_token(),
                                          {"days": [runner.paris_today().isoformat()]}, snapshot, make_provider,
                                          before_dispatch=lambda: None, rehearsal=True))
    provider, = diagnostics
    assert summary["completed"] == 1 and len(summary["unexecuted"]) == 21
    assert summary["stopped"] == "provider_or_accounting_stop" and summary["attempts"] == {"input_count": 1}
    assert provider.diagnostic["provider_error_code"] == "insufficient_quota"
