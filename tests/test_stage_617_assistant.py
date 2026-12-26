"""Stage 6.17: conversational orchestration, language policy, tools and conversation persistence (deterministic)."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from itertools import count
from types import SimpleNamespace
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import httpx
import pytest

from backend.agents.attraction_contracts import ATTRACTION_TOOL
from backend.agents.context_contracts import KNOWLEDGE_TOOL, WEATHER_TOOL
from backend.agents.contracts import ExecutionFailure, ExecutionLimits, HistoryMessage, ModelDecision, ToolCall
from backend.agents.conversations import ConversationStore, Turn, safe_metadata
from backend.agents.orchestrator import language_for
from backend.agents.provider import ModelResponse, ProviderTurn
from backend.supabase import SupabaseError
from backend.weather import parse_forecast
from test_agents import READ, Script, action, agent_catalog, chat, setup  # noqa: F401
from test_trips import TRIP_ID, call, mock_token
from test_weather_and_knowledge import NOW, daily_payload, profile, weather_args  # noqa: F401

HEBREW_WEATHER = "מה מזג האוויר היום בפריז?"
HEBREW_COMBINED = "תבדוק את מזג האוויר היום ואם צריך תתכנן מחדש את המסלול"


class Conversational(Script):
    conversational = True


def many(*calls):
    return ModelResponse(ProviderTurn(calls=tuple(ToolCall(id=f"call_{i}", name=n, arguments=json.dumps(a, ensure_ascii=False))
                                                  for i, (n, a) in enumerate(calls, 1))))


def answer(message, *evidence, language="he", basis="evidence", decision="use_results"):
    return ModelResponse(ProviderTurn(decision=ModelDecision(
        decision=decision, evidence=list(evidence), message=message, language=language, knowledge_basis=basis)))


class Weather:
    async def forecast(self, latitude, longitude, timezone, today):
        return parse_forecast(json.dumps(daily_payload(today, timezone=timezone, count=3)).encode(), timezone, today,
                              datetime.now(UTC))


def trip_dates():
    today = datetime.now(UTC).astimezone(ZoneInfo("Europe/Paris")).date()
    return {"start_date": (today - timedelta(days=1)).isoformat(), "end_date": (today + timedelta(days=3)).isoformat()}


@pytest.mark.parametrize(("text", "previous", "expected"), [
    ("מה מזג האוויר היום?", None, "he"),
    ("מה שעות הפתיחה של Louvre Museum Paris?", None, "he"),
    ("Show me the museum itinerary", "he", "en"),
    ("Что посмотреть в Париже?", None, "ru"),
    ("?!", "he", "he"),
    ("12:30", "ru", "ru"),
    ("", None, "en"),
])
def test_language_follows_the_current_message_then_the_conversation(text, previous, expected):
    assert language_for(text, previous) == expected


def test_hebrew_combined_request_runs_both_tools_and_is_answered_in_hebrew(setup):
    provider = Conversational(
        many((READ, {}), (WEATHER_TOOL, weather_args(relative_day="today"))),
        answer("היום צפוי גשם. שמרתי את המסלול כפי שהוא ולא שיניתי דבר.", 1, 2),
    )
    app, _ = setup(provider, weather_provider=Weather(), trip_dates=trip_dates())
    data = chat(app, HEBREW_COMBINED).json()
    assert data["outcome"] == "answered" and data["code"] is None
    assert data["language"] == "he" and data["composed"] is True
    assert "בנפרד" not in data["message"] and data["message"].startswith("היום צפוי גשם")
    assert [item["tool"] for item in data["evidence"]] == [READ, WEATHER_TOOL]
    assert data["trace"]["model_calls"] == 2 and data["trace"]["tool_calls"] == 2
    assert provider.requests[0].conversational and provider.requests[0].tools
    # The model sees compact evidence views and the destination-local date, never raw ids.
    second = provider.requests[1]
    assert second.exchanges[0].views[1]["tool"] == WEATHER_TOOL and "days" in second.exchanges[0].views[1]
    assert "version_id" not in second.exchanges[0].views[0]
    assert provider.requests[0].trip_summary["timezone"] == "Europe/Paris"
    assert provider.requests[0].trip_summary["local_today"] == datetime.now(UTC).astimezone(
        ZoneInfo("Europe/Paris")).date().isoformat()


def test_identical_calls_run_once_and_over_budget_is_rejected(setup):
    provider = Conversational(many((READ, {}), (READ, {})), answer("הנה המסלול.", 1))
    app, _ = setup(provider)
    data = chat(app, "תראה לי את המסלול").json()
    assert data["outcome"] == "answered" and data["trace"]["tool_calls"] == 1

    provider = Conversational(many((READ, {}), (WEATHER_TOOL, weather_args(relative_day="today"))), answer("x", 1))
    app, _ = setup(provider, weather_provider=Weather(), trip_dates=trip_dates(), limit=ExecutionLimits(model_calls=3, tool_calls=1))
    data = chat(app, "x").json()
    assert data["outcome"] == "failed" and data["code"] == "execution_budget"
    assert data["language"] == "en" and data["composed"] is False


def test_last_model_call_has_no_tools_and_failures_are_localized(setup):
    provider = Conversational(action(READ), answer("זה המסלול.", 1))
    app, _ = setup(provider, limit=ExecutionLimits(model_calls=2, tool_calls=4))
    data = chat(app, "תראה מסלול").json()
    assert data["outcome"] == "answered"
    assert provider.requests[0].tools and provider.requests[1].tools == []

    provider = Conversational(ExecutionFailure("provider_unavailable"))
    app, _ = setup(provider)
    data = chat(app, "מה מזג האוויר?").json()
    assert data["outcome"] == "failed" and data["language"] == "he" and "עוזר הטיולים" in data["message"]


def test_history_topic_is_open_only_in_conversational_mode(setup):
    args = profile("attraction", "Musée Central", "history")
    provider = Conversational(action(KNOWLEDGE_TOOL, args), answer(
        "זו הקדמה כללית שלא אומתה באופן עצמאי: המוזיאון ידוע באוסף שלו.", 1, language="he", basis="general"))
    app, _ = setup(provider)
    data = chat(app, "ספר לי על ההיסטוריה של Musée Central").json()
    assert data["outcome"] == "answered" and data["knowledge_basis"] == "general"
    assert data["evidence"][0]["tool"] == KNOWLEDGE_TOOL and data["evidence"][0]["status"] != "unsupported_knowledge"
    legacy = Script(action(KNOWLEDGE_TOOL, args), ModelResponse(ProviderTurn(decision=ModelDecision(
        decision="use_results", evidence=[1]))))
    app, _ = setup(legacy)
    assert chat(app, "tell me about it").json()["evidence"][0]["status"] == "unsupported_knowledge"


def test_attraction_details_report_verified_unknown_and_source(tmp_path, monkeypatch):
    from decimal import Decimal
    from backend.agents.attraction_agent import AttractionAgent
    from backend.agents.attraction_contracts import AttractionArgs
    from backend.agents.contracts import DestinationScope, TripContext
    from backend.attraction_intelligence import AttractionIntelligence, SourceFacts, VerifiedValue
    from backend.discovery_store import DiscoveryOverlay
    from backend.planning.operational_data import Admission

    identity, anchor = uuid4(), uuid4()
    overlay = DiscoveryOverlay(tmp_path / "overlay.sqlite3")
    now = datetime.now(UTC)
    record = SourceFacts(field="price", source_url="https://museum.example/tickets", retrieved_at=now,
                         refresh_after=now + timedelta(days=2),
                         values=(VerifiedValue(value=Admission(status="paid", amount=Decimal("22"), currency="EUR",
                                                               audience="adult"), evidence="Adult ticket 22 EUR"),))
    overlay.store_operational([(str(identity), "price", record.source_url, int(now.timestamp()), record.model_dump_json())])
    row = dict(poi_id="first", name="Musée Central", latitude=48.85, longitude=2.35, distance_km=0.1, category="sightseeing",
               country_code="FR", source_type=None, osm_source_id=None, wv_source_id=None, labels=["musee central"])
    poi = SimpleNamespace(name="Musée Central", latitude=48.85, longitude=2.35, key=SimpleNamespace(namespace="x", record_id="1"))
    pois = SimpleNamespace(entity_candidates=lambda *a, **k: [row])
    catalog = SimpleNamespace(lookup=lambda catalog_id, destination_id=None: poi)
    registry = SimpleNamespace(effective_id=lambda anchor: identity)
    import backend.agents.attraction_agent as module
    monkeypatch.setattr(module, "canonical_anchor", lambda key: anchor)
    agent = AttractionAgent(pois, catalog, registry, AttractionIntelligence(overlay, None))
    scope = DestinationScope("Paris", 48.85, 2.35, "FR", "Europe/Paris", "2988507")
    trip = TripContext(uuid4(), None, None, None, scope, "verified", False)
    result = asyncio.run(agent.details(None, trip, AttractionArgs(name="Musée Central", refresh=True)))
    facts = {fact.field: fact for fact in result.facts}
    assert result.status == "ok" and result.enrichment == "disabled"  # no provider: nothing live is attempted
    assert facts["price"].status == "verified" and "22" in facts["price"].summary and "EUR" in facts["price"].summary
    assert facts["price"].source_urls == ("https://museum.example/tickets",)
    assert facts["opening_hours"].status == "unknown" and facts["opening_hours"].summary is None


def test_no_destination_clarification_is_model_written(setup):
    provider = Conversational(answer("לאיזה יעד הכוונה?", decision="clarify_destination"))
    app, _ = setup(provider, destination=False, active=False)
    data = chat(app, "מה מזג האוויר?").json()
    assert data["outcome"] == "clarification" and data["code"] == "clarify_destination" and data["language"] == "he"


# ---- Conversation persistence -------------------------------------------------------------------------------------

class FakeStore:
    """In-memory stand-in that mirrors the SQL functions' semantics (see tests/sql/chat_persistence_rls.sql)."""

    last = None

    def __init__(self):
        FakeStore.last = self
        self.titles, self.rows, self.seq = {}, [], count(1)

    async def begin_turn(self, session, trip_id, thread_id, request_id, content):
        created = thread_id is None
        if created:
            thread_id = str(uuid4())
            self.titles[thread_id] = content[:60]
        elif thread_id not in self.titles:
            raise SupabaseError(404, "conversation_not_found", "Conversation not found.")
        user = next((m for m in self.rows if m["thread"] == thread_id and m["role"] == "user"
                     and m["request"] == request_id), None)
        if user is None:
            user = {"id": str(uuid4()), "seq": next(self.seq), "role": "user", "content": content,
                    "thread": thread_id, "request": request_id, "metadata": {}}
            self.rows.append(user)
        reply = next((m for m in self.rows if m["thread"] == thread_id and m["role"] == "assistant"
                      and m["request"] == request_id), None)
        return Turn(thread_id=thread_id, created_thread=created, user_message_id=user["id"], user_seq=user["seq"],
                    replay=reply is not None,
                    reply=None if reply is None else {"id": reply["id"], "seq": reply["seq"], "content": reply["content"],
                                                      "metadata": reply["metadata"]})

    async def finish_turn(self, session, trip_id, thread_id, request_id, content, metadata):
        message = {"id": str(uuid4()), "seq": next(self.seq), "role": "assistant", "content": content,
                   "thread": str(thread_id), "request": request_id, "metadata": safe_metadata(metadata)}
        self.rows.append(message)
        return SimpleNamespace(id=message["id"])

    async def history(self, session, trip_id, thread_id, before_seq):
        return tuple(HistoryMessage(m["role"], m["content"], m["metadata"].get("language")) for m in self.rows
                     if m["thread"] == str(thread_id) and m["seq"] < before_seq)[-8:]


@pytest.fixture
def stored(monkeypatch):
    monkeypatch.setattr("backend.trips.ConversationStore", FakeStore)
    return FakeStore


def test_conversation_persists_and_follow_up_uses_history(setup, stored):
    provider = Conversational(
        answer("שעות הפתיחה של Musée Central אינן מאומתות.", language="he", basis="none"),
        answer("The price is also unverified.", language="en", basis="none"),
    )
    app, _ = setup(provider)
    first = chat(app, "מה שעות הפתיחה של Musée Central?", client_request_id=str(uuid4())).json()
    assert first["thread_id"] and first["message_id"] and first["replayed"] is False
    assert provider.requests[0].history == ()
    follow = chat(app, "And how much does admission cost?", thread_id=first["thread_id"],
                  client_request_id=str(uuid4())).json()
    assert follow["language"] == "en" and follow["thread_id"] == first["thread_id"]
    history = provider.requests[1].history
    assert [(item.role, item.language) for item in history] == [("user", None), ("assistant", "he")]
    assert "Musée Central" in history[0].content
    roles = [m["role"] for m in stored.last.rows]
    assert roles == ["user", "assistant", "user", "assistant"]


def test_duplicate_request_replays_without_a_second_model_call(setup, stored):
    provider = Conversational(answer("שלום! איך אפשר לעזור?", basis="none"))
    app, _ = setup(provider)
    request_id = str(uuid4())
    first = chat(app, "שלום", client_request_id=request_id).json()
    again = chat(app, "שלום", thread_id=first["thread_id"], client_request_id=request_id).json()
    assert again["replayed"] is True and again["message"] == first["message"]
    assert len(provider.requests) == 1 and [m["role"] for m in stored.last.rows] == ["user", "assistant"]


def test_failed_run_keeps_the_user_message_and_retry_does_not_duplicate_it(setup, stored):
    provider = Conversational(ExecutionFailure("provider_unavailable"), answer("בוקר טוב.", basis="none"))
    app, _ = setup(provider)
    request_id = str(uuid4())
    failed = chat(app, "בוקר טוב", client_request_id=request_id).json()
    assert failed["outcome"] == "failed" and failed["thread_id"] and failed["message_id"] is None
    assert [m["role"] for m in stored.last.rows] == ["user"]
    retry = chat(app, "בוקר טוב", thread_id=failed["thread_id"], client_request_id=request_id).json()
    assert retry["outcome"] == "answered" and retry["replayed"] is False
    assert [m["role"] for m in stored.last.rows] == ["user", "assistant"]


def test_unknown_thread_is_not_found_and_requests_without_ids_do_not_persist(setup, stored):
    app, _ = setup(Conversational(answer("שלום", basis="none")))
    missing = chat(app, "שלום", thread_id=str(uuid4()), client_request_id=str(uuid4()))
    assert missing.status_code == 404
    ok = chat(app, "שלום").json()
    assert ok["thread_id"] is None and stored.last.rows == []
    assert chat(app, "שלום", thread_id="not-a-uuid").status_code == 422


# ---- Store HTTP contract (PostgREST emulation) -----------------------------------------------------------------

class Session:
    def __init__(self, handler, *, trip_error=None):
        self.client = httpx.AsyncClient(base_url="http://supabase.test", transport=httpx.MockTransport(handler))
        self.trip_error = trip_error

    async def trip(self, trip_id):
        if self.trip_error:
            raise self.trip_error


def test_store_calls_owner_scoped_rpcs_and_maps_authorization_errors():
    asyncio.run(store_rpc_contract())


async def store_rpc_contract():
    seen = []
    thread, message = str(uuid4()), str(uuid4())

    def handler(request):
        seen.append((request.method, request.url.path, json.loads(request.content) if request.content else None))
        if request.url.path.endswith("chat_begin_turn"):
            return httpx.Response(200, json={"thread_id": thread, "created_thread": True, "user_message_id": message,
                                             "user_seq": 1, "replay": False, "reply": None})
        return httpx.Response(400, json={"code": "42501", "message": "Conversation not found"})

    session = Session(handler)
    trip = uuid4()
    turn = await ConversationStore().begin_turn(session, trip, None, str(uuid4()), "שלום")
    assert str(turn.thread_id) == thread
    body = seen[0][2]
    assert set(body) == {"p_trip_id", "p_thread_id", "p_request_id", "p_content"}  # no user id is ever sent
    with pytest.raises(SupabaseError) as error:
        await ConversationStore().finish_turn(session, trip, UUID(thread), str(uuid4()), "x", {})
    assert error.value.status == 404


def test_messages_are_paginated_filtered_and_trip_scoped():
    asyncio.run(message_pages())


async def message_pages():
    thread = uuid4()
    rows = [{"id": str(uuid4()), "seq": seq, "role": "user" if seq % 2 else "assistant", "content": f"m{seq}",
             "created_at": "2026-12-19T10:00:00+00:00", "metadata": {"outcome": "answered", "request_id": "x", "secret": "s"}}
            for seq in (9, 8, 7)]

    def handler(request):
        params = request.url.params
        assert params["trip_id"].startswith("eq.") and params["thread_id"] == f"eq.{thread}"
        assert params["role"] == "in.(user,assistant)" and params["order"] == "seq.desc" and params["limit"] == "3"
        return httpx.Response(200, json=rows)

    page = await ConversationStore().messages(Session(handler), uuid4(), thread, 2, None)
    assert [item.seq for item in page.items] == [8, 9] and page.next_before_seq == 8
    assert all(set(item.metadata) == {"outcome", "request_id"} for item in page.items)  # secret key dropped
    foreign = Session(handler, trip_error=SupabaseError(404, "trip_not_found", "Trip not found."))
    with pytest.raises(SupabaseError) as error:
        await ConversationStore().messages(foreign, uuid4(), thread, 2, None)
    assert error.value.status == 404


def test_unfinished_model_answer_falls_back_to_verified_tool_results(setup):
    provider = Conversational(action(READ), ExecutionFailure("invalid_model_output"))
    app, _ = setup(provider)
    data = chat(app, "תראה לי את המסלול").json()
    assert data["outcome"] == "answered" and data["code"] == "invalid_model_output" and data["composed"] is False
    assert data["evidence"][0]["tool"] == READ and data["message"].strip()
    # Without any tool result there is nothing to show, so the request fails plainly.
    app, _ = setup(Conversational(ExecutionFailure("invalid_model_output")))
    assert chat(app, "שלום").json()["outcome"] == "failed"
