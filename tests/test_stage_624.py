"""Stage 6.24 regression tests (deterministic; scripted providers, mocked planner, no network, no paid request).

Issue 1: duplicate recommendations.  Issues 4/5: final action state and proposal tracing.  Issue 6: multilingual consistency.
Issue 7: mandatory / optional attractions in weather-aware replanning.  Issues 2/3: wording contracts.
Offline tests prove the server-side guarantees; they do NOT prove how a real model behaves (see STAGE_6_24_MANUAL_ACCEPTANCE.md).
"""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from backend.agents import planning_agent
from backend.agents.contracts import ModelDecision
from backend.agents.dialogue import (
    action_state, downgraded, proposal_trace, real_proposal, reconcile_evidence, request_kinds, valid_proposal,
)
from backend.agents.orchestrator import conversational_outcome
from backend.agents.personalization_contracts import PreferenceResult
from backend.agents.provider import ModelResponse, ProviderTurn
from backend.agents.replan_contracts import ReplanResult
from test_agents import READ, action, agent_catalog, chat, setup  # noqa: F401
from test_stage_617_assistant import Conversational, FakeStore, answer, many
from test_stage_619_assistant import EDIT, PREVIEW, failed_result, ready_result
from test_personalization_agents import personalization_app  # noqa: F401
from test_recommendation_api import recommendation_app  # noqa: F401
from test_stage_622 import records, traced  # noqa: F401


@pytest.fixture(autouse=True)
def fake_conversation_store(monkeypatch):
    monkeypatch.setattr("backend.trips.ConversationStore", FakeStore)


@pytest.fixture
def planner(monkeypatch):
    """The planner answers from a script (one result per call); everything else in the turn is the real code."""
    box = SimpleNamespace(results=[ready_result()], calls=[])

    async def preview_changes(self, session, context, args):
        box.calls.append(args)
        return box.results[min(len(box.calls), len(box.results)) - 1]

    monkeypatch.setattr(planning_agent.PlanningAgent, "preview_changes", preview_changes)
    return box


def final(text, *evidence, language="en", claim="none"):
    return ModelResponse(ProviderTurn(decision=ModelDecision(
        decision="use_results", evidence=list(evidence), message=text, language=language, knowledge_basis="evidence",
        proposal_claim=claim)))


def replace(name="Jardin des Tuileries", new="Musée d'Orsay"):
    return {"scope": "full_trip", "changes": [{"operation": "replace_poi", "name": name, "replacement": new,
                                               "replacement_kind": "named", "day_requested": False}]}


def add(name="Musée d'Orsay"):
    return {"scope": "full_trip", "changes": [{"operation": "add_poi", "name": name, "replacement": None, "day_requested": False}]}


def mandatory_rejection():
    return ReplanResult(tool=PREVIEW, status="invalid_change", reason="mandatory_poi")


# ---- Issues 4 and 5: final action state and proposal tracing ---------------------------------------------------------------

def test_immediate_success_is_a_created_and_returned_proposal(setup, planner, traced):
    provider = Conversational(many((READ, {}), (PREVIEW, replace())), final("Here is the preview.", 1, 2, claim="ready"))
    app, _ = setup(provider)
    data = chat(app, "Replace the Tuileries with a museum", client_request_id=str(uuid4())).json()
    assert data["outcome"] == "preview" and data["action_state"] == "proposal_ready"
    [record] = records(traced)
    assert record["proposal_created"] is True and record["proposal"] == {
        "attempted": 1, "failed": 0, "created": True, "returned": True, "approval": "pending", "applied": False}
    assert [tool.get("result") for tool in record["tools"]] == [None, "preview_ready"]


def test_historical_failure_then_valid_proposal_is_reported_as_a_proposal(setup, planner, traced):
    """Stage 6.22 turn 5: the first planner call was rejected, the second produced a preview; the turn was stored as failed."""
    planner.results = [mandatory_rejection(), ready_result()]
    provider = Conversational(many((READ, {}), (PREVIEW, replace())), action(PREVIEW, replace("Jardin des Tuileries", "Musée Rodin"), id="second"),
                              final("The first attempt failed; this preview is ready.", 1, 2, 3, claim="ready"))
    app, _ = setup(provider)
    data = chat(app, "Replace the Tuileries with a museum", client_request_id=str(uuid4())).json()
    assert planner.calls and len(planner.calls) == 2
    assert data["outcome"] == "preview" and data["action_state"] == "proposal_ready" and data["code"] is None
    # only the valid proposal is shown as a card; the superseded rejection is not a second, contradictory card
    assert [item["tool"] for item in data["evidence"]] == [READ, PREVIEW]
    assert [item["status"] for item in data["evidence"] if item["tool"] == PREVIEW] == ["preview_ready"]
    [record] = records(traced)
    assert record["proposal_created"] is True and record["outcome"] == "preview"
    assert record["proposal"]["attempted"] == 2 and record["proposal"]["failed"] == 1 and record["proposal"]["returned"] is True
    # the earlier failure stays observable in the trace
    assert [tool.get("result") for tool in record["tools"] if tool["name"] == PREVIEW] == ["invalid_change/mandatory_poi", "preview_ready"]


def test_a_model_cannot_hide_the_valid_proposal_behind_the_failed_attempt(setup, planner):
    planner.results = [mandatory_rejection(), ready_result()]
    provider = Conversational(many((READ, {}), (PREVIEW, replace())), action(PREVIEW, replace("Jardin des Tuileries", "Musée Rodin"), id="second"),
                              final("It failed.", 1, 2))          # selects only the failed attempt
    app, _ = setup(provider)
    data = chat(app, "Replace the Tuileries with a museum").json()
    assert data["outcome"] == "preview" and data["action_state"] == "proposal_ready"
    assert any(item.get("status") == "preview_ready" for item in data["evidence"])


def test_multiple_failed_attempts_stay_a_failure(setup, planner, traced):
    planner.results = [mandatory_rejection(), failed_result("infeasible_constraints")]
    provider = Conversational(many((READ, {}), (PREVIEW, replace())), action(PREVIEW, replace("Jardin des Tuileries", "Musée Rodin"), id="second"),
                              final("No proposal was created and nothing changed.", 1, 2, 3))
    app, _ = setup(provider)
    data = chat(app, "Replace the Tuileries with a museum", client_request_id=str(uuid4())).json()
    assert data["outcome"] == "failed" and data["action_state"] == "proposal_failed"
    [record] = records(traced)
    assert record["proposal_created"] is False and record["proposal"] == {
        "attempted": 2, "failed": 2, "created": False, "returned": False, "approval": "none", "applied": False}


def test_the_last_planner_result_decides_when_no_proposal_exists():
    clarification = ReplanResult(tool=PREVIEW, status="clarification_required", reason="ambiguous_poi")
    done = ModelDecision(decision="use_results", evidence=[1], message="x")
    assert conversational_outcome(done, [failed_result(), clarification])[0] == "clarification"
    assert conversational_outcome(done, [clarification, failed_result()])[0] == "failed"
    assert conversational_outcome(done, [failed_result(), ReplanResult(tool=PREVIEW, status="unsupported_change")])[0] == "unsupported"


def test_an_invalid_or_expired_proposal_is_never_a_success():
    ready = ready_result()
    hollow = ReplanResult.model_construct(**{**ready.__dict__, "preview": None})          # preview_ready without a preview
    done = ModelDecision(decision="use_results", evidence=[1], message="x")
    assert not valid_proposal(hollow) and conversational_outcome(done, [hollow])[0] == "failed"
    assert action_state([hollow]) == "proposal_failed"
    later = datetime.now(UTC) + timedelta(hours=2)                                         # after the 30 minute approval window
    assert valid_proposal(ready) and not valid_proposal(ready, later)
    assert conversational_outcome(done, [ready], later)[0] == "failed" and action_state([ready], now=later) == "proposal_failed"
    assert proposal_trace([ready], [ready])["created"] is True and proposal_trace([hollow], [hollow])["created"] is False


def test_a_preference_proposal_is_a_proposal_and_a_temporary_change_is_not():
    temporary = PreferenceResult(status="temporary", scope="temporary", interpreted=[])
    assert not real_proposal([temporary]) and proposal_trace([temporary], [temporary])["attempted"] == 0


def test_reconciliation_keeps_unrelated_evidence_and_drops_only_superseded_planner_failures():
    ready, failed = ready_result(), failed_result()
    other = SimpleNamespace(tool=READ, status="ok")
    assert reconcile_evidence([other, failed], [other, failed, ready]) == [other, ready]
    assert reconcile_evidence([other, failed], [other, failed]) == [other, failed]          # no proposal: nothing is hidden


def test_stored_outcome_and_replay_agree_with_the_final_state(setup, planner):
    planner.results = [mandatory_rejection(), ready_result()]
    provider = Conversational(many((READ, {}), (PREVIEW, replace())), action(PREVIEW, replace("Jardin des Tuileries", "Musée Rodin"), id="second"),
                              final("Preview ready.", 1, 2, 3, claim="ready"))
    app, _ = setup(provider)
    request_id, thread = str(uuid4()), None
    first = chat(app, "Replace the Tuileries with a museum", client_request_id=request_id).json()
    saved = [row for row in FakeStore.last.rows if row["role"] == "assistant"][0]["metadata"]
    assert saved["status"] == "proposal_ready" and saved["outcome"] == "preview"
    again = chat(app, "Replace the Tuileries with a museum", client_request_id=request_id, thread_id=first["thread_id"]).json()
    assert again["replayed"] and again["action_state"] == "proposal_ready" and again["outcome"] == "preview"
    assert len(planner.calls) == 2                                           # replay never calls the planner again


# ---- The downgrade guard (a failed replacement must not silently become an addition) ----------------------------------------

def test_request_kinds_and_downgrade_rules():
    assert request_kinds(PREVIEW, json.dumps(replace())) == {"add", "remove"}
    assert request_kinds(PREVIEW, json.dumps(add())) == {"add"}
    window = {"scope": "full_trip", "changes": [{"operation": "extend_day", "day_number": 1, "day_date": None, "relative_day": None, "time": "20:00"}]}
    shorten = {"scope": "full_trip", "changes": [{"operation": "shorten_day", "day_number": 1, "day_date": None, "relative_day": None, "time": "16:00"}]}
    assert request_kinds(PREVIEW, json.dumps(window)) == request_kinds(PREVIEW, json.dumps(shorten)) == {"window"}
    assert request_kinds(PREVIEW, "not json") is None and request_kinds(PREVIEW, json.dumps({"changes": [{"operation": "x"}]})) is None
    rejected = request_kinds(PREVIEW, json.dumps(replace()))
    assert not downgraded(None, request_kinds(PREVIEW, json.dumps(add())))                   # first attempt: nothing to compare
    assert downgraded(rejected, request_kinds(PREVIEW, json.dumps(add())))                   # replace -> add only
    assert not downgraded(rejected, request_kinds(PREVIEW, json.dumps(replace("A", "B"))))   # corrected arguments, same request
    assert not downgraded(rejected, frozenset({"add", "remove", "pace"}))                    # a superset is still the request
    assert not downgraded(rejected, None)                                                    # unreadable arguments are rejected by the tool
    assert not downgraded(request_kinds(PREVIEW, json.dumps(window)), request_kinds(PREVIEW, json.dumps(shorten)))


def test_a_failed_replacement_is_not_silently_retried_as_an_addition(setup, planner, traced):
    """Stage 6.22 Hebrew turn: the replacement was rejected, a museum was ADDED instead and presented as the answer."""
    planner.results = [mandatory_rejection(), ready_result()]
    provider = Conversational(many((READ, {}), (PREVIEW, replace())), action(PREVIEW, add(), id="second"),
                              final("The visit is mandatory, so I could not replace it. Nothing changed.", 1, 2, 3))
    app, _ = setup(provider)
    data = chat(app, "Replace the Tuileries with a museum", client_request_id=str(uuid4())).json()
    assert len(planner.calls) == 1                                    # the add-only call never reached the planner
    assert data["outcome"] == "failed" and data["action_state"] == "proposal_failed"
    assert not any(item.get("status") == "preview_ready" for item in data["evidence"])
    [record] = records(traced)
    assert [tool.get("result") for tool in record["tools"] if tool["name"] == PREVIEW] == [
        "invalid_change/mandatory_poi", "invalid_change/request_downgraded"]
    assert record["proposal_created"] is False and record["proposal"]["failed"] == 2


def test_a_corrected_retry_of_the_same_request_is_allowed(setup, planner):
    planner.results = [ReplanResult(tool=PREVIEW, status="planning_unavailable", reason="poi_not_found"), ready_result()]
    provider = Conversational(many((READ, {}), (PREVIEW, replace("Tuileries Garden", "Musée d'Orsay"))),
                              action(PREVIEW, replace("Jardin des Tuileries", "Musée d'Orsay"), id="second"), final("Ready.", 1, 2, 3, claim="ready"))
    app, _ = setup(provider)
    data = chat(app, "Replace the Tuileries with the Orsay").json()
    assert len(planner.calls) == 2 and data["outcome"] == "preview"


# ---- Issue 1: duplicate recommendations ---------------------------------------------------------------------------------------

from backend.agents.tools import unique_places  # noqa: E402
from backend.recommendations.near_duplicates import names_destination, near_duplicate  # noqa: E402


def row(name, category="museums", latitude=48.8506, longitude=2.3433):
    return SimpleNamespace(name=name, category=category, latitude=latitude, longitude=longitude)


def test_capitalization_variants_of_one_place_are_one_result():
    rows = [row("Musée national du Moyen Âge"), row("Musée National Du Moyen Âge"), row("Musée d'Orsay", latitude=48.86, longitude=2.3266)]
    assert [item.name for item in unique_places(rows, "Paris", 10)] == ["Musée national du Moyen Âge", "Musée d'Orsay"]


def test_the_limit_counts_unique_attractions_and_order_is_preserved():
    rows = [row("Louvre", latitude=48.8606, longitude=2.3376), row("LOUVRE", latitude=48.8606, longitude=2.3376),
            row("Musée d'Orsay", latitude=48.86, longitude=2.3266), row("Musée Rodin", latitude=48.855, longitude=2.3158)]
    assert [item.name for item in unique_places(rows, "Paris", 3)] == ["Louvre", "Musée d'Orsay", "Musée Rodin"]


def test_distinct_attractions_with_similar_names_are_kept():
    rows = [row("Musée Rodin", latitude=48.8553, longitude=2.3158), row("Musée Rodin Meudon", latitude=48.7906, longitude=2.2318),
            row("Jardin du Luxembourg", "parks", 48.8462, 2.3372), row("Jardin du Luxembourg Palace", "museums", 48.8486, 2.3370)]
    assert len(unique_places(rows, "Paris", 10)) == 4


def test_records_without_category_or_identity_are_not_merged_by_name_alone():
    rows = [row("Notre-Dame", None), row("Notre-Dame", None), row("Notre-Dame", "museums", 10.0, 10.0)]
    assert len(unique_places(rows, "Paris", 10)) == 3


def test_a_listing_that_only_names_the_destination_is_not_an_attraction():
    rows = [row("Paris", "sightseeing"), row("Paris, France", "sightseeing"), row("Sainte-Chapelle", "sightseeing", 48.8554, 2.345)]
    assert [item.name for item in unique_places(rows, "Paris", 10)] == ["Sainte-Chapelle"]
    assert [item.name for item in unique_places(rows, "Paris", 10, keep_destination=True)][0] == "Paris"
    assert names_destination("Paris", "Paris") and not near_duplicate(("A", "museums", 1.0, 1.0), [])


def _paris():
    from backend.config import Settings
    settings = Settings()
    if not settings.pois_path.exists():
        pytest.skip("The local POI catalog is not available")
    return settings


def test_the_assistant_recommendation_path_returns_unique_attractions_on_the_real_catalog():
    """Stage 6.22 live run: 'Musée national du Moyen Âge' appeared twice. The agent path now uses the same alias/near-duplicate
    reduction as the REST endpoint (distinct_city)."""
    from collections import Counter

    from backend.db import DuckDBQueryService
    from backend.destinations import DestinationSearchService
    from backend.recommendation_api import rank_near_destination
    from backend.recommendations.catalog import RecommendationCatalog
    from backend.recommendations.preferences import resolve_preferences
    from backend.recommendations.ranking import Constraints

    settings, db = _paris(), DuckDBQueryService()
    paris = next(item for item in DestinationSearchService(db, settings.geonames_path).search("Paris", "FR", 15)
                 if str(item.geonameid) == "2988507")
    catalog, prefs = RecommendationCatalog(db, settings.pois_path), resolve_preferences(None)
    constraints = Constraints(radius_km=10, country_code="FR")
    plain = rank_near_destination(catalog, 1000, paris.latitude, paris.longitude, constraints, prefs, limit=30)
    deduped = rank_near_destination(catalog, 1000, paris.latitude, paris.longitude, constraints, prefs, limit=30, distinct_city="Paris")
    counts = Counter(item.name.casefold() for item in deduped.results)
    assert not [name for name, number in counts.items() if number > 1]
    assert len(deduped.results) == 30                        # the limit is filled with unique attractions, not duplicates
    assert plain.results                                       # the undeduplicated ranking is what the agent used before


def test_recommend_trip_pois_passes_the_destination_to_the_deduplication():
    import inspect

    from backend.agents import personalization
    assert "distinct_city=scope.name" in inspect.getsource(personalization.RecommendationAgent.recommend)


# ---- Issue 2: Hebrew addressing (prompt contract; model behaviour is verified manually) --------------------------------------

from backend.agents.provider import CONVERSATIONAL_INSTRUCTIONS  # noqa: E402


def test_the_instructions_require_gender_neutral_hebrew_and_forbid_inferring_gender():
    text = CONVERSATIONAL_INSTRUCTIONS
    assert "never infer it from a name" in text or "never be inferred" in text or "must never infer it from a name" in text
    assert "gender-neutral" in text and "explicit request about how to be addressed" in text


def test_the_server_written_hebrew_never_uses_a_gendered_singular_address():
    """Deterministic guarantee: every fixed Hebrew string the server itself writes avoids singular gendered address forms."""
    import re

    from backend.agents import context_rendering, dialogue, orchestrator
    forbidden = re.compile(r"(?<![א-ת])(תרצי|תרצה|שימי|שים לב|אמרי|אמור|בחרי|בחר|ספרי|הוסיפי|הוסף|תוכלי|תוכל|רוצה|מעוניינת|מעוניין|"
                           r"בדקי|בדוק|נסי|נסה|חפשי|חפש|לחצי|לחץ|הזיני|הזן|אתה|שלך)(?![א-ת])")
    texts = [value[1] for value in orchestrator.MESSAGES.values()]
    texts += [value[1] for value in dialogue.NOTICES.values()]
    texts += [str(value) for module in (context_rendering,) for value in vars(module).values() if isinstance(value, str)]
    offenders = sorted({match.group(0) for text in texts for match in forbidden.finditer(text)})
    assert offenders == [], offenders


# ---- Issue 3: internal field names -----------------------------------------------------------------------------------------

from backend.agents.presentation import asks_technical_details, humanize_internal_terms  # noqa: E402


@pytest.mark.parametrize(("text", "language", "expected", "absent"), [
    ("היום הכי טוב להוסיף: best day to add (יום 2).", "he", "היום עם הכי הרבה מקום לאטרקציה נוספת", "best day to add"),
    ("Лучший день: best_day_to_add — 2 дня.", "ru", "день, в котором больше всего места", "best_day_to_add"),
    ("Use best_day_to_add for the extra visit.", "en", "the day with the most room for another attraction", "best_day_to_add"),
    ("The freest day is Monday (freest_day).", "en", "the lightest day", "freest_day"),
])
def test_internal_labels_become_plain_language(text, language, expected, absent):
    out = humanize_internal_terms(text, language)
    assert expected in out and absent not in out


def test_the_english_label_phrase_is_left_alone_in_english_prose():
    assert humanize_internal_terms("The best day to add a visit is Tuesday.", "en") == "The best day to add a visit is Tuesday."


def test_sanitizing_preserves_numbers_markdown_names_and_citations():
    text = "**Louvre** at 09:30 [1] — 74% planned; see Musée d'Orsay [2]. Mandatory visits stay. `Eiffel_Tower`"
    assert humanize_internal_terms(text, "en") == text
    mixed = "ביקרו ב-Louvre [1] (best day to add: יום 2, 74%) **חשוב**"
    out = humanize_internal_terms(mixed, "he")
    assert "Louvre [1]" in out and "74%" in out and "**חשוב**" in out and "best day to add" not in out


def test_diagnostics_are_not_hidden_when_the_user_asks_for_them():
    assert asks_technical_details("show me the technical details and field names") and asks_technical_details("תן לי פרטים טכניים")
    assert asks_technical_details("покажи техническую диагностику") and not asks_technical_details("which day has most room?")
    assert humanize_internal_terms("best_day_to_add=2", "en", technical=True) == "best_day_to_add=2"


def test_a_leaked_internal_label_is_replaced_in_the_final_answer(setup):
    leaked = "היום הכי מתאים להוספה הוא best_day_to_add: יום 2, 70% מתוכנן."
    provider = Conversational(many((READ, {})), answer(leaked, 1, language="he", basis="evidence"))
    app, _ = setup(provider)
    data = chat(app, "איזה יום הכי מתאים להוספת אטרקציה?").json()
    assert "best_day_to_add" not in data["message"] and "70%" in data["message"] and "יום 2" in data["message"]


def test_the_model_instructions_forbid_quoting_internal_names():
    assert "best_day_to_add" in CONVERSATIONAL_INSTRUCTIONS and "Never write them" in CONVERSATIONAL_INSTRUCTIONS


# ---- Issue 6: cross-language consistency ------------------------------------------------------------------------------------
# Offline: the server side is language independent (same tools, same final-state rules, same guards, localized fixed texts).
# What a real model does with the three wordings is NOT proven here (see STAGE_6_24_MANUAL_ACCEPTANCE.md).

from backend.agents.language import resolve_reply_language  # noqa: E402
from backend.agents.orchestrator import render_replan  # noqa: E402
from backend.agents.replan_contracts import POIChoice  # noqa: E402

RAIN = {
    "en": "It will rain tomorrow. Replace outdoor attractions with museums.",
    "he": "מחר ירד גשם. תחליף את האטרקציות הפתוחות במוזיאונים.",
    "ru": "Завтра будет дождь. Замени уличные достопримечательности музеями.",
}
HONEST = {"en": "No proposal was created: that visit is mandatory. Nothing changed.",
          "he": "לא נוצרה הצעה: הביקור הוא ביקור חובה. שום דבר לא השתנה.",
          "ru": "Предложение не создано: посещение обязательное. Ничего не изменено."}


@pytest.mark.parametrize("language", ["en", "he", "ru"])
def test_equivalent_requests_reach_the_same_final_state_in_every_language(setup, planner, traced, language):
    planner.results = [mandatory_rejection(), ready_result()]
    provider = Conversational(many((READ, {}), (PREVIEW, replace())), action(PREVIEW, add(), id="second"),
                              final(HONEST[language], 1, 2, 3, language=language))
    app, calls = setup(provider)
    data = chat(app, RAIN[language], client_request_id=str(uuid4())).json()
    assert data["language"] == language and provider.requests[0].reply_language == language
    assert data["outcome"] == "failed" and data["action_state"] == "proposal_failed" and len(planner.calls) == 1
    [record] = records(traced)
    assert [tool.get("result") for tool in record["tools"] if tool["name"] == PREVIEW] == [
        "invalid_change/mandatory_poi", "invalid_change/request_downgraded"]
    assert record["language"] == language and record["proposal"]["created"] is False


@pytest.mark.parametrize("language", ["en", "he", "ru"])
def test_a_valid_replacement_is_the_same_proposal_in_every_language(setup, planner, language):
    provider = Conversational(many((READ, {}), (PREVIEW, replace())), final("ok", 1, 2, language=language, claim="ready"))
    app, _ = setup(provider)
    data = chat(app, RAIN[language]).json()
    assert data["outcome"] == "preview" and data["action_state"] == "proposal_ready" and data["language"] == language
    assert [item["tool"] for item in data["evidence"]] == [READ, PREVIEW]


def test_the_three_wordings_resolve_to_their_own_reply_language():
    assert [resolve_reply_language(RAIN[key])[0] for key in ("en", "he", "ru")] == ["en", "he", "ru"]


def test_the_language_follows_the_latest_message_after_a_switch(setup, planner):
    provider = Conversational(final("Here is the plan.", 1, language="en"), final("הנה המסלול.", 1, language="he"))
    provider.steps = iter([many((READ, {})), final("Here is the plan.", 1, language="en"),
                           many((READ, {})), final("הנה המסלול.", 1, language="he")])
    app, _ = setup(provider)
    first = chat(app, "Show my itinerary", client_request_id=str(uuid4())).json()
    second = chat(app, "תראה לי שוב את המסלול", thread_id=first["thread_id"], client_request_id=str(uuid4())).json()
    assert (first["language"], second["language"]) == ("en", "he")


@pytest.mark.parametrize(("language", "word"), [("en", "mandatory"), ("he", "חובה"), ("ru", "обязательное")])
def test_a_mandatory_visit_rejection_names_the_visit_and_says_nothing_changed(language, word):
    result = ReplanResult(tool=PREVIEW, status="invalid_change", reason="mandatory_poi",
                          choices=(POIChoice(name="Jardin des Tuileries"),))
    text = render_replan(language, result)
    assert "Jardin des Tuileries" in text and word in text


@pytest.mark.parametrize("language", ["en", "he", "ru"])
def test_the_downgrade_refusal_is_localized_and_says_nothing_changed(language):
    text = render_replan(language, ReplanResult(tool=PREVIEW, status="invalid_change", reason="request_downgraded"))
    assert {"en": "Nothing was changed", "he": "שום דבר לא השתנה", "ru": "Ничего не изменено"}[language] in text


def test_the_instructions_define_the_cross_language_equivalence():
    for phrase in ("אטרקציות פתוחות", "уличные места", "NOT \"open now\"", "Never turn a replacement into an addition only"):
        assert phrase in CONVERSATIONAL_INSTRUCTIONS


# ---- Issue 7: mandatory attractions and weather-aware replacement ----------------------------------------------------------

import asyncio  # noqa: E402
from unittest.mock import AsyncMock  # noqa: E402
from uuid import UUID  # noqa: E402

from backend.agents.replan_changes import resolve_changes  # noqa: E402
from backend.agents.replan_contracts import ChangeSet, ResolvedPOI  # noqa: E402
from backend.agents.replan_entities import ReplanRejected  # noqa: E402
from backend.agents.setting import setting_hint  # noqa: E402
from backend.attraction_setting import classify_setting  # noqa: E402
from backend.planning.evaluation_fixtures import IDS, days_for, fixture  # noqa: E402


def resolver_for(plan, *, outgoing, incoming, mandatory):
    identities = {poi.catalog_id: poi.canonical_poi_id for poi in (outgoing,)}
    proposal = SimpleNamespace(mandatory_aliases={key: key for key in mandatory})
    return SimpleNamespace(identities=identities | {key: UUID(int=100 + index) for index, key in enumerate(mandatory)},
                           snapshot=SimpleNamespace(proposal=proposal),
                           existing=AsyncMock(return_value=outgoing), nearby=AsyncMock(return_value=incoming))


def resolve(plan, resolver, *edits):
    return asyncio.run(resolve_changes(plan.request, plan.trip, ChangeSet.model_validate(
        {"scope": "full_trip", "changes": list(edits)}), plan.destination.timezone, resolver))


def swap(old, new):
    return {"operation": "replace_poi", "name": old, "day_requested": False, "replacement": new, "replacement_kind": "named"}


def test_scenario_a_an_optional_outdoor_visit_is_replaced_by_an_indoor_alternative():
    """Only the museum is mandatory (the Stage 6.22 fixture had marked everything mandatory); the park may be swapped."""
    plan = fixture(count=4, days=days_for(2), mandatory=(IDS[0],))
    park = ResolvedPOI(catalog_id=IDS[1], canonical_poi_id=UUID(int=2), name="Jardin des Tuileries")
    orsay = ResolvedPOI(catalog_id=IDS[3], canonical_poi_id=UUID(int=3), name="Musée d'Orsay")
    resolver = resolver_for(plan, outgoing=park, incoming=orsay, mandatory=(IDS[0],))
    _, revised = resolve(plan, resolver, swap("Jardin des Tuileries", "Musée d'Orsay"))
    assert IDS[1] in revised.excluded_poi_ids and IDS[3] in revised.mandatory_poi_ids and IDS[0] in revised.mandatory_poi_ids
    assert classify_setting("Musée d'Orsay").setting == "indoor" and classify_setting("Jardin des Tuileries").setting == "outdoor"
    assert plan.request.excluded_poi_ids != revised.excluded_poi_ids           # the saved request itself is untouched


def test_scenario_b_a_mandatory_visit_is_never_removed_or_swapped_silently():
    plan = fixture(count=4, days=days_for(2), mandatory=(IDS[0], IDS[1]))
    park = ResolvedPOI(catalog_id=IDS[1], canonical_poi_id=UUID(int=2), name="Jardin des Tuileries")
    orsay = ResolvedPOI(catalog_id=IDS[3], canonical_poi_id=UUID(int=3), name="Musée d'Orsay")
    resolver = resolver_for(plan, outgoing=park, incoming=orsay, mandatory=(IDS[0], IDS[1]))
    resolver.identities[IDS[1]] = park.canonical_poi_id
    for edit in (swap("Jardin des Tuileries", "Musée d'Orsay"),
                 {"operation": "remove_poi", "name": "Jardin des Tuileries", "day_requested": False}):
        with pytest.raises(ReplanRejected) as rejected:
            resolve(plan, resolver, edit)
        assert rejected.value.result.reason == "mandatory_poi"
        assert [choice.name for choice in rejected.value.result.choices] == ["Jardin des Tuileries"]


@pytest.mark.parametrize("name", ["Place Vendôme", "Le Marais", "Quartier Latin", "Atelier 12"])
def test_scenario_c_an_unknown_setting_is_never_treated_as_confidently_outdoor(name):
    assessment = classify_setting(name)
    assert assessment.setting in {"unknown", "mixed"} or not assessment.confident
    hint = setting_hint(name)
    assert hint["inferred"] is (hint["setting"] != "unknown")


def test_scenario_d_without_a_valid_replacement_no_proposal_is_created_and_nothing_is_written(setup, planner):
    """The planner finds no alternative; the model's add-only retry is refused. The upstream test double allows GET only, so any
    attempted write to the itinerary would fail this test."""
    planner.results = [ReplanResult(tool=PREVIEW, status="clarification_required", reason="poi_not_found")]
    provider = Conversational(many((READ, {}), (PREVIEW, replace(new="Musée Inconnu"))), action(PREVIEW, add("Musée Inconnu"), id="second"),
                              final("I found no suitable indoor alternative. Your itinerary is unchanged.", 1, 2, 3))
    app, calls = setup(provider)
    data = chat(app, "Replace the Tuileries with an indoor museum").json()
    assert data["outcome"] == "clarification" and data["action_state"] == "clarification_required"
    assert len(planner.calls) == 1 and not any(item.get("status") == "preview_ready" for item in data["evidence"])


def test_scenario_e_a_preview_is_not_an_applied_change(setup, planner, traced):
    provider = Conversational(many((READ, {}), (PREVIEW, replace())), final("Preview ready.", 1, 2, claim="ready"))
    app, calls = setup(provider)
    data = chat(app, "Replace the Tuileries with a museum", client_request_id=str(uuid4())).json()
    [record] = records(traced)
    assert record["proposal"]["applied"] is False and record["proposal"]["approval"] == "pending"
    assert data["outcome"] == "preview" and "This is a proposal only. Nothing is saved or changed" in data["message"]
    assert not any(path.endswith(("approve", "activate")) for path in calls)


def test_the_overview_marks_which_visits_are_mandatory_and_the_instructions_use_it():
    from backend.agents.itinerary_contracts import VisitOverview
    assert "mandatory" in VisitOverview.model_fields
    assert "Never remove or replace a visit whose `mandatory` value is true" in CONVERSATIONAL_INSTRUCTIONS


def test_the_stage_6_22_fixture_is_untouched_and_the_new_one_lives_elsewhere():
    from pathlib import Path
    old = Path("evaluation/stage_6_22/live_setup.py")
    assert not old.exists() or '"mandatory_poi_ids": PLACES' in old.read_text(encoding="utf-8")


def test_recommend_trip_pois_tool_output_has_no_duplicate_attractions(personalization_app, recommendation_app):
    """Tool-level regression on a synthetic catalog: two source rows of one museum (different capitalization, same place) and a
    distinct nearby attraction. The assistant's recommendation tool returns unique attractions and keeps the ranking order."""
    import duckdb

    from backend.agents.personalization_contracts import RECOMMENDATION_TOOL
    from test_agents import Script
    from test_personalization_agents import recommend_args, send

    settings = recommendation_app[2]
    rows = [(1, "Musée national du Moyen Âge", 48.8506), (2, "Musée National Du Moyen Âge", 48.8506), (3, "Musée d'Orsay", 48.8600)]
    with duckdb.connect() as db:
        db.execute("CREATE TABLE items (key BIGINT, name VARCHAR, latitude DOUBLE)")
        db.executemany("INSERT INTO items VALUES (?, ?, ?)", rows)
        db.sql("""SELECT 'osm:Fixture:node:' || key AS poi_id, 'Fixture:node:' || key AS osm_source_id, name, latitude,
                  2.35::DOUBLE AS longitude, 'sightseeing' AS travel_category, 'sightseeing' AS primary_category,
                  'FR' AS country_iso2_for_use, 'osm_only' AS source_type, NULL::VARCHAR AS wv_source_id,
                  NULL::VARCHAR AS listing_type, NULL::VARCHAR AS travelmind_categories, NULL::VARCHAR AS article_id,
                  NULL::VARCHAR AS article_title, NULL::VARCHAR AS matching_method, NULL::VARCHAR AS resolution_status
                  FROM items""").write_parquet(str(settings.pois_path))
    app, _, _ = personalization_app(Script(action(RECOMMENDATION_TOOL, recommend_args(limit=3))))
    data = send(app, "Recommend places in Paris").json()
    names = [item["name"] for item in data["evidence"][0]["ranking"]["results"]]
    assert sorted(name.casefold() for name in names) == ["musée d'orsay", "musée national du moyen âge"], names
