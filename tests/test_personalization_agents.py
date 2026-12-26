import asyncio

import httpx
import pytest

from backend.agents.contracts import ExecutionLimits
from backend.agents.personalization_contracts import PREFERENCE_TOOL, RECOMMENDATION_TOOL
from backend.agents.provider import ModelResponse, ProviderTurn, bounded_openai_provider
from backend.main import create_app
from test_agents import PATH, Script, action, final_decision
from test_recommendation_api import GLOBAL_URL, TRIP_URL, recommendation_app
from test_trips import OTHER, OWNER, TRIP_ID, call, mock_token


def interest(name, level="like"):
    return {"interest": name, "level": level}


def recommend_args(**overrides):
    return {
        "limit": None, "radius_km": None, "included_categories": [], "excluded_categories": [], "temporary_interests": [],
    } | overrides


def send(app, message, *, token=None):
    return call(app, "POST", PATH, token or mock_token(), json={"message": message})


@pytest.fixture
def personalization_app(recommendation_app):
    _, store, settings, ids = recommendation_app

    def build(provider=None, *, destination=True, factory=None):
        def upstream(request):
            resource = request.url.path.rsplit("/", 1)[-1]
            if resource == "trips" and request.url.params["select"] != "id,user_id,status,trip_preferences,updated_at":
                assert request.method == "GET"
                store.calls.append(("GET", request.url.path))
                if request.url.params["user_id"] != f"eq.{OWNER}" or request.url.params["id"] != f"eq.{TRIP_ID}":
                    return httpx.Response(200, json=[])
                return httpx.Response(200, json=[store.trip])
            if resource in {"itinerary_versions", "trip_destinations"}:
                assert request.method == "GET"
                assert request.url.params["trip_id"] == f"eq.{TRIP_ID}"
                if resource == "itinerary_versions" or not destination:
                    return httpx.Response(200, json=[])
                return httpx.Response(200, json=[{
                    "trip_id": TRIP_ID, "destination_name": "Paris", "latitude": 48.85, "longitude": 2.35,
                    "country_code": "FR", "resolution_status": "resolved",
                }])
            return store(request)

        app = create_app(settings, supabase_transport=httpx.MockTransport(upstream), agent_provider=provider,
                         agent_provider_factory=factory, agent_limits=ExecutionLimits(model_calls=1))
        return app, store, ids

    return build


@pytest.mark.parametrize("scope,locale,text,choice,expected", [
    ("global", "en", "Save a strong interest in nature for all my trips.", interest("nature", "strong_like"), 5),
    ("trip", "he", "שמרו לטיול הזה שאני לא אוהב מועדונים.", interest("nightlife", "dislike"), 0),
    ("temporary", "ru", "Только для этого запроса учитывай, что мне нравятся музеи.", interest("museums_art"), 3),
])
def test_scoped_interpretation_requires_review_and_preserves_legacy(personalization_app, scope, locale, text, choice,
                                                                  expected):
    provider = Script(action(PREFERENCE_TOOL, {"scope": scope, "changes": [choice]}))
    app, store, _ = personalization_app(provider)
    result = send(app, text).json()
    assert result["language"] == locale and result["trace"]["model_calls"] == 1
    evidence, = result["evidence"]
    assert evidence["scope"] == scope and evidence["interpreted"] == [choice]
    assert all(method == "GET" for method, _ in store.calls)
    if scope == "temporary":
        assert evidence["proposal"] is None and evidence["status"] == "temporary"
        assert result["outcome"] == "answered"
        return
    assert result["outcome"] == "preview"
    proposal = evidence["proposal"]
    path = GLOBAL_URL if scope == "global" else TRIP_URL
    current = call(app, "GET", path, mock_token())
    assert proposal["revision"] == current.headers["etag"]
    assert proposal["before"] == current.json()["interests"]
    assert proposal["after"] == proposal["before"] | {choice["interest"]: expected}
    async def submit():
        headers = {"Authorization": f"Bearer {mock_token()}", "If-Match": proposal["revision"]}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://test", headers=headers) as client:
            return await client.patch(path, json=proposal["patch"]), await client.patch(path, json=proposal["patch"])

    confirmed, stale = asyncio.run(submit())
    assert confirmed.status_code == 200
    assert confirmed.json()["interests"] == proposal["after"]
    assert store.trip["trip_preferences"]["diet"] == {"quantity": "keep"}
    assert store.trip["trip_preferences"]["interests"]["legacy"] == ["keep"]
    assert next(iter(store.global_rows.values()))["preferred_pace"] == "relaxed"
    if scope == "trip":
        assert call(app, "GET", GLOBAL_URL, mock_token()).json()["interests"] == {"history_culture": 4}
    assert stale.status_code == 412 and stale.json()["error"]["code"] == "preference_conflict"


@pytest.mark.parametrize("tool,args", [
    (PREFERENCE_TOOL, {"scope": "global", "changes": [interest("food", 5)]}),
    (PREFERENCE_TOOL, {"scope": "global", "changes": [interest("hotels")]}),
    (PREFERENCE_TOOL, {"scope": "probably", "changes": [interest("food")]}),
    (PREFERENCE_TOOL, {"scope": "trip", "changes": [interest("food")], "user_id": OTHER}),
    (RECOMMENDATION_TOOL, recommend_args(limit=11)),
    (RECOMMENDATION_TOOL, recommend_args(radius_km=True)),
    (RECOMMENDATION_TOOL, recommend_args(excluded_categories=["museums"])),
    (RECOMMENDATION_TOOL, recommend_args(temporary_interests=[interest("food", "clear")])),
    (RECOMMENDATION_TOOL, recommend_args(temporary_interests=[interest("food"), interest("food", "dislike")])),
])
def test_invalid_tool_arguments_never_read_or_write_preferences(personalization_app, tool, args):
    app, store, _ = personalization_app(Script(action(tool, args)))
    data = send(app, "Update my options").json()
    assert data["outcome"] == "failed" and data["code"] == "invalid_tool_arguments"
    assert store.calls == [("GET", "/rest/v1/trips")]


@pytest.mark.parametrize("decision,outcome", [
    ("clarify_preference", "clarification"),
    ("unsupported_preference", "unsupported"),
    ("unsupported_recommendation", "unsupported"),
    ("clarify_mixed_request", "clarification"),
])
def test_controlled_decisions_have_no_evidence(personalization_app, decision, outcome):
    app, store, _ = personalization_app(Script(final_decision(decision)))
    data = send(app, "מה מתאים לי?").json()
    assert data["outcome"] == outcome and data["code"] == decision and data["evidence"] == []
    assert all(method == "GET" for method, _ in store.calls)


def test_mixed_model_tool_calls_clarify_without_a_proposal(personalization_app):
    mixed = action(RECOMMENDATION_TOOL, recommend_args(), id="rec").turn.calls + action(
        PREFERENCE_TOOL, {"scope": "global", "changes": [interest("food")]},
    ).turn.calls
    app, store, _ = personalization_app(Script(ModelResponse(ProviderTurn(calls=mixed))))
    data = send(app, "Save my food preference and suggest places.").json()
    assert data["code"] == "clarify_mixed_request" and data["trace"]["tool_calls"] == 0
    assert store.calls == [("GET", "/rest/v1/trips")]


@pytest.mark.parametrize("args,expected,personalized", [
    (recommend_args(limit=2), (1, 0), True),
    (recommend_args(limit=2, temporary_interests=[interest("nature", "dislike")]), (0, 1), False),
    (recommend_args(limit=2, excluded_categories=["nature"]), (0,), False),
    (recommend_args(limit=2, included_categories=["nature"], radius_km=3), (1,), True),
    (recommend_args(included_categories=["nature"], excluded_categories=["nature"]), (), False),
    (recommend_args(radius_km=0.05), (), False),
])
def test_catalog_ranking_constraints_and_explanations(personalization_app, args, expected, personalized):
    app, store, ids = personalization_app(Script(action(RECOMMENDATION_TOOL, args)))
    store.trip["trip_preferences"]["interests"]["nature"] = 5
    response = send(app, "Подбери места по моим предпочтениям.")
    data = response.json()
    assert response.status_code == 200 and data["outcome"] == "answered" and data["language"] == "ru"
    evidence, = data["evidence"]
    assert evidence["constraints"] == args
    assert evidence["status"] == ("ok" if expected else "no_matches")
    ranking = evidence["ranking"]
    assert [item["poi_id"] for item in ranking["results"]] == [ids[i] for i in expected]
    assert ranking["personalization_applied"] is personalized
    assert "opening_hours" in evidence["unavailable_facts"]
    origins = {item["interest"]: item for item in ranking["preferences"]["interests"]}
    temporary = bool(args["temporary_interests"])
    assert origins["nature"]["origin"] == ("temporary" if temporary else "trip")
    assert origins["nature"]["weight"] == (0 if temporary else 5)
    if personalized:
        match = ranking["results"][0]["matched_interests"][0]
        assert match["interest"] == "nature" and match["contribution"] > 0
        assert match["evidence"]["value"] == "nature"
    assert all(method == "GET" for method, _ in store.calls)


def test_destination_and_owner_guard_and_fresh_provider(personalization_app):
    providers = []

    def provider_factory():
        provider = Script(action(RECOMMENDATION_TOOL, recommend_args()))
        providers.append(provider)
        return provider

    app, _, _ = personalization_app(destination=False, factory=provider_factory)
    assert send(app, "Recommend parks", token=mock_token(OTHER)).status_code == 404
    assert not providers
    for _ in range(2):
        data = send(app, "Recommend parks").json()
        assert data["code"] == "clarify_destination" and data["trace"]["model_calls"] == 1
    assert len(providers) == 2
    first = bounded_openai_provider(authorize_live=False)
    second = bounded_openai_provider(authorize_live=False)
    first.budget.reserve(generation=False)
    assert first.budget.api_requests == 1 and second.budget.api_requests == 0
    assert first.reasoning == "low" and first.budget.max_api_requests == 10


def test_pasted_credentials_are_removed_before_provider(personalization_app):
    provider = Script(action(PREFERENCE_TOOL, {"scope": "temporary", "changes": [interest("nature")]}))
    app, _, _ = personalization_app(provider)
    key = "sk-synthetic-long-example-secret"
    response = send(app, f"Use nature this time. {key} {mock_token()}")
    assert response.json()["outcome"] == "answered"
    assert provider.requests[0].message == "Use nature this time. [redacted] [redacted]"
