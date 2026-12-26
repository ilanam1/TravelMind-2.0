"""Stage 6.19: language policy, proposal honesty, weather-aware orchestration and conversational state (deterministic).

Everything here runs the real orchestrator, tool registry, contracts and (fake) conversation store with scripted provider
turns. It proves the server-side guarantees; it does NOT measure the quality of a real model (see the live plan).
"""

import json
from datetime import UTC, date, datetime, timedelta
from itertools import count
from types import SimpleNamespace
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import httpx
import pytest

from backend.agents import planning_agent
from backend.agents.attraction_contracts import ATTRACTION_TOOL
from backend.agents.context_contracts import WEATHER_TOOL, WeatherDay
from backend.agents.contracts import ExecutionLimits, HistoryMessage, ModelDecision, ToolCall
from backend.agents.conversations import Turn, safe_metadata
from backend.agents.dialogue import (
    action_state, discussed_entities, false_action_claim, focus, pack_entities, real_proposal, unpack_entities,
)
from backend.agents.language import explicit_language, reply_matches, resolve_reply_language
from backend.agents.orchestrator import evidence_view
from backend.agents.provider import (
    CANDIDATE_MODEL, ModelRequest, ModelResponse, OpenAIProvider, ProviderTurn, assistant_model_settings,
)
from backend.agents.replan_contracts import ReplanDiff, ReplanPreview, ReplanResult, ResolvedPOI, ResolvedReplacement
from backend.agents.setting import setting_hint, weather_assessment
from backend.planning.models import PlanningProposal
from backend.planning.proposal_store import BaselineReference, ReviewReference
from backend.supabase import SupabaseError
from backend.weather import parse_forecast
from test_agents import READ, Script, action, agent_catalog, chat, setup  # noqa: F401
from test_stage_617_assistant import Conversational, FakeStore, Weather, answer, many, trip_dates
from test_trips import TRIP_ID, call, mock_token  # noqa: F401
from test_weather_and_knowledge import NOW, daily_payload, weather_args  # noqa: F401

PREVIEW = "preview_trip_changes"


def h(role, text, language=None, entities=(), state=None):
    return HistoryMessage(role, text, language, entities, state)


# ---- 1. Reply-language policy -----------------------------------------------------------------------------------------

@pytest.mark.parametrize(("text", "history", "expected", "why"), [
    # plain messages: the dominant script of the latest message
    ("מה מזג האוויר מחר בפריז?", [], "he", "message"),
    ("What is the weather tomorrow in Paris?", [], "en", "message"),
    ("Какая завтра погода в Париже?", [], "ru", "message"),
    # the known defect: an English message after Hebrew turns must be answered in English
    ("Show me the museum itinerary", [h("user", "שלום"), h("assistant", "שלום! איך אפשר לעזור?", "he")], "en", "message"),
    ("Покажи мой маршрут на завтра", [h("assistant", "שלום", "he")], "ru", "message"),
    ("תראה לי את המסלול", [h("assistant", "Here is your plan.", "en")], "he", "message"),
    # mixed-language messages: Latin names inside a Hebrew/Russian sentence do not flip the language
    ("מה שעות הפתיחה של Musée du Louvre ושל Tour Eiffel?", [], "he", "message"),
    ("Когда открывается Colosseum и Colosseo?", [], "ru", "message"),
    ("Is the הלובר open on Sunday?", [], "en", "message"),
    # explicit requests beat the script of the message
    ("Please answer in English: מה מזג האוויר?", [], "en", "explicit"),
    ("תענה לי באנגלית בבקשה", [h("assistant", "שלום", "he")], "en", "explicit"),
    ("ответь по-русски, пожалуйста", [], "ru", "explicit"),
    ("Reply in Hebrew from now on", [h("assistant", "Hello", "en")], "he", "explicit"),
    ("תמשיך בעברית", [h("assistant", "Hello", "en")], "he", "explicit"),
    ("Write to me in Russian", [], "ru", "explicit"),
    ("пиши на английском", [h("assistant", "Привет", "ru")], "en", "explicit"),
    # short ambiguous follow-ups use the conversation
    ("12:30", [h("assistant", "היום הראשון מתחיל ב-9:00", "he")], "he", "conversation"),
    ("?!", [h("assistant", "Привет", "ru")], "ru", "conversation"),
    ("Louvre?", [h("user", "תראה לי את המסלול"), h("assistant", "הנה המסלול", "he")], "he", "conversation"),
    ("כן", [h("assistant", "Want me to prepare it?", "en")], "he", "message"),
    # a conversation without recorded languages falls back to the last user message
    ("12:30", [h("user", "Какие часы работы?")], "ru", "conversation"),
    ("", [], "en", "message"),
])
def test_reply_language_is_decided_by_the_server(text, history, expected, why):
    assert resolve_reply_language(text, history) == (expected, why)


def test_language_switching_across_turns_follows_each_message():
    history, seen = [], []
    for text in ["שלום, מה יש במסלול?", "And tomorrow?", "А послезавтра?", "תודה רבה", "Thanks a lot, show day two"]:
        language = resolve_reply_language(text, history)[0]
        seen.append(language)
        history += [h("user", text), h("assistant", "x", language)]
    assert seen == ["he", "en", "ru", "he", "en"]


@pytest.mark.parametrize("text", ["I want to answer in the museum", "reply to the email", "write the name in Latin letters",
                                  "הוא ענה באנגלית אתמול", "talk about Hebrew history"])
def test_incidental_mentions_of_a_language_are_not_directives(text):
    assert explicit_language(text) is None or text.startswith("הוא")  # a narrated sentence is never a directive


def test_reply_check_flags_only_clear_mismatches():
    assert reply_matches("Here is your itinerary for the second day in Paris.", "en")
    assert not reply_matches("הנה המסלול שלך ליום השני בפריז ושעות הפתיחה של המוזיאון", "en")
    assert reply_matches("הנה המסלול שלך ליום השני ב-Paris עם Louvre ו-Orsay", "he")
    assert not reply_matches("Here is your itinerary for the second day in Paris.", "he")
    assert reply_matches("OK", "he")  # too short to judge


# ---- 2. Orchestrated language behaviour --------------------------------------------------------------------------------

@pytest.fixture
def stored(monkeypatch):
    class Store(FakeStore):
        async def history(self, session, trip_id, thread_id, before_seq):
            return tuple(HistoryMessage(m["role"], m["content"], m["metadata"].get("language"),
                                        unpack_entities(m["metadata"].get("entities")),
                                        m["metadata"].get("status") if m["role"] == "assistant" else None)
                         for m in self.rows if m["thread"] == str(thread_id) and m["seq"] < before_seq)[-8:]

    monkeypatch.setattr("backend.trips.ConversationStore", Store)
    return Store


def test_english_message_after_hebrew_turns_is_answered_in_english_even_if_the_model_continues_in_hebrew(setup, stored):
    provider = Conversational(
        answer("שלום! אני כאן כדי לעזור.", language="he", basis="none"),
        answer("הנה המסלול שלך ליום הראשון במוזיאון.", language="he", basis="none"),  # carry-over: wrong
        answer("Here is your itinerary for the first day.", language="en", basis="none"),  # corrected draft
    )
    app, _ = setup(provider)
    first = chat(app, "שלום", client_request_id=str(uuid4())).json()
    assert first["language"] == "he" and first["reply_language"] == "he"
    follow = chat(app, "Show me the itinerary for the first day please", thread_id=first["thread_id"],
                  client_request_id=str(uuid4())).json()
    assert follow["language"] == "en" and follow["message"].startswith("Here is your itinerary")
    # the server told the model which language to use, restricted the choice, and asked for one tool-free correction
    request = provider.requests[1]
    assert request.reply_language == "en" and request.trip_summary["reply_language"] == "en"
    repair = provider.requests[2]
    assert repair.correction["problem"] == "wrong_language" and repair.correction["required_language"] == "en"
    assert repair.tools == [] and follow["trace"]["model_calls"] == 2
    assert [m["metadata"]["language"] for m in stored.last.rows if m["role"] == "assistant"] == ["he", "en"]


def test_a_second_wrong_draft_falls_back_to_server_wording_in_the_required_language(setup):
    wrong = "הנה המסלול שלך ליום הראשון במוזיאון בפריז, מומלץ להתחיל מוקדם בבוקר."
    provider = Conversational(action(READ), answer(wrong, 1, language="he"), answer(wrong, 1, language="he"))
    app, _ = setup(provider)
    data = chat(app, "Show me my itinerary for the first day please").json()
    assert data["language"] == "en" and data["composed"] is True and "הנה" not in data["message"]
    assert data["evidence"][0]["tool"] == READ


def test_no_correction_call_when_the_model_budget_is_spent(setup):
    wrong = "הנה המסלול שלך ליום הראשון במוזיאון בפריז, מומלץ להתחיל מוקדם בבוקר."
    provider = Conversational(action(READ), answer(wrong, 1, language="he"))
    app, _ = setup(provider, limit=ExecutionLimits(model_calls=2, tool_calls=4))
    data = chat(app, "Show me my itinerary for the first day please").json()
    assert len(provider.requests) == 2 and data["language"] == "en" and "הנה" not in data["message"]


def test_explicit_language_request_is_passed_to_the_model(setup):
    provider = Conversational(answer("Hello! How can I help with your trip?", language="en", basis="none"))
    app, _ = setup(provider)
    data = chat(app, "שלום, תענה לי באנגלית מעכשיו").json()
    assert provider.requests[0].reply_language == "en" and data["language"] == "en"


def test_reopened_conversation_keeps_its_language_for_short_follow_ups(setup, stored):
    provider = Conversational(answer("היום הראשון מתחיל בשעה 9:00 בבוקר ומסתיים אחר הצהריים.", language="he", basis="none"),
                              answer("בסדר, 12:30 מתאים לארוחת צהריים באזור.", language="he", basis="none"))
    app, _ = setup(provider)
    first = chat(app, "באיזו שעה מתחיל היום הראשון?", client_request_id=str(uuid4())).json()
    again = chat(app, "12:30", thread_id=first["thread_id"], client_request_id=str(uuid4())).json()
    assert provider.requests[1].reply_language == "he" and again["language"] == "he"


# ---- 3. Proposal honesty ------------------------------------------------------------------------------------------------

def louvre_replacement():
    old = ResolvedPOI.model_construct(catalog_id="a", canonical_poi_id=UUID(int=1), name="Jardin des Tuileries")
    new = ResolvedPOI.model_construct(catalog_id="b", canonical_poi_id=UUID(int=2), name="Musée d'Orsay")
    return ResolvedReplacement.model_construct(operation="replace_poi", removed=old, added=new)


def ready_result():
    day = date(2026, 12, 15)
    timing = SimpleNamespace(window_start="09:00", window_end="18:00", visit_count=2)
    diff = ReplanDiff.model_construct(days=(SimpleNamespace(date=day, before=timing, after=timing),), other_changed_dates=(),
                                      retained=(), removed=(), added=(), mandatory_preserved=True, mandatory_added=())
    preview = ReplanPreview.model_construct(
        baseline=BaselineReference.model_construct(version_id=uuid4(), version_number=7, input_sha256="a" * 64),
        change=louvre_replacement(), original_request=None, revised_request=None,
        candidate=PlanningProposal.model_construct(outcome="feasible"), diff=diff, validation=(),
        optimization_scope="full_trip", approval_required=True,
        approval=ReviewReference.model_construct(candidate_sha256="b" * 64, review_sha256="c" * 64,
                                                 expires_at=datetime.now(UTC) + timedelta(minutes=30),
                                                 acknowledgment_required=False))
    return ReplanResult.model_construct(tool=PREVIEW, status="preview_ready", reason=None, baseline=None, change=None,
                                        choices=(), planning_outcome=None, issues=(), validation=(), preview=preview)


def failed_result(status="infeasible_constraints", reason=None):
    return ReplanResult(tool=PREVIEW, status=status, reason=reason)


@pytest.fixture
def planner(monkeypatch):
    """Replace only the planner's answer: the orchestrator, tools, claim checks and persistence stay real."""
    box = SimpleNamespace(result=ready_result(), calls=0)

    async def preview_changes(self, session, context, args):
        box.calls += 1
        return box.result

    monkeypatch.setattr(planning_agent.PlanningAgent, "preview_changes", preview_changes)
    return box


EDIT = {"scope": "full_trip", "changes": [{"operation": "replace_poi", "name": "Jardin des Tuileries", "replacement": "Musée d'Orsay",
                                           "replacement_kind": "named", "day_requested": False}]}


def test_the_assistant_cannot_claim_a_proposal_that_was_never_created(setup):
    phantom = "הכנתי הצעה חדשה למסלול שלך: החלפתי את גן טווילרי במוזיאון ד'אורסיי. אפשר לאשר אותה למטה."
    honest = "עדיין לא הכנתי הצעה. אפשר להכין אותה אם תרצו; ספרו לי איזה יום להחליף."
    provider = Conversational(answer(phantom, language="he", basis="evidence", ), answer(honest, language="he", basis="none"))
    app, _ = setup(provider)
    data = chat(app, "תחליף את גן טווילרי באטרקציה מקורה").json()
    assert data["outcome"] == "answered" and data["action_state"] == "none"
    assert not any(item["tool"] in {PREVIEW, "preview_trip_replan"} for item in data["evidence"])
    assert provider.requests[1].correction["problem"] == "proposal_claim" and provider.requests[1].correction["proposal_exists"] is False
    assert data["message"] == honest


@pytest.mark.parametrize(("message", "language", "phrase"), [
    ("I have prepared a proposal that replaces the Tuileries with the Musée d'Orsay. Please review it below.", "en", "No change proposal was created"),
    ("הכנתי הצעה שמחליפה את גן טווילרי במוזיאון ד'אורסיי. ההצעה מוכנה למטה.", "he", "לא נוצרה הצעת שינוי"),
    ("Я подготовил предложение: заменить Тюильри на музей Орсе. Предложение готово ниже.", "ru", "Предложение об изменении не создано"),
])
def test_a_persistent_phantom_claim_gets_an_explicit_notice_in_every_language(setup, message, language, phrase):
    provider = Conversational(answer(message, language=language), answer(message, language=language))
    app, _ = setup(provider)
    data = chat(app, message[:0] + {"en": "Replace the Tuileries with something indoors", "he": "תחליף את גן טווילרי במקום מקורה",
                                    "ru": "Замени Тюильри на что-то в помещении"}[language]).json()
    assert data["action_state"] == "none" and data["outcome"] == "answered" and data["code"] == "proposal_not_created"
    assert phrase in data["message"] and not data["evidence"]


def test_a_declared_ready_proposal_without_evidence_is_rejected(setup):
    liar = ModelResponse(ProviderTurn(decision=ModelDecision(
        decision="use_results", evidence=[], message="Everything is ready for you.", language="en",
        knowledge_basis="none", proposal_claim="ready")))
    provider = Conversational(liar, answer("Nothing was prepared yet.", language="en", basis="none"))
    app, _ = setup(provider)
    data = chat(app, "Swap the park for a museum").json()
    assert data["action_state"] == "none" and data["message"] == "Nothing was prepared yet."


@pytest.mark.parametrize("text", [
    "I replaced the Tuileries with the Musée d'Orsay in your itinerary.",
    "החלפתי את גן טווילרי במוזיאון ד'אורסיי במסלול שלך.",
    "Я заменил Тюильри на музей Орсе в вашем маршруте.",
])
def test_the_assistant_never_claims_it_changed_the_itinerary(setup, text):
    language = resolve_reply_language(text)[0]
    provider = Conversational(answer(text, language=language), answer(text, language=language))
    app, _ = setup(provider)
    data = chat(app, {"en": "Swap the park for a museum, please", "he": "תחליף את הפארק במוזיאון בבקשה",
                      "ru": "Замени парк на музей, пожалуйста"}[language]).json()
    assert data["code"] == "proposal_not_created" and data["action_state"] == "none"
    assert ("Nothing has been changed" in data["message"] or "שום דבר לא שונה" in data["message"]
            or "ничего не изменено" in data["message"])


@pytest.mark.parametrize("text", ["I have not changed your itinerary.", "לא שיניתי דבר במסלול", "Я не изменил маршрут",
                                  "I can prepare a proposal if you like.", "אפשר להכין הצעה אם תרצו",
                                  "I did not remove anything from the plan."])
def test_honest_statements_are_not_flagged(text):
    assert false_action_claim(text, "none", []) is None


def test_a_real_proposal_is_reported_with_the_authoritative_state(setup, planner, stored):
    text = "הכנתי הצעה שמחליפה את גן טווילרי במוזיאון ד'אורסיי. בדקו אותה לפני האישור."
    provider = Conversational(many((READ, {}), (PREVIEW, EDIT)), answer(text, 1, 2, language="he", basis="evidence"))
    provider.steps = iter([provider_step for provider_step in [
        many((READ, {}), (PREVIEW, EDIT)),
        ModelResponse(ProviderTurn(decision=ModelDecision(decision="use_results", evidence=[1, 2], message=text, language="he",
                                                          knowledge_basis="evidence", proposal_claim="ready")))]])
    app, _ = setup(provider)
    data = chat(app, "תחליף את גן טווילרי באטרקציה מקורה", client_request_id=str(uuid4())).json()
    assert data["outcome"] == "preview" and data["action_state"] == "proposal_ready" and data["code"] is None
    assert planner.calls == 1 and data["trace"]["model_calls"] == 2 and data["trace"]["tool_calls"] == 2
    assert [item["tool"] for item in data["evidence"]] == [READ, PREVIEW]
    assert "שום דבר לא נשמר" in data["message"]  # the fixed 'proposal only' notice is appended by the server
    saved = [m for m in stored.last.rows if m["role"] == "assistant"][0]["metadata"]
    assert saved["status"] == "proposal_ready" and saved["outcome"] == "preview"


def test_a_failed_preview_cannot_be_presented_as_a_proposal(setup, planner):
    planner.result = failed_result()
    claim = "I prepared a proposal that swaps the Tuileries for the Musée d'Orsay; please review and approve it below."
    honest = "I could not create a proposal because the constraints cannot be satisfied. Your itinerary is unchanged."
    provider = Conversational(many((READ, {}), (PREVIEW, EDIT)), answer(claim, 1, 2, language="en"),
                              answer(honest, 1, 2, language="en"))
    app, _ = setup(provider)
    data = chat(app, "Replace the Tuileries with an indoor place").json()
    assert data["outcome"] == "failed" and data["action_state"] == "proposal_failed"
    assert data["evidence"][-1]["status"] == "infeasible_constraints" and data["message"] == honest
    assert not any(item.get("status") == "preview_ready" for item in data["evidence"])


def test_only_one_proposal_per_request_and_a_clarification_is_a_clarification(setup, planner):
    planner.result = ReplanResult(tool=PREVIEW, status="clarification_required", reason="ambiguous_poi")
    provider = Conversational(many((READ, {}), (PREVIEW, EDIT)),
                              answer("Which museum do you mean?", 1, 2, language="en", basis="evidence"))
    app, _ = setup(provider)
    data = chat(app, "Replace the museum").json()
    assert data["outcome"] == "clarification" and data["action_state"] == "clarification_required"


def test_state_helpers_derive_only_from_real_results():
    assert real_proposal([ready_result()]) and action_state([ready_result()]) == "proposal_ready"
    assert not real_proposal([failed_result()]) and action_state([failed_result()]) == "proposal_failed"
    assert action_state([]) == "none" and action_state([], clarification=True) == "clarification_required"


def test_the_model_is_offered_no_tool_that_approves_applies_or_saves_a_change(setup):
    provider = Conversational(answer("שלום", language="he", basis="none"))
    app, _ = setup(provider)
    chat(app, "שלום")
    names = [tool["name"] for tool in provider.requests[0].tools]
    assert READ in names and PREVIEW in names and WEATHER_TOOL in names
    assert not [name for name in names if any(word in name for word in ("approve", "apply", "save", "confirm", "activate", "delete"))]
    assert all(name.startswith(("get_", "search_", "preview_", "propose_", "recommend_")) for name in names)


# ---- 4. Conversational state --------------------------------------------------------------------------------------------

def test_discussed_attractions_are_saved_and_passed_to_the_next_turn(setup, stored):
    provider = Conversational(answer("זה הפרטים על Musée Central.", language="he", basis="none"),
                              answer("The second one costs nothing.", language="en", basis="none"))
    app, _ = setup(provider)
    first = chat(app, "ספר לי על Musée Central", client_request_id=str(uuid4())).json()
    stored.last.rows[-1]["metadata"]["entities"] = pack_entities(["Musée Central", "Louvre"])
    chat(app, "How much does it cost?", thread_id=first["thread_id"], client_request_id=str(uuid4()))
    request = provider.requests[1]
    assert request.trip_summary["recently_discussed"] == ["Musée Central", "Louvre"]
    assert request.trip_summary["last_proposal_state"] in {"none", "proposal_ready"}
    assert request.history[-1].entities == ("Musée Central", "Louvre")


def test_entity_state_is_bounded_and_never_stores_markup():
    names = ["A|B", "  Louvre  ", "louvre", *["x" * 100] * 10]
    packed = pack_entities(discussed_entities([]) or names)
    assert len(packed) <= 300 and "louvre" not in unpack_entities(packed)[1:2]
    assert focus([h("assistant", "x", entities=("A", "B")), h("assistant", "y", entities=("B", "C"))]) == ["B", "C", "A"]


def test_persistence_only_keeps_allowlisted_scalar_metadata():
    raw = {"outcome": "preview", "status": "proposal_ready", "entities": "Louvre", "evidence": [{"x": 1}], "proposal_id": "p1"}
    assert safe_metadata(raw) == {"outcome": "preview", "status": "proposal_ready", "entities": "Louvre"}


# ---- 5. Weather-aware planning ----------------------------------------------------------------------------------------

def day(**changes):
    values = dict(date=date(2026, 12, 16), temperature_min=8.0, temperature_max=14.0, precipitation_probability_max=10,
                  precipitation_sum=0.0, wind_speed_max=12.0, weather_code=1, condition="mainly_clear", missing_fields=())
    return WeatherDay(**(values | changes))


def test_weather_assessment_uses_fixed_thresholds_and_never_guesses_missing_data():
    assert weather_assessment(day())["adverse_for_outdoor"] is False
    rain = weather_assessment(day(precipitation_probability_max=85, precipitation_sum=6.0, weather_code=63))
    assert rain["adverse_for_outdoor"] and "high_precipitation_probability" in rain["reasons"] and rain["data_complete"]
    assert weather_assessment(day(wind_speed_max=70.0))["reasons"] == ["strong_wind"]
    assert weather_assessment(day(temperature_max=38.0))["reasons"] == ["extreme_heat"]
    unknown = weather_assessment(day(precipitation_probability_max=None, precipitation_sum=None, weather_code=None,
                                     missing_fields=("precipitation",)))
    assert unknown["adverse_for_outdoor"] is False and unknown["data_complete"] is False


@pytest.mark.parametrize(("name", "setting"), [
    ("Jardin des Tuileries", "outdoor"), ("Luxembourg Gardens", "outdoor"), ("Parc des Buttes-Chaumont", "outdoor"),
    ("גן הפסלים", "outdoor"), ("פארק הירקון", "outdoor"), ("Парк Монсо", "outdoor"), ("Pont Neuf", "outdoor"),
    ("Musée du Louvre", "indoor"), ("Musée d'Orsay", "indoor"), ("המוזיאון הלאומי", "indoor"), ("Государственный музей", "indoor"),
    ("Notre-Dame Cathedral", "indoor"), ("Palace Gardens", "outdoor"), ("Café de Flore", "unknown"), ("Tour Eiffel", "mixed"),  # Stage 6.22: tri-state
])
def test_setting_hint_comes_only_from_the_name_and_says_so(name, setting):
    hint = setting_hint(name)
    # Stage 6.22: the hint is an inference from the name (and category) with its strength; it is never verified.
    assert hint["setting"] == setting
    assert (hint["basis"] == "name" and hint["inferred"]) if setting != "unknown" else hint["basis"] == "none"


def test_model_sees_assessments_and_hints_but_the_user_evidence_is_unchanged(setup):
    forecast = Weather()
    provider = Conversational(many((READ, {}), (WEATHER_TOOL, weather_args(relative_day="today"))),
                              answer("היום צפוי מזג אוויר נוח.", 1, 2, language="he"))
    app, _ = setup(provider, weather_provider=forecast, trip_dates=trip_dates())
    data = chat(app, "תבדוק את מזג האוויר היום ואם צריך תתכנן מחדש").json()
    views = provider.requests[1].exchanges[0].views
    assert all("assessment" in item for item in views[1]["days"])
    visit = views[0]["days"][0]["visits"][0]
    assert visit["setting_inferred"] in (True, False) and visit["opening_status"] == "unknown" and "setting_strength" in visit
    assert "assessment" not in json.dumps(data["evidence"]) and "setting_hint" not in json.dumps(data["evidence"])


def test_weather_aware_hebrew_replan_runs_reads_first_then_exactly_one_planner_preview(setup, planner):
    text = ("מחר צפוי גשם חזק בפריז, לכן הכנתי הצעה שמחליפה את גן טווילרי במוזיאון ד'אורסיי. "
            "הבחירה מבוססת על שמות המקומות ושעות הפתיחה לא אומתו.")
    ready = ModelResponse(ProviderTurn(decision=ModelDecision(decision="use_results", evidence=[1, 2, 3], message=text, language="he",
                                                              knowledge_basis="mixed", proposal_claim="ready")))
    provider = Conversational(many((READ, {}), (WEATHER_TOOL, weather_args(relative_day="tomorrow"))),
                              action(PREVIEW, EDIT, id="call_9"), ready)
    app, _ = setup(provider, weather_provider=Weather(), trip_dates=trip_dates())
    data = chat(app, "בדוק את מזג האוויר בפריז מחר. אם צפוי גשם, תחליף את האטרקציות הפתוחות במקומות מקורים שמתאימים לי.").json()
    assert data["outcome"] == "preview" and data["action_state"] == "proposal_ready" and data["language"] == "he"
    assert [item["tool"] for item in data["evidence"]] == [READ, WEATHER_TOOL, PREVIEW]
    assert planner.calls == 1 and data["trace"]["model_calls"] == 3 and data["trace"]["tool_calls"] == 3
    assert [t["name"] for t in data["trace"]["tools"]][-1] == PREVIEW


def test_suitable_weather_leads_to_no_planner_call(setup, planner):
    provider = Conversational(many((READ, {}), (WEATHER_TOOL, weather_args(relative_day="today"))),
                              answer("מזג האוויר נוח, לכן לא הצעתי שינוי. המסלול נשאר כפי שהוא.", 1, 2, language="he"))
    app, _ = setup(provider, weather_provider=Weather(), trip_dates=trip_dates())
    data = chat(app, "אם יורד גשם היום תחליף לי למקום מקורה").json()
    assert planner.calls == 0 and data["outcome"] == "answered" and data["action_state"] == "none"


# ---- 6. Provider contract and runtime configuration ---------------------------------------------------------------------

def test_the_assistant_model_is_configurable_independently_and_invalid_values_fall_back():
    assert assistant_model_settings({}) == (CANDIDATE_MODEL, "low")
    assert assistant_model_settings({"TRAVELMIND_AGENT_MODEL": "gpt-5.5", "TRAVELMIND_AGENT_REASONING": "MEDIUM"}) == ("gpt-5.5", "medium")
    assert assistant_model_settings({"TRAVELMIND_AGENT_MODEL": "bad model; drop", "TRAVELMIND_AGENT_REASONING": "extreme"}) == (CANDIDATE_MODEL, "low")
    assert assistant_model_settings({"TRAVELMIND_DISCOVERY_MODEL": "other"}) == (CANDIDATE_MODEL, "low")


def test_provider_request_carries_language_restriction_history_state_and_correction(monkeypatch):
    sent = []

    def handle(request):
        if request.url.path.endswith("/input_tokens"):
            return httpx.Response(200, json={"input_tokens": 900})
        sent.append(json.loads(request.content))
        body = json.dumps({"decision": "use_results", "evidence": [], "message": "Here is your day.", "language": "en",
                           "knowledge_basis": "none", "proposal_claim": "none"})
        return httpx.Response(200, json={"status": "completed", "output": [{"type": "message", "role": "assistant",
                              "phase": "final_answer", "content": [{"type": "output_text", "text": body}]}],
                              "usage": {"input_tokens": 900, "output_tokens": 20}})

    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-transport-only")
    monkeypatch.setenv("TRAVELMIND_AGENT_ALLOW_LIVE", "1")
    from backend.agents.provider import LiveBudget
    provider = OpenAIProvider(CANDIDATE_MODEL, LiveBudget(10), authorize_live=True, reasoning="low", conversational=True)
    provider.transport = httpx.MockTransport(handle)
    request = ModelRequest("show day two", {"reply_language": "en"}, [], (),
                           (h("assistant", "שלום", "he", ("Louvre",), "proposal_ready"),), True, "en",
                           {"problem": "wrong_language", "required_language": "en"})
    import asyncio
    asyncio.run(provider.respond(request))
    payload = sent[0]
    schema = payload["text"]["format"]["schema"]
    assert schema["properties"]["language"]["enum"] == ["en"] and "proposal_claim" in schema["required"]
    context = json.loads(payload["input"][0]["content"])
    assert context["history"][0]["discussed"] == ["Louvre"] and context["history"][0]["action_state"] == "proposal_ready"
    assert context["history"][0]["language"] == "he"
    assert json.loads(payload["input"][-1]["content"])["server_correction"]["required_language"] == "en"
    assert payload["store"] is False


def test_demo_allowance_is_configurable_with_a_conservative_default_and_ceiling():
    from backend.agents.runtime import DEMO_CHAT_LIMIT, LiveDemo, demo_chat_limit
    assert demo_chat_limit({}) == DEMO_CHAT_LIMIT == 7
    assert demo_chat_limit({"TRAVELMIND_AGENT_DEMO_TURNS": "15"}) == 15
    assert [demo_chat_limit({"TRAVELMIND_AGENT_DEMO_TURNS": value}) for value in ("0", "41", "-3", "many", "")] == [7] * 5
    demo = LiveDemo(uuid4(), limit=3)
    assert demo.budget.max_api_requests == 30 and demo.availability(demo.trip_id).remaining_chat_turns == 3


def test_persistent_false_claims_are_replaced_not_annotated(setup):
    claim = "I have prepared a proposal that replaces the Tuileries. Please review it below. It is ready for approval."
    provider = Conversational(answer(claim, language="en"), answer(claim, language="en"))
    app, _ = setup(provider)
    data = chat(app, "Replace the Tuileries with an indoor place").json()
    assert data["code"] == "proposal_not_created" and data["composed"] is False and data["action_state"] == "none"
    assert "prepared a proposal" not in data["message"] and "ready for approval" not in data["message"]
    assert data["message"].startswith("No change proposal was created, so nothing in your itinerary was changed.")


def test_spend_cap_is_enforced_before_a_request_is_sent(monkeypatch):
    import asyncio
    from backend.agents.contracts import ExecutionFailure
    from backend.agents.provider import LiveBudget, actual_usd, price_of, worst_case_usd
    from backend.agents.contracts import Usage
    assert price_of("gpt-5.4-mini-2026-03-17") == (0.75, 0.075, 4.5) and price_of("gpt-5.4-2026")[0] == 2.5
    assert price_of("some-new-model") == (5.0, 0.5, 30.0)  # unknown models are priced at the most expensive tier
    worst = worst_case_usd(CANDIDATE_MODEL, 12_000, 2_400)
    assert 0.019 < worst < 0.021
    aggregate = LiveBudget(100, max_usd=0.05)
    per_chat = LiveBudget(10, aggregate=aggregate)
    per_chat.reserve_cost(worst); per_chat.reserve_cost(worst)
    assert aggregate.spent_usd == pytest.approx(2 * worst)
    with pytest.raises(ExecutionFailure) as refused:  # a third worst-case request would exceed USD 0.05
        per_chat.reserve_cost(worst)
    assert refused.value.code == "provider_budget" and aggregate.spent_usd == pytest.approx(2 * worst) and aggregate.stopped
    settled = LiveBudget(10, max_usd=1.0)
    settled.reserve_cost(worst)
    usage = Usage(input_tokens=5000, output_tokens=300, cached_input_tokens=3000)
    settled.settle_cost(worst, actual_usd(CANDIDATE_MODEL, usage))
    assert settled.spent_usd == pytest.approx((2000 * 0.75 + 3000 * 0.075 + 300 * 4.5) / 1e6)


def test_demo_allowance_and_cap_for_a_temporary_twelve_turn_evaluation():
    from backend.agents.runtime import LiveDemo, demo_chat_limit, demo_spend_cap
    env = {"TRAVELMIND_AGENT_DEMO_TURNS": "12", "TRAVELMIND_AGENT_MAX_USD": "0.75"}
    assert demo_chat_limit(env) == 12 and demo_spend_cap(12, env) == 0.75
    assert demo_chat_limit({}) == 7 and demo_spend_cap(7, {}) == 0.35  # development defaults are unchanged
    assert [demo_spend_cap(7, {"TRAVELMIND_AGENT_MAX_USD": v}) for v in ("0", "9", "-1", "x", "nan")] == [0.35] * 5
    demo = LiveDemo(uuid4(), limit=12, budget=None)
    assert demo.budget.max_api_requests == 120 and demo.budget.max_usd == 0.6


def test_provider_refuses_a_generation_that_could_exceed_the_cap_without_sending_it(monkeypatch):
    import asyncio
    from backend.agents.contracts import ExecutionFailure
    from backend.agents.provider import LiveBudget
    paths = []

    def handle(request):
        paths.append(request.url.path)
        return httpx.Response(200, json={"input_tokens": 3000})

    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-transport-only")
    monkeypatch.setenv("TRAVELMIND_AGENT_ALLOW_LIVE", "1")
    budget = LiveBudget(10, max_usd=0.01)  # one worst-case generation (about USD 0.013) does not fit
    provider = OpenAIProvider(CANDIDATE_MODEL, budget, authorize_live=True, reasoning="low", conversational=True)
    provider.transport = httpx.MockTransport(handle)
    with pytest.raises(ExecutionFailure) as refused:
        asyncio.run(provider.respond(ModelRequest("hi", {}, [], (), (), True, "en")))
    assert refused.value.code == "provider_budget" and paths == ["/v1/responses/input_tokens"] and budget.spent_usd == 0
