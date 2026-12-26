"""Stage 6.22: provider retry (B3), agent tracing (B2), itinerary overview (B1), indoor/outdoor classification (C3).

Unit tests and mocked-provider integration tests only: no network, no paid call, no real model. They prove the server-side
guarantees; they do not measure the quality of a real model (see STAGE_6_22_MANUAL_ACCEPTANCE.md).
"""

import asyncio
import json
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from time import monotonic
from types import SimpleNamespace
from uuid import UUID, uuid4

import httpx
import pytest

from backend.agents import planning_agent
from backend.agents import tracing
from backend.agents.context_contracts import WEATHER_TOOL
from backend.agents.contracts import ExecutionFailure, ModelDecision, Usage
from backend.agents.conversations import SAFE_METADATA, WRITE_METADATA, safe_metadata
from backend.agents.itinerary_overview import build_overview, overview_view
from backend.agents.orchestrator import Orchestrator, compact_tools, evidence_view
from backend.agents.provider import (
    CANDIDATE_MODEL, LiveBudget, ModelRequest, ModelResponse, OpenAIProvider, ProviderTurn, actual_usd, provider_deadline,
    worst_case_usd,
)
from backend.agents.setting import setting_hint
from backend.attraction_setting import classify_setting
from test_agents import READ, Script, action, agent_catalog, chat, setup  # noqa: F401
from test_stage_617_assistant import Conversational, FakeStore, many
from test_stage_619_assistant import EDIT, PREVIEW, failed_result, ready_result
from test_trips import OWNER, mock_token
from test_weather_and_knowledge import weather_args


# ======================================================================================================================
# B3 - controlled provider retry
# ======================================================================================================================

OK_BODY = json.dumps({"decision": "use_results", "evidence": [], "message": "Here is your day.", "language": "en",
                      "knowledge_basis": "none", "proposal_claim": "none"})
OK = httpx.Response(200, json={"status": "completed", "output": [{"type": "message", "role": "assistant",
                                                                  "phase": "final_answer",
                                                                  "content": [{"type": "output_text", "text": OK_BODY}]}],
                                "usage": {"input_tokens": 900, "output_tokens": 20}})
USAGE = Usage(input_tokens=900, output_tokens=20)
WORST = worst_case_usd(CANDIDATE_MODEL, 900, 2400)
ACTUAL = actual_usd(CANDIDATE_MODEL, USAGE)


def resp(status, **headers):
    return httpx.Response(status, json={"error": {"message": "x"}}, headers=headers)


def make(monkeypatch, generations, counts=None, *, budget=None, conversational=True):
    """Provider over a scripted transport. Each list item is an httpx.Response or an exception to raise."""
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-transport-only")
    monkeypatch.setenv("TRAVELMIND_AGENT_ALLOW_LIVE", "1")
    paths, delays = [], []
    gen_steps, count_steps = iter(generations), iter(counts or [httpx.Response(200, json={"input_tokens": 900})] * 3)

    def handle(request):
        paths.append(request.url.path.rsplit("/v1", 1)[-1])
        step = next(count_steps if request.url.path.endswith("/input_tokens") else gen_steps)
        if isinstance(step, Exception):
            raise step
        return step

    provider = OpenAIProvider(CANDIDATE_MODEL, budget or LiveBudget(10), authorize_live=True, reasoning="low",
                              conversational=conversational)
    provider.transport = httpx.MockTransport(handle)
    provider.jitter = lambda: 0.0

    async def sleep(delay):
        delays.append(delay)

    provider.sleep = sleep
    return provider, paths, delays


def run(provider):
    return asyncio.run(provider.respond(ModelRequest("show day two", {"reply_language": "en"}, [], (), (), True, "en")))


def test_a_transient_503_is_retried_once_and_every_attempt_is_accounted(monkeypatch):
    provider, paths, delays = make(monkeypatch, [resp(503), OK])
    reply = run(provider)
    assert reply.turn.decision.message == "Here is your day."
    assert paths == ["/responses/input_tokens", "/responses", "/responses"]
    assert provider.budget.api_requests == 3 and provider.budget.generation_requests == 2
    assert provider.retry_log == [{"endpoint": "responses", "attempt": 1, "reason": "http_503", "status": 503,
                                   "retried": True, "delay_ms": 500}] and delays == [0.5]
    # a 5xx may have been processed: its reservation stays held and the retry reserves its own (conservative)
    assert provider.budget.spent_usd == pytest.approx(WORST + ACTUAL)


def test_429_honours_retry_after_and_releases_the_reservation_of_the_unprocessed_request(monkeypatch):
    provider, paths, delays = make(monkeypatch, [resp(429, **{"Retry-After": "2"}), OK])
    run(provider)
    assert delays == [2.0] and paths.count("/responses") == 2
    assert provider.retry_log[0]["status"] == 429 and provider.retry_log[0]["retried"] is True
    assert provider.budget.spent_usd == pytest.approx(ACTUAL)  # the 429 never started a generation


def test_retry_is_attempted_only_once_then_the_failure_is_reported(monkeypatch):
    provider, paths, _ = make(monkeypatch, [resp(503), resp(503), OK])
    with pytest.raises(ExecutionFailure) as failure:
        run(provider)
    assert failure.value.code == "provider_unavailable"
    assert paths == ["/responses/input_tokens", "/responses", "/responses"]
    assert [entry["retried"] for entry in provider.retry_log] == [True, False]
    assert provider.retry_log[1]["not_retried"] == "retries_exhausted"


@pytest.mark.parametrize("status", [400, 401, 403, 404, 422])
def test_authentication_authorization_and_invalid_requests_are_never_retried(monkeypatch, status):
    provider, paths, delays = make(monkeypatch, [resp(status), OK])
    with pytest.raises(ExecutionFailure) as failure:
        run(provider)
    assert failure.value.code == "provider_unavailable" and paths.count("/responses") == 1 and delays == []
    assert provider.retry_log[0]["not_retried"] == "not_retryable"


def test_no_retry_when_the_request_allowance_is_used_up(monkeypatch):
    provider, paths, _ = make(monkeypatch, [resp(503), OK], budget=LiveBudget(2))
    with pytest.raises(ExecutionFailure):
        run(provider)
    assert paths.count("/responses") == 1 and provider.retry_log[0]["not_retried"] == "request_budget"
    assert provider.budget.api_requests == 2 and not provider.budget.stopped


def test_no_retry_when_the_spending_cap_cannot_hold_a_second_reservation(monkeypatch):
    provider, paths, _ = make(monkeypatch, [resp(503), OK], budget=LiveBudget(10, max_usd=0.02))
    with pytest.raises(ExecutionFailure):
        run(provider)
    assert paths.count("/responses") == 1 and provider.retry_log[0]["not_retried"] == "cost_budget"
    assert provider.budget.spent_usd <= 0.02


def test_the_cap_still_allows_a_retry_after_a_released_429(monkeypatch):
    provider, paths, _ = make(monkeypatch, [resp(429), OK], budget=LiveBudget(10, max_usd=0.02))
    run(provider)
    assert paths.count("/responses") == 2 and provider.budget.spent_usd <= 0.02


def test_a_timeout_during_generation_is_ambiguous_and_never_retried(monkeypatch):
    provider, paths, delays = make(monkeypatch, [httpx.ReadTimeout("slow"), OK])
    with pytest.raises(ExecutionFailure) as failure:
        run(provider)
    assert failure.value.code == "provider_timeout" and paths.count("/responses") == 1 and delays == []
    assert provider.retry_log[0]["not_retried"] == "not_retryable"
    assert provider.budget.spent_usd == pytest.approx(WORST)  # the possibly running generation stays reserved


def test_the_free_token_count_may_be_retried_after_a_timeout(monkeypatch):
    provider, paths, _ = make(monkeypatch, [OK], counts=[httpx.ReadTimeout("slow"), httpx.Response(200, json={"input_tokens": 900})])
    run(provider)
    assert paths == ["/responses/input_tokens", "/responses/input_tokens", "/responses"]


def test_a_connection_failure_never_reached_the_provider_so_it_is_retried_and_released(monkeypatch):
    provider, paths, _ = make(monkeypatch, [httpx.ConnectError("refused"), OK])
    run(provider)
    assert paths.count("/responses") == 2 and provider.retry_log[0]["reason"] == "connect_error"
    assert provider.budget.spent_usd == pytest.approx(ACTUAL)


def test_a_retry_after_longer_than_the_allowed_wait_is_not_honoured(monkeypatch):
    provider, paths, delays = make(monkeypatch, [resp(429, **{"Retry-After": "30"}), OK])
    with pytest.raises(ExecutionFailure):
        run(provider)
    assert delays == [] and provider.retry_log[0]["not_retried"] == "retry_after_too_long"


def test_no_retry_when_the_execution_deadline_leaves_too_little_time(monkeypatch):
    provider, paths, _ = make(monkeypatch, [resp(503), OK])
    token = provider_deadline.set(monotonic() + 5)
    try:
        with pytest.raises(ExecutionFailure):
            run(provider)
    finally:
        provider_deadline.reset(token)
    assert paths.count("/responses") == 1 and provider.retry_log[0]["not_retried"] == "deadline"
    provider, paths, _ = make(monkeypatch, [resp(503), OK])
    token = provider_deadline.set(monotonic() + 60)
    try:
        run(provider)
    finally:
        provider_deadline.reset(token)
    assert paths.count("/responses") == 2


def test_the_legacy_evaluation_provider_keeps_its_single_attempt_behaviour(monkeypatch):
    provider, paths, _ = make(monkeypatch, [resp(503), OK], conversational=False)
    with pytest.raises(ExecutionFailure):
        asyncio.run(provider.respond(ModelRequest("x", {}, [], ())))
    assert paths.count("/responses") == 1


def tool_call_response(call_id="call_a"):
    return httpx.Response(200, json={"status": "completed", "output": [
        {"type": "function_call", "call_id": call_id, "name": READ, "arguments": "{}"}],
        "usage": {"input_tokens": 900, "output_tokens": 20}})


def test_a_retried_model_request_never_repeats_a_tool_or_any_write(setup, monkeypatch):
    final = httpx.Response(200, json={"status": "completed", "output": [{"type": "message", "role": "assistant",
        "phase": "final_answer", "content": [{"type": "output_text", "text": json.dumps({
            "decision": "use_results", "evidence": [1], "message": "Your itinerary has one visit.", "language": "en",
            "knowledge_basis": "evidence", "proposal_claim": "none"})}]}], "usage": {"input_tokens": 900, "output_tokens": 20}})
    provider, paths, _ = make(monkeypatch, [resp(503), tool_call_response(), final], counts=[httpx.Response(200, json={"input_tokens": 900})] * 4)
    app, calls = setup(provider)
    data = chat(app, "Show the current itinerary").json()
    assert data["outcome"] == "answered" and data["trace"]["tool_calls"] == 1
    assert paths.count("/responses") == 3 and len([p for p in calls if p.endswith("itinerary_items")]) == 1
    assert [entry["retried"] for entry in provider.retry_log] == [True]  # the app's upstream asserts GET-only: no mutation


def test_after_an_unrecoverable_provider_failure_the_user_gets_a_localized_honest_message(setup, monkeypatch):
    provider, _, _ = make(monkeypatch, [resp(503), resp(503)])
    app, _ = setup(provider)
    data = chat(app, "מה יש במסלול שלי?").json()
    assert data["outcome"] == "failed" and data["code"] == "provider_unavailable" and data["language"] == "he"
    assert any("\u05d0" <= ch <= "\u05ea" for ch in data["message"])


# ======================================================================================================================
# B2 - tracing
# ======================================================================================================================

SECRET_MESSAGE = "show my itinerary SECRET-PHRASE-4711"


def with_usage(response, usage=Usage(input_tokens=1000, output_tokens=50, cached_input_tokens=400)):
    return ModelResponse(response.turn, usage)


def records(directory):
    return tracing.read_records(directory)


@pytest.fixture(autouse=True)
def fake_conversation_store(monkeypatch):
    """Conversation persistence is an RPC (POST); the assistant tests use the in-memory store the earlier stages use."""
    monkeypatch.setattr("backend.trips.ConversationStore", FakeStore)


@pytest.fixture
def traced(monkeypatch, tmp_path):
    monkeypatch.setenv("TRAVELMIND_TRACE_DIR", str(tmp_path))
    return tmp_path


def final(text="Your itinerary has one visit.", *evidence):
    return ModelResponse(ProviderTurn(decision=ModelDecision(decision="use_results", evidence=list(evidence), message=text,
                                                             language="en", knowledge_basis="evidence")))


def test_a_successful_turn_is_recorded_with_counts_tokens_and_an_estimated_cost(setup, traced):
    provider = Conversational(with_usage(many((READ, {}))), with_usage(final("Your itinerary has one visit.", 1)))
    app, _ = setup(provider)
    data = chat(app, SECRET_MESSAGE, client_request_id=str(uuid4())).json()
    [record] = records(traced)
    assert record["trace_id"] == data["request_id"] and record["schema"] == 1
    assert record["model"] == "scripted-test" and record["model_calls"] == 2 and record["tool_calls"] == 1
    assert record["tools"] == [{"name": READ, "status": "ok", "duration_ms": record["tools"][0]["duration_ms"]}]
    assert record["usage"] == {"reported_generations": 2, "input_tokens": 2000, "cached_input_tokens": 800, "output_tokens": 100}
    assert record["estimated_usd"] == pytest.approx(2 * actual_usd("scripted-test", Usage(
        input_tokens=1000, output_tokens=50, cached_input_tokens=400)), rel=1e-5)
    assert record["cost_basis"] == "estimate_from_reported_usage"
    assert record["outcome"] == "answered" and record["proposal_created"] is False and record["blocked_by_limit"] is False
    assert record["retry_count"] == 0 and record["duration_ms"] >= 0 and record["language"] == "en"


def test_several_tools_are_recorded_individually(setup, traced):
    from test_stage_617_assistant import Weather, trip_dates
    provider = Conversational(many((READ, {}), (WEATHER_TOOL, weather_args(relative_day="today"))), final("Done.", 1, 2))
    app, _ = setup(provider, weather_provider=Weather(), trip_dates=trip_dates())
    chat(app, "itinerary and weather")
    [record] = records(traced)
    assert [tool["name"] for tool in record["tools"]] == [READ, WEATHER_TOOL] and record["tool_calls"] == 2


def test_a_failing_tool_is_recorded_with_its_failure_code(setup, traced):
    provider = Conversational(many((READ, {})))
    app, _ = setup(provider, failure="itinerary_items")
    data = chat(app, "Show the current itinerary").json()
    [record] = records(traced)
    assert data["outcome"] == "failed" and record["outcome"] == "failed"
    assert record["tools"][0]["status"] == "failed" and record["tools"][0]["failure"] == "tool_unavailable"


def test_a_provider_failure_is_recorded(setup, traced):
    provider = Conversational(ExecutionFailure("provider_unavailable"))
    app, _ = setup(provider)
    chat(app, "Show the current itinerary")
    [record] = records(traced)
    assert record["outcome"] == "failed" and record["code"] == "provider_unavailable" and record["model_calls"] == 1


def test_missing_usage_means_no_cost_not_a_broken_trace(setup, traced):
    provider = Conversational(final("Hello! I can help with your trip."))
    app, _ = setup(provider)
    chat(app, "hello")
    [record] = records(traced)
    assert record["usage"]["input_tokens"] == 0 and record["estimated_usd"] is None and record["outcome"] == "answered"


class RetryingProvider(Conversational):
    """A scripted provider that reports retry events and request counts the way OpenAIProvider does."""

    def __init__(self, *steps):
        super().__init__(*steps)
        self.retry_log = []
        self.reasoning = "low"
        self.budget = SimpleNamespace(api_requests=0)

    async def respond(self, request):
        self.budget.api_requests += 3
        self.retry_log.append({"endpoint": "responses", "attempt": 1, "reason": "http_503", "status": 503, "retried": True,
                               "delay_ms": 500})
        return await super().respond(request)


def test_retries_are_visible_in_the_trace_and_correlated_to_the_turn(setup, traced):
    provider = RetryingProvider(with_usage(final("Hi there.")))
    app, _ = setup(provider)
    data = chat(app, "hello").json()
    [record] = records(traced)
    assert record["trace_id"] == data["request_id"] and record["retry_count"] == 1
    assert record["retries"][0]["reason"] == "http_503" and record["provider_requests"] == 3 and record["reasoning"] == "low"


def test_the_trace_never_contains_content_secrets_or_the_raw_account_id(setup, traced):
    provider = Conversational(with_usage(many((READ, {}))), with_usage(final("Private answer text 9921.", 1)))
    app, _ = setup(provider)
    chat(app, SECRET_MESSAGE, client_request_id=str(uuid4()))
    text = (traced / tracing.TRACE_FILE).read_text(encoding="utf-8")
    for forbidden in (SECRET_MESSAGE, "SECRET-PHRASE", "Private answer text", mock_token(), OWNER, "Authorization", "Bearer",
                      "api_key", "OPENAI", "instructions"):
        assert forbidden not in text
    [record] = records(traced)
    assert record["user_ref"] == tracing.user_ref(OWNER) and len(record["user_ref"]) == 12
    assert set(record) >= {"trace_id", "trip_id", "thread_id", "user_ref", "model", "reasoning", "duration_ms", "tools", "usage"}


def test_users_get_different_pseudonyms_and_a_trace_needs_no_account_data():
    assert tracing.user_ref(uuid4()) != tracing.user_ref(uuid4())
    assert tracing.user_ref("a") == tracing.user_ref("a")


def test_tracing_failure_never_breaks_the_conversation(setup, monkeypatch, tmp_path):
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setenv("TRAVELMIND_TRACE_DIR", str(blocker / "sub"))
    app, _ = setup(Conversational(final("Hello! I can help with your trip.")))
    data = chat(app, "hello").json()
    assert data["outcome"] == "answered" and data["message"].startswith("Hello")


def test_nothing_is_written_when_tracing_is_not_configured(setup, monkeypatch, tmp_path):
    monkeypatch.delenv("TRAVELMIND_TRACE_DIR", raising=False)
    app, _ = setup(Conversational(final("Hello! I can help with your trip.")))
    chat(app, "hello")
    assert not (tmp_path / tracing.TRACE_FILE).exists() and not (Path.cwd() / "data" / "diagnostics" / "unexpected").exists()
    assert tracing.sink_from_env({}) is None


def test_a_turn_blocked_by_the_usage_limit_is_recorded_as_blocked(tmp_path):
    from backend.agents.provider import DisabledProvider
    sink = tracing.TraceSink(tmp_path)
    orchestrator = Orchestrator(DisabledProvider(), SimpleNamespace(), trace_sink=sink)
    orchestrator.record_blocked(SimpleNamespace(user=SimpleNamespace(id=uuid4())), uuid4())
    [record] = records(tmp_path)
    assert record["blocked_by_limit"] is True and record["code"] == "execution_budget" and record["model_calls"] == 0


def test_the_trace_file_rotates_instead_of_growing_without_bound(tmp_path):
    sink = tracing.TraceSink(tmp_path, max_bytes=400)
    for index in range(20):
        sink.write({"trace_id": str(index), "pad": "x" * 60})
    assert (tmp_path / "agent_traces.jsonl.1").is_file() and (tmp_path / tracing.TRACE_FILE).stat().st_size <= 400


def test_reply_metadata_stores_only_compact_counts_and_is_never_returned_to_the_client():
    raw = {"outcome": "answered", "model_calls": 2, "tool_calls": 1, "tools": "get_current_itinerary:ok:12",
           "secret": "x", "nested": {"a": 1}}
    assert safe_metadata(raw, WRITE_METADATA) == {"outcome": "answered", "model_calls": 2, "tool_calls": 1,
                                                  "tools": "get_current_itinerary:ok:12"}
    assert safe_metadata(raw, (*SAFE_METADATA, "request_id")) == {"outcome": "answered"}
    trace = SimpleNamespace(tools=[SimpleNamespace(name="a", failure=None, duration_ms=5),
                                   SimpleNamespace(name=None, failure="tool_unavailable", duration_ms=1)])
    assert compact_tools(trace) == "a:ok:5,unknown:tool_unavailable:1"


def test_the_local_report_lists_filters_and_explains_a_turn(tmp_path, capsys):
    sink = tracing.TraceSink(tmp_path)
    base = {"schema": 1, "started_at": "2026-12-20T10:00:00+00:00", "duration_ms": 1200, "model_calls": 2, "tool_calls": 1,
            "usage": {"input_tokens": 100, "output_tokens": 5, "cached_input_tokens": 0}, "estimated_usd": 0.0012,
            "retry_count": 0, "retries": [], "blocked_by_limit": False, "model": "m", "reasoning": "low",
            "language": "en", "action_state": "none", "proposal_created": False, "provider_requests": 4,
            "tools": [{"name": READ, "status": "ok", "duration_ms": 30}]}
    sink.write(base | {"trace_id": "aaaaaaaa-1", "outcome": "answered", "code": None})
    sink.write(base | {"trace_id": "bbbbbbbb-2", "outcome": "failed", "code": "provider_unavailable", "retry_count": 1,
                       "retries": [{"endpoint": "responses", "attempt": 1, "reason": "http_503", "retried": False,
                                    "not_retried": "retries_exhausted", "status": 503}], "estimated_usd": None})
    assert tracing.main(["--dir", str(tmp_path)]) == 0
    listing = capsys.readouterr().out
    assert "aaaaaaaa" in listing and "bbbbbbbb" in listing and "not invoiced" in listing and "cost n/a" in listing
    tracing.main(["--dir", str(tmp_path), "--failed"])
    assert "aaaaaaaa" not in capsys.readouterr().out
    tracing.main(["--dir", str(tmp_path), "--trace", "bbbbbbbb"])
    detail = capsys.readouterr().out
    assert "retries_exhausted" in detail and f"tool {READ}: ok 30 ms" in detail


# ======================================================================================================================
# B1 - itinerary understanding
# ======================================================================================================================

D1, D2, D3 = date(2026, 12, 14), date(2026, 12, 15), date(2026, 12, 16)


def t(text):
    return time.fromisoformat(text)


def row(day, position, name, start, end, *, travel=None, duration=None):
    return SimpleNamespace(day=SimpleNamespace(trip_date=day), position=position, planned_start=t(start) if start else None,
                           planned_end=t(end) if end else None, estimated_duration_minutes=duration,
                           estimated_travel_minutes=travel, poi=SimpleNamespace(name=name))


def snap(days, schedules, selected=(), checks=(), warnings=(), assumptions=()):
    return SimpleNamespace(
        request=SimpleNamespace(days=[SimpleNamespace(date=d, start=t(a), end=t(b), max_visits=m) for d, a, b, m in days]),
        proposal=SimpleNamespace(schedules=schedules, selected=list(selected), checks=list(checks), warnings=list(warnings),
                                 assumptions=list(assumptions)))


def sched(day, legs, visits, waiting=(), breaks=()):
    return SimpleNamespace(date=day, legs=[SimpleNamespace(depart=a, arrive=b) for a, b in legs],
                           visits=[SimpleNamespace(order=i, poi_id=poi, opening_status=status, duration_basis="estimated")
                                   for i, (poi, status) in enumerate(visits, 1)],
                           waiting=[SimpleNamespace(start=a, end=b) for a, b in waiting],
                           breaks=[SimpleNamespace(start=a, end=b) for a, b in breaks])


def normal_trip():
    rows = [row(D1, 1, "Louvre Museum", "09:30", "12:00"), row(D1, 2, "Tuileries Garden", "12:30", "14:00"),
            row(D1, 3, "Musée d'Orsay", "14:30", "16:30")]
    snapshot = snap([(D1, "09:00", "18:00", 6)], [sched(D1, [(540, 570), (720, 750), (840, 870), (990, 1020)],
                                                         [("a", "verified"), ("b", "unknown"), ("c", "source_reported")])],
                    selected=[SimpleNamespace(poi_id="a", category="sightseeing"), SimpleNamespace(poi_id="b", category="nature"),
                              SimpleNamespace(poi_id="c", category="sightseeing")])
    return rows, snapshot


def test_a_normal_day_reports_workload_travel_free_time_and_provenance():
    rows, snapshot = normal_trip()
    days, summary = build_overview(rows, snapshot, D1, D1)
    [day] = days
    assert (day.day_number, day.visit_count, day.window_start, day.window_end) == (1, 3, t("09:00"), t("18:00"))
    assert day.visit_minutes == 150 + 90 + 120 and day.travel_minutes == 120 and day.waiting_minutes == 0
    assert day.load_percent == round(100 * (360 + 120) / 540) == 89 and day.density == "overloaded"
    assert day.free_minutes == 540 - 480 and day.density_basis == "time_window"
    assert [v.travel_from_previous_minutes for v in day.visits] == [30, 30, 30]
    assert [v.gap_before_minutes for v in day.visits] == [None, 30, 30] and [v.slack_after_travel_minutes for v in day.visits] == [None, 0, 0]
    assert [v.opening_status for v in day.visits] == ["verified", "unknown", "source_reported"]
    assert day.unverified_hours == 1 and "opening_hours_not_verified" in day.warnings and "tight_connection" in day.warnings
    assert [v.setting["setting"] for v in day.visits] == ["indoor", "outdoor", "indoor"]
    assert summary.visit_count == 3 and summary.total_travel_minutes == 120 and summary.planner_checks_violated == 0


def test_a_light_day_and_an_empty_day_make_the_best_day_to_add_an_attraction():
    rows = [row(D1, 1, "Louvre Museum", "10:00", "11:30"), row(D2, 1, "Rijksmuseum", "10:00", "11:00")]
    snapshot = snap([(D1, "09:00", "18:00", 4), (D2, "09:00", "18:00", 4), (D3, "09:00", "18:00", 4)],
                    [sched(D1, [(540, 600), (690, 720)], [("a", "verified")]),
                     sched(D2, [(540, 600), (660, 700)], [("b", "verified")])])
    days, summary = build_overview(rows, snapshot, D1, D3)
    assert [d.density for d in days] == ["light", "light", "empty"]
    assert days[2].visit_count == 0 and days[2].free_minutes == 540 and days[2].travel_minutes == 0
    assert summary.best_day_to_add == 3 and summary.best_day_reason == "most_free_time_among_days_below_limit"
    assert summary.freest_day == 3 and summary.busiest_day == 1 and summary.most_travel_day == 2


def test_an_overloaded_day_overlaps_and_the_day_limit_are_conflicts():
    rows = [row(D1, i, f"Museum {i}", f"{9 + i}:00", f"{10 + i}:30") for i in (1, 2)]  # 10:00-11:30 and 11:00-12:30 overlap
    snapshot = snap([(D1, "09:00", "18:00", 1)], [sched(D1, [(540, 560), (600, 610), (700, 720)], [("a", "unknown"), ("b", "unknown")])])
    [day], summary = build_overview(rows, snapshot, D1, D1)
    assert day.density == "overloaded" and {"overlapping_visits", "more_visits_than_day_maximum"} <= set(day.warnings)
    assert summary.best_day_to_add is None  # an overloaded day is never offered for another attraction


def test_unknown_or_stale_opening_hours_are_counted_and_never_presented_as_verified():
    rows = [row(D1, 1, "A Museum", "10:00", "11:00"), row(D1, 2, "B Museum", "12:00", "13:00")]
    snapshot = snap([(D1, "09:00", "18:00", 6)], [sched(D1, [(540, 550), (660, 670), (780, 790)], [("a", "stale"), ("b", "verified")])])
    [day], _ = build_overview(rows, snapshot, D1, D1)
    assert [v.opening_status for v in day.visits] == ["stale", "verified"] and day.unverified_hours == 1
    view = overview_view([day], _, True)["days"][0]["visits"]
    assert view[0]["opening_status"] == "stale" and view[0]["travel_before_min_estimated"] == 10


def test_incomplete_saved_rows_without_a_snapshot_give_only_what_is_known():
    rows = [row(D2, 1, "Wat Pho", "09:00", "11:00"), row(D2, 2, "Wat Arun", "13:00", "14:30"), row(D2, 3, "Jim Thompson House", None, None)]
    days, summary = build_overview(rows, None, D1, D3)
    assert [d.day_number for d in days] == [1, 2, 3] and [d.density for d in days] == ["empty", "balanced", "empty"]
    mid = days[1]
    assert mid.density_basis == "visit_count" and mid.travel_minutes is None and mid.free_minutes is None and mid.load_percent is None
    assert {"missing_visit_duration", "travel_time_unknown", "opening_hours_not_verified"} <= set(mid.warnings)
    assert summary.total_travel_minutes is None and summary.planner_checks_violated is None
    assert summary.best_day_reason in (None, "fewest_visits_no_time_window_available")


def test_saved_estimates_are_used_when_the_planner_snapshot_is_missing():
    rows = [row(D1, 1, "A Museum", "09:00", "10:00", travel=0), row(D1, 2, "B Museum", "10:30", "11:30", travel=15)]
    [day], _ = build_overview(rows, None, D1, D1)
    assert day.travel_minutes == 15 and [v.slack_after_travel_minutes for v in day.visits] == [None, 15]


def test_trip_dates_resolve_to_day_numbers_and_weekdays_including_empty_days():
    rows = [row(date(2026, 12, 15), 1, "X Museum", "10:00", "11:00"), row(date(2026, 12, 17), 1, "Y Museum", "10:00", "11:00")]
    days, _ = build_overview(rows, None, date(2026, 12, 14), date(2026, 12, 18))
    assert [d.day_number for d in days] == [1, 2, 3, 4, 5] and [d.visit_count for d in days] == [0, 1, 0, 1, 0]
    assert [d.weekday for d in days] == [d.date.strftime("%A") for d in days] and days[1].date == date(2026, 12, 15)


def test_a_snapshot_that_does_not_match_the_saved_rows_is_not_used_for_legs():
    rows = [row(D1, 1, "A Museum", "09:00", "10:00"), row(D1, 2, "B Museum", "11:00", "12:00")]
    snapshot = snap([(D1, "09:00", "18:00", 6)], [sched(D1, [(540, 560)], [("only", "verified")])])
    [day], _ = build_overview(rows, snapshot, D1, D1)
    assert "planner_schedule_not_matched" in day.warnings and day.travel_minutes is None
    assert all(v.opening_status is None for v in day.visits)


def test_a_partial_read_is_never_presented_as_complete():
    rows, snapshot = normal_trip()
    days, summary = build_overview(rows, snapshot, D1, D1, complete=False)
    view = overview_view(days, summary, False)
    assert view["complete"] is False and days[0].complete is False


def test_the_model_sees_the_overview_instead_of_a_bare_item_list():
    from backend.agents.contracts import ItineraryResult
    from backend.agents.itinerary_contracts import ItineraryBasis
    rows, snapshot = normal_trip()
    days, summary = build_overview(rows, snapshot, D1, D1)
    result = ItineraryResult(status="ok", version_id=uuid4(), version_number=3, truncated=False, items=[], days=days,
                             summary=summary, basis=ItineraryBasis(schedule="approved_planner_schedule"))
    view = evidence_view(result)
    assert "items" not in view and view["truncated"] is False and view["basis"]["schedule"] == "approved_planner_schedule"
    assert "not_live_routing" in view["basis"]["travel"] and view["days"][0]["density"] == "overloaded"
    assert view["days"][0]["visits"][0]["setting_inferred"] is True and "version_id" not in json.dumps(view)


def test_the_tool_returns_the_overview_in_conversational_mode_and_degrades_gracefully(setup):
    from test_stage_617_assistant import trip_dates
    provider = Conversational(many((READ, {})), final("The second day is light.", 1))
    app, _ = setup(provider, trip_dates={"start_date": "2026-12-14", "end_date": "2026-12-18"})
    data = chat(app, "Is my second day too packed?").json()
    view = provider.requests[1].exchanges[0].views[0]
    assert data["outcome"] == "answered" and view["basis"]["schedule"] == "saved_items_only"
    assert len(view["days"]) == 5 and view["days"][0]["density"] == "empty"
    assert data["evidence"][0]["items"][0]["name"] and "setting_hint" not in json.dumps(data["evidence"])


# ======================================================================================================================
# C3 - indoor / outdoor / mixed classification
# ======================================================================================================================

@pytest.mark.parametrize(("name", "category", "setting"), [
    ("Louvre Museum", "sightseeing", "indoor"), ("Rijksmuseum", None, "indoor"), ("Národní muzeum", "sightseeing", "indoor"),
    ("Museo del Prado", None, "indoor"), ("Государственный Эрмитаж музей", None, "indoor"), ("המוזיאון הלאומי", None, "indoor"),
    ("พิพิธภัณฑ์แห่งชาติ", None, "indoor"), ("国立博物館", None, "indoor"), ("Teatro alla Scala", None, "indoor"),
    ("National Gallery", None, "indoor"), ("Sea Life Aquarium", None, "indoor"), ("Central Library", None, "indoor"),
    ("Siam Paragon Shopping Centre", None, "indoor"), ("Metropolitan Cinema", None, "indoor"), ("St. Vitus Cathedral", None, "indoor"),
    ("Hyde Park", "nature", "outdoor"), ("Lumphini Park", None, "outdoor"), ("Vondelpark", "nature", "outdoor"),
    ("Stadtpark", None, "outdoor"), ("Jardin des Tuileries", None, "outdoor"), ("Karlův most", "sightseeing", "outdoor"),
    ("Staroměstské náměstí", None, "outdoor"), ("Piazza Navona", None, "outdoor"), ("Pont Neuf", None, "outdoor"),
    ("Парк Горького", None, "outdoor"), ("פארק הירקון", None, "outdoor"), ("Patong Beach", None, "outdoor"), ("Museumplein", None, "outdoor"),
    ("Prague Castle", "sightseeing", "mixed"), ("Pražský hrad", None, "mixed"), ("Schloss Schönbrunn", None, "mixed"),
    ("Palazzo Pitti", None, "mixed"), ("Grand Palace", None, "mixed"), ("Prague Zoo", None, "mixed"),
    ("Pražská zoologická zahrada", None, "mixed"), ("Botanical Garden", None, "mixed"), ("Wat Pho", None, "mixed"),
    ("Eiffel Tower", None, "mixed"), ("Roman Forum Archaeological Area", None, "mixed"),
    ("Anne Frank House", None, "unknown"), ("Colosseum", "sightseeing", "unknown"), ("Sagrada Familia", None, "unknown"),
    ("Café de Flore", None, "unknown"), ("Zlatá ulička", None, "unknown"), ("", None, "unknown"),
])
def test_classification_examples_across_languages(name, category, setting):
    assert classify_setting(name, category).setting == setting


def test_evidence_strength_basis_and_inference_are_exposed():
    park = classify_setting("Lumphini Park", "nature").as_dict()
    assert park["setting"] == "outdoor" and park["strength"] == "strong" and park["basis"] == "name+category"
    assert park["inferred"] is True and park["conflict"] is False and "park" in park["evidence"]
    only_category = classify_setting("Hidden Meadow", "nature")
    assert (only_category.setting, only_category.strength, only_category.basis) == ("outdoor", "moderate", "category")
    unknown = classify_setting("Anne Frank House").as_dict()
    assert unknown == {"setting": "unknown", "strength": "none", "basis": "none", "inferred": False, "conflict": False}


def test_conflicting_evidence_is_flagged_and_weakened():
    mixed = classify_setting("Museum Park")
    assert mixed.setting == "mixed" and mixed.conflict and mixed.strength != "strong"
    square = classify_setting("Cathedral Square")
    assert square.setting == "outdoor" and square.conflict and square.strength == "moderate"
    nature_museum = classify_setting("Natural History Museum", "nature")
    assert nature_museum.setting == "indoor" and nature_museum.conflict


def test_a_compound_follows_its_head_noun_and_look_alikes_do_not_match():
    assert classify_setting("Museumplein").setting == "outdoor" and classify_setting("Nationalmuseum").setting == "indoor"
    for text in ("Churchill Pub", "Hostile Gallery of Fame".replace("Gallery", "Stand"), "Parking Lot Bistro", "Barkhouse"):
        assert classify_setting(text).setting == "unknown", text


def test_only_confident_settings_may_drive_a_weather_proposal_and_unknown_is_never_confident():
    assert classify_setting("Lumphini Park").confident and classify_setting("Louvre Museum").confident
    assert not classify_setting("Anne Frank House").confident and not classify_setting("Hidden Meadow").confident
    assert classify_setting("Hidden Meadow", "nature").confident  # category evidence alone is moderate, which is enough
    assert classify_setting("Prague Castle").confident  # confident that it is MIXED, so it is kept rather than replaced


def test_setting_hint_exposes_the_inference_to_the_model_and_accepts_a_category():
    hint = setting_hint("Hidden Meadow", "nature")
    assert hint["setting"] == "outdoor" and hint["inferred"] is True and hint["basis"] == "category"
    assert setting_hint("Zlatá ulička")["setting"] == "unknown"


def test_catalog_results_carry_the_setting_with_their_category_in_the_model_view():
    from backend.agents.contracts import CatalogPlace, POIResult
    result = POIResult(status="ok", destination="Prague", items=[
        CatalogPlace(poi_id="1", name="Vrtba Garden", category="nature", distance_km=1.0),
        CatalogPlace(poi_id="2", name="Národní galerie", category="sightseeing", distance_km=2.0)])
    view = evidence_view(result)
    assert [item["setting_hint"]["setting"] for item in view["items"]] == ["outdoor", "indoor"]
    assert all(item["setting_hint"]["inferred"] for item in view["items"]) and "poi_id" not in json.dumps(view)


# ---- weather-aware replanning on top of the classification ---------------------------------------------------------------

PRAGUE = [("Pražský hrad", "sightseeing"), ("Karlův most", "sightseeing"), ("Národní muzeum", "sightseeing"),
          ("Petřínské sady", "nature"), ("Zlatá ulička", "sightseeing")]


@pytest.fixture
def prague(monkeypatch):
    from backend.agents import tools

    async def rows(session, trip_id, version_id, limit, offset=0, *, chronological=False):
        day = date.today() + timedelta(days=1)
        return [SimpleNamespace(id=uuid4(), poi_id=uuid4(), position=i, planned_start=t(f"{9 + 2 * i:02d}:00"),
                                planned_end=t(f"{10 + 2 * i:02d}:00"), estimated_duration_minutes=60, estimated_travel_minutes=10,
                                day=SimpleNamespace(trip_date=day, day_number=1), poi=SimpleNamespace(name=name, latitude=None,
                                                                                                         longitude=None))
                for i, (name, _) in enumerate(PRAGUE, 1)][:limit]

    monkeypatch.setattr(tools, "read_version_items", rows)


@pytest.fixture
def captured_planner(monkeypatch):
    box = SimpleNamespace(result=ready_result(), calls=0, args=None)

    async def preview_changes(self, session, context, args):
        box.calls += 1
        box.args = args
        return box.result

    monkeypatch.setattr(planning_agent.PlanningAgent, "preview_changes", preview_changes)
    return box


def rainy_plan(setup, planner_box, prague, final_step):
    from test_stage_617_assistant import Weather
    provider = Conversational(
        many((READ, {}), (WEATHER_TOOL, weather_args(relative_day="tomorrow"))), final_step[0], final_step[1])
    app, _ = setup(provider, weather_provider=Weather(), trip_dates={
        "start_date": date.today().isoformat(), "end_date": (date.today() + timedelta(days=3)).isoformat()})
    return provider, app


def test_the_model_receives_inferred_settings_so_only_confident_outdoor_visits_are_replaced(setup, captured_planner, prague):
    edit = {"scope": "full_trip", "changes": [{"operation": "replace_poi", "name": "Karlův most", "replacement": "Musée d'Orsay",
                                                "replacement_kind": "named", "day_requested": False}]}
    ready = ModelResponse(ProviderTurn(decision=ModelDecision(
        decision="use_results", evidence=[1, 2, 3], message="Rain is forecast, so I prepared a proposal replacing the bridge.",
        language="en", knowledge_basis="mixed", proposal_claim="ready")))
    provider, app = rainy_plan(setup, captured_planner, prague, (action(PREVIEW, edit, id="call_9"), ready))
    data = chat(app, "It will rain tomorrow. Replace the outdoor attractions with indoor ones.").json()
    visits = provider.requests[1].exchanges[0].views[0]["days"]
    flat = {v["name"]: v for day in visits for v in day["visits"]}
    assert flat["Karlův most"]["setting"] == "outdoor" and flat["Karlův most"]["setting_strength"] in ("strong", "moderate")
    assert flat["Pražský hrad"]["setting"] == "mixed" and flat["Národní muzeum"]["setting"] == "indoor"
    assert flat["Petřínské sady"]["setting"] == "outdoor" and flat["Zlatá ulička"]["setting"] == "unknown"
    assert all(v["setting_inferred"] or v["setting"] == "unknown" for v in flat.values())
    weather = provider.requests[1].exchanges[0].views[1]
    assert all(day["assessment"]["adverse_for_outdoor"] for day in weather["days"])
    # the proposal exists only because the planner produced it; the assistant saved nothing (the upstream is GET-only)
    assert captured_planner.calls == 1 and data["outcome"] == "preview" and data["action_state"] == "proposal_ready"
    [change] = captured_planner.args.changes
    assert (change.operation, change.name) == ("replace_poi", "Karlův most")  # a confident outdoor visit, not the castle or museum


def test_when_the_planner_cannot_replace_the_visit_the_assistant_reports_no_proposal(setup, captured_planner, prague):
    captured_planner.result = failed_result("infeasible_constraints")
    edit = {"scope": "full_trip", "changes": [{"operation": "replace_poi", "name": "Karlův most", "replacement": "Musée d'Orsay",
                                                "replacement_kind": "named", "day_requested": False}]}
    claim = ModelResponse(ProviderTurn(decision=ModelDecision(
        decision="use_results", evidence=[3], message="I prepared a proposal that replaces the bridge. Please review it below.",
        language="en", knowledge_basis="mixed", proposal_claim="ready")))
    honest = final("No proposal was created and nothing changed: the planner could not fit a replacement.", 3)
    provider, app = rainy_plan(setup, captured_planner, prague, (action(PREVIEW, edit, id="call_9"), claim))
    provider.steps = iter([many((READ, {}), (WEATHER_TOOL, weather_args(relative_day="tomorrow"))), action(PREVIEW, edit, id="call_9"),
                           claim, honest])
    data = chat(app, "It will rain tomorrow. Replace outdoor attractions with museums.").json()
    assert data["action_state"] in ("proposal_failed", "none") and data["outcome"] != "preview"
    assert captured_planner.calls == 1 and "No proposal" in data["message"]


def test_suitable_weather_or_no_confident_outdoor_visit_means_no_planner_call(setup, captured_planner, prague):
    provider, app = rainy_plan(setup, captured_planner, prague, (final("Tomorrow's visits stay as planned; nothing needs replacing.", 1, 2),
                                                                 final("unused")))
    provider.steps = iter([many((READ, {}), (WEATHER_TOOL, weather_args(relative_day="tomorrow"))),
                           final("Nothing was changed.", 1, 2)])
    data = chat(app, "Which of tomorrow's attractions suit rainy weather?").json()
    assert captured_planner.calls == 0 and data["outcome"] == "answered" and data["action_state"] == "none"


def test_catalog_alternatives_never_include_accommodation_even_when_named_like_attractions():
    from backend.accommodation import is_accommodation
    assert is_accommodation({"name": "Grand Hotel Praha", "travel_category": "sightseeing"})
    assert not is_accommodation({"name": "Národní muzeum", "travel_category": "sightseeing"})
