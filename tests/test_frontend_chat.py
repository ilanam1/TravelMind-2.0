import json
from uuid import UUID, uuid4

import httpx
import pytest

from backend.agents.contracts import ExecutionFailure
from backend.agents.provider import LiveBudget
from backend.agents.runtime import DEMO_CHAT_LIMIT, LiveDemo
from frontend.api import APIError
from frontend.chat import Conversation
from frontend.chat_evidence import show_replan
from test_agents import agent_catalog, chat, setup
from test_frontend_recommendations import SECOND_TRIP, mode, navigate, ui
from test_frontend_ui import button
from test_trips import TRIP_ID, call, mock_token


def envelope(*evidence, message="Assistant reply", language="en", outcome="answered", code=None):
    return {"request_id": str(uuid4()), "language": language, "outcome": outcome, "message": message,
            "code": code, "evidence": list(evidence), "trace": {"model_calls": 1}}


def preference(scope="global"):
    return {"tool": "propose_preference_changes", "status": "review_required", "scope": scope,
            "interpreted": [{"interest": "nature", "level": "dislike"}],
            "proposal": {"scope": scope, "before": {}, "after": {"nature": 0}, "revision": '"exact-revision"',
                         "patch": {"interests": {"nature": 0}, "unset_interests": []}}}


def use_chat(ui, monkeypatch, replies, *, status="available", conflict=False):
    app, backend = ui
    original = backend.request
    calls = []

    def request(method, path, **options):
        if path.endswith("/agents/status"):
            return {"status": status}
        if path.endswith("/agents/chat"):
            calls.append((method, path, options))
            next_reply = next(replies)
            if isinstance(next_reply, Exception):
                raise next_reply
            return next_reply
        if path.endswith("/preferences") and method == "PATCH":
            calls.append((method, path, options))
            if conflict:
                raise APIError(412, code="preference_conflict")
            return {"interests": {"nature": 0}, "updated_at": "fresh"}
        return original(method, path, **options)

    monkeypatch.setattr(backend, "request", request)
    navigate(app, "Plan trip")
    mode(app, "AI assistant")
    return app, calls


def send(app, message):
    app.chat_input[0].set_value(message).run()
    assert not app.exception


@pytest.mark.parametrize("scope", ["global", "trip"])
def test_preference_review_saves_exact_patch_once(ui, monkeypatch, scope):
    app, calls = use_chat(ui, monkeypatch, iter([envelope(preference(scope), outcome="preview", language="he",
                                                          message="העדפה מוצעת לבדיקה")]))
    secret = "sk-synthetic-frontend-redaction-example"
    send(app, f"עדכן את ההעדפה שלי {secret}")
    assert len(calls) == 1 and secret not in calls[0][2]["payload"]["message"]
    assert any("השינויים המוצעים" in text.value for text in app.text)
    assert not any("העדפה מוצעת לבדיקה" in text.value for text in app.text)
    previous = "Unset" if scope == "global" else "Inherit"
    assert any(f"{previous} → 0" in text.value for text in app.text)
    app.run()
    assert len(calls) == 1
    button(app, "Save proposed preferences").click().run()
    assert not app.exception and any("Preferences saved" in item.value for item in app.success)
    assert len(calls) == 2
    _, path, options = calls[-1]
    assert path == ("/preferences" if scope == "global" else f"/trips/{TRIP_ID}/preferences")
    assert options["if_match"] == '"exact-revision"'
    assert options["payload"] == {"interests": {"nature": 0}, "unset_interests": []}
    app.run()
    assert len(calls) == 2 and not any(item.label == "Save proposed preferences" for item in app.button)


def test_stale_preference_and_network_failure_do_not_retry(ui, monkeypatch):
    app, calls = use_chat(ui, monkeypatch, iter([envelope(preference(), outcome="preview"), APIError(503)]), conflict=True)
    send(app, "Review a change")
    button(app, "Save proposed preferences").click().run()
    assert any("fresh proposal" in item.value for item in app.warning)
    assert not any(item.label == "Save proposed preferences" for item in app.button)
    send(app, "Try a new question")
    assert app.error and len(calls) == 3
    app.run()
    assert len(calls) == 3


@pytest.mark.parametrize("status", ["disabled", "provider_unavailable"])
def test_unavailable_status_disables_chat_without_fake_reply(ui, monkeypatch, status):
    app, calls = use_chat(ui, monkeypatch, iter([]), status=status)
    assert app.chat_input[0].disabled and not calls and not app.chat_message


def test_failed_http_success_is_rendered_and_chat_clears_on_sign_out(ui, monkeypatch):
    response = envelope(outcome="failed", code="provider_timeout", message="Время ожидания истекло.", language="ru")
    app, calls = use_chat(ui, monkeypatch, iter([response]))
    send(app, "Покажи прогноз")
    assert any("истекло" in item.value for item in app.text) and app.warning
    assert len(calls) == 1 and app.session_state["tm_chat_sessions"]
    app.session_state["tm_trip_id"] = SECOND_TRIP
    app.run()
    mode(app, "AI assistant", SECOND_TRIP)
    assert not app.chat_message
    app.session_state["tm_trip_id"] = TRIP_ID
    app.run()
    mode(app, "AI assistant")
    assert any("истекло" in item.value for item in app.text) and len(calls) == 1
    button(app, "Sign out").click().run()
    assert "tm_chat_sessions" not in app.session_state and not app.chat_message


def test_queue_ignores_duplicate_events_until_consumed():
    conversation = Conversation()
    conversation.enqueue("First")
    conversation.enqueue("Duplicate")
    assert conversation.queued == "First"
    conversation.queued, conversation.pending = None, True
    conversation.enqueue("Pending")
    assert conversation.queued is None


def test_default_availability_and_demo_scope_do_not_imply_transport(setup, monkeypatch):
    monkeypatch.setenv("TRAVELMIND_AGENT_ALLOW_LIVE", "1")
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-readiness-only")
    default, _ = setup()
    status_path = f"/trips/{TRIP_ID}/agents/status"
    assert call(default, "GET", status_path, mock_token()).json()["status"] == "disabled"
    assert chat(default, "Try AI").json()["code"] == "provider_unavailable"
    foreign, _ = setup(visible=None)
    assert call(foreign, "GET", status_path, mock_token()).status_code == 404
    mismatch = LiveDemo(uuid4())
    app, _ = setup(agent_live_demo=mismatch)
    assert chat(app, "Try AI").status_code == 503 and not mismatch.submitted
    demo = LiveDemo(UUID(TRIP_ID))
    assert demo.availability(demo.trip_id).remaining_chat_turns == DEMO_CHAT_LIMIT
    assert all(demo.claim(demo.trip_id) for _ in range(DEMO_CHAT_LIMIT))
    assert not demo.claim(demo.trip_id)
    app, _ = setup(agent_live_demo=demo)
    assert call(app, "GET", status_path, mock_token()).json()["status"] == "provider_unavailable"
    assert chat(app, "Budget is exhausted").status_code == 503
    first, second = demo.provider(), demo.provider()
    first.budget.reserve(generation=False)
    assert first.budget.api_requests == 1 and second.budget.api_requests == 0 and demo.budget.api_requests == 1
    child = LiveBudget(6, aggregate=LiveBudget(0))
    with pytest.raises(ExecutionFailure, match="provider_budget"):
        child.reserve(generation=True)
    assert child.api_requests == 0


def test_demo_scope_reserves_real_adapter_attempts_only_after_chat(setup, monkeypatch):
    monkeypatch.setenv("TRAVELMIND_AGENT_ALLOW_LIVE", "1")
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-transport-only")
    sent = []
    create_provider = LiveDemo.provider

    def handle(request):
        sent.append(request.url.path)
        if request.url.path.endswith("/input_tokens"):
            return httpx.Response(200, json={"input_tokens": 2500})
        assert json.loads(request.content)["store"] is False
        return httpx.Response(200, json={"status": "completed", "output": [{
            "type": "message", "role": "assistant", "phase": "final_answer",
            "content": [{"type": "output_text", "text": json.dumps({"decision": "unsupported_knowledge", "evidence": [], "message": "I cannot verify that.",
                                                   "language": "en", "knowledge_basis": "none"})}],
        }], "usage": {"input_tokens": 2500, "output_tokens": 30}})

    def factory(self):
        provider = create_provider(self)
        provider.transport = httpx.MockTransport(handle)
        return provider

    monkeypatch.setattr(LiveDemo, "provider", factory)
    demo = LiveDemo(UUID(TRIP_ID))
    app, _ = setup(agent_live_demo=demo)
    status_path = f"/trips/{TRIP_ID}/agents/status"
    assert call(app, "GET", status_path, mock_token()).json() == {"status": "live_demo", "remaining_chat_turns": 7,
                                                                                    "estimated_spend_usd": 0.0, "spend_cap_usd": 0.35}
    assert sent == []
    result = chat(app, "When was the building founded?").json()
    assert result["outcome"] == "unsupported" and result["code"] == "unsupported_knowledge"
    assert len(sent) == 2 and demo.submitted == 1 and demo.budget.api_requests == 2
    assert call(app, "GET", status_path, mock_token()).json()["remaining_chat_turns"] == 6


def test_outside_forecast_renders_dates_without_empty_temperature_card(ui, monkeypatch):
    evidence = {"tool": "get_trip_weather", "status": "forecast_unavailable", "destination": "Paris",
                "timezone": "Europe/Paris", "unavailable_periods": [
                    {"start": "2027-01-01", "end": "2027-01-02", "reason": "outside_forecast"},
                ]}
    app, _ = use_chat(ui, monkeypatch, iter([envelope(evidence, outcome="unsupported", code="unsupported_weather")]))
    send(app, "Forecast for January 1 and 2?")
    assert any("2027-01-01 to 2027-01-02" in item.value and "Beyond" in item.value for item in app.text)
    assert not app.table


def test_structured_itinerary_renders_each_visit_once(ui, monkeypatch):
    evidence = {"tool": "get_current_itinerary", "status": "ok", "version_number": 1, "version_id": str(uuid4()),
                "items": [{"id": str(uuid4()), "poi_id": str(uuid4()), "date": "2026-12-17", "name": "Clock Museum",
                           "day_number": 1, "position": 1, "planned_start": "10:30", "planned_end": "11:30"}]}
    app, _ = use_chat(ui, monkeypatch, iter([envelope(evidence, message="Raw Clock Museum", language="ru")]))
    send(app, "Покажи маршрут")
    texts = [item.value for item in app.text]
    assert sum(value.count("Clock Museum") for value in texts) == 1
    assert any("Активный маршрут" in value for value in texts)


@pytest.mark.parametrize(("state", "heading"), [
    ({}, "Expired proposal"),
    ({"approved": 2}, "Approved version 2"),
    ({"pending": True}, "Awaiting approval confirmation"),
])
def test_closed_or_uncertain_review_labels_replace_active_preview(monkeypatch, state, heading):
    from contextlib import nullcontext

    from frontend import chat_evidence

    headings, captions = [], []
    monkeypatch.setattr(chat_evidence.st, "markdown", headings.append)
    monkeypatch.setattr(chat_evidence.st, "caption", captions.append)
    monkeypatch.setattr(chat_evidence.st, "expander", lambda _: nullcontext())
    evidence = {"status": "preview_ready", "preview": {
        "candidate": {"selected": [], "schedules": [], "assumptions": [], "warnings": []},
        "diff": {"days": [], "other_changed_dates": [], "mandatory_preserved": True,
                 "added": [], "removed": [], "retained": []},
        "baseline": {"version_number": 1},
        "approval": {"expires_at": "2000-01-01T00:00:00Z"},
        "validation": [],
    }}
    show_replan(evidence, {}, "en", **state)
    assert heading in headings[0]
    assert not any("Review deadline" in caption for caption in captions)
