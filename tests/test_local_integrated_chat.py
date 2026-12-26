"""Graduation UI journey over real local Auth, PostgreSQL and planner with intercepted providers."""

import json
import os
from dataclasses import replace
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import duckdb
import httpx
import pytest

from backend.agents.provider import CANDIDATE_MODEL, bounded_openai_provider
from backend.main import create_app
from backend.weather import OpenMeteoProvider
from frontend.api import APIClient, APIError
from test_agents import ANSWER, READ, action, final_decision
from test_extended_replanning import CHANGES, changes, window
from test_frontend_chat import send
from test_frontend_recommendations import mode
from test_frontend_ui import AppTest, button, sign_in
from test_local_supabase_extended_replanning import live_backend_env, planning_catalog
from test_local_supabase_itinerary import literal, local_admin
from test_local_supabase_planning import apply, approval, preview, scenario
from test_local_supabase_replanning import baseline_request, replan_settings
from test_local_supabase_trips import live, status_is
from test_personalization_agents import interest, recommend_args
from test_trips import call
from test_weather_and_knowledge import daily_payload, profile, weather_args

pytestmark = pytest.mark.skipif(os.getenv("TRAVELMIND_RUN_SUPABASE_INTEGRATION") != "1",
                               reason="Use the existing real-local Supabase stack.")


def test_graduation_trip_chat_journey(live, scenario, local_admin, planning_catalog, live_backend_env,
                                     tmp_path, monkeypatch):
    path, auth, trip_id = scenario
    owner, foreign = live.users
    today = datetime.now(ZoneInfo("Europe/Paris")).date()
    dates = [today.isoformat(), (today + timedelta(days=1)).isoformat()]
    local_admin(f"UPDATE public.trips SET start_date={literal(dates[0])}, end_date={literal(dates[1])} "
                f"WHERE id={literal(trip_id)} AND user_id={literal(owner.id)};")
    ids = [row["poi_id"] for row in planning_catalog["rows"]]
    initial = baseline_request(ids[:6])
    initial["days"] = [day | {"date": value} for day, value in zip(initial["days"], dates, strict=True)]
    proposed = preview(live, path, auth, initial)
    version = apply(live, auth, approval(path, proposed))["version"]

    # The original planner fixture remains intact. Use a controlled extension with interest evidence.
    dataset = tmp_path / "integration_catalog.parquet"
    with duckdb.connect() as db:
        field = ("CASE WHEN ends_with(name,' Market Hall') OR ends_with(name,' Music House') THEN 'shopping' "
                 "WHEN ends_with(name,' Garden Court') OR ends_with(name,' Rivière Park') THEN 'nature' "
                 "ELSE travel_category END")
        db.read_parquet(str(planning_catalog["extended"])).project(
            f"* REPLACE ({field} AS travel_category, {field} AS primary_category)",
        ).write_parquet(str(dataset))
    config = replace(replan_settings(live, planning_catalog, live_backend_env), pois_path=dataset)
    turns = iter([
        action(READ).turn, ANSWER.turn,
        action("propose_preference_changes", {"scope": "global", "changes": [interest("nature")]}).turn,
        action("recommend_trip_pois", recommend_args(limit=4)).turn,
        action(CHANGES, changes(window("shorten_day", at="16:00"))).turn,
        action("get_trip_weather", weather_args(relative_day="today")).turn,
        action("get_trip_knowledge", profile("attraction", "Music House")).turn,
        final_decision("unsupported_knowledge").turn,
        final_decision("clarify_mixed_request").turn,
    ])
    llm_paths, weather_paths = [], []
    fake_key = "stage-integrated-http-mock-key"
    monkeypatch.setenv("TRAVELMIND_AGENT_ALLOW_LIVE", "1")
    monkeypatch.setenv("OPENAI_API_KEY", fake_key)

    def llm(request):
        payload = json.loads(request.content)
        assert payload["model"] == CANDIDATE_MODEL and payload["reasoning"] == {"effort": "low"}
        assert len(payload["tools"]) == 7 and fake_key not in request.content.decode()
        assert owner.token not in request.content.decode()
        llm_paths.append(request.url.path)
        if request.url.path.endswith("/input_tokens"):
            return httpx.Response(200, json={"input_tokens": 3000})
        assert payload["max_output_tokens"] == 768 and payload["store"] is False
        turn = next(turns)
        if turn.calls:
            tool, = turn.calls
            output = [{"type": "function_call", "name": tool.name, "call_id": tool.id, "arguments": tool.arguments}]
        else:
            output = [{"type": "message", "role": "assistant", "phase": "final_answer", "content": [
                {"type": "output_text", "text": turn.decision.model_dump_json()},
            ]}]
        return httpx.Response(200, json={"status": "completed", "output": output,
                                        "usage": {"input_tokens": 3000, "output_tokens": 120}})

    def provider_factory():
        provider = bounded_openai_provider(authorize_live=True)
        provider.transport = httpx.MockTransport(llm)
        return provider

    def weather(request):
        assert "authorization" not in request.headers and request.url.params["timezone"] == "Europe/Paris"
        weather_paths.append(request.url.path)
        return httpx.Response(200, json=daily_payload(today))

    backend = create_app(config, agent_provider_factory=provider_factory,
                         weather_provider=OpenMeteoProvider(transport=httpx.MockTransport(weather)))
    assert call(backend, "GET", path + "/agents/status", foreign.token).status_code == 404
    assert call(backend, "POST", path + "/agents/chat", foreign.token, json={"message": "Read it"}).status_code == 404
    assert not llm_paths and not weather_paths

    def api(method, suffix, *, token=owner.token, headers=None, **kwargs):
        return call(backend, method, suffix, token, **kwargs) if headers is None else (
            live.backend.request(method, suffix, headers={**auth, **headers}, **kwargs)
        )

    approvals = []
    # Test the client-observed network loss after a real committed approval, then replay via the same API.
    def wire(_self, method, suffix, *, token=None, params=None, payload=None, if_match=None, timeout=10):
        if if_match is not None:
            response = live.backend.request(method, suffix, headers={
                "Authorization": f"Bearer {token}", "If-Match": if_match,
            }, json=payload)
        else:
            response = api(method, suffix, token=token, params=params, json=payload)
        body = response.json()
        if response.status_code >= 400:
            raise APIError(response.status_code, code=body.get("error", {}).get("code"))
        if suffix.endswith("/approve"):
            approvals.append((payload.copy(), body["replayed"]))
            if len(approvals) == 1:
                raise APIError(503)
        return body

    monkeypatch.setattr(APIClient, "request", wire)
    ui = AppTest.from_file("frontend/app.py", default_timeout=40).run()
    sign_in(ui, owner.email, owner.password)
    assert not ui.exception and ui.session_state["tm_account"] == owner.id
    ui.session_state["tm_trip_id"] = trip_id
    ui.sidebar.radio(key="tm_page").set_value("Plan trip").run()
    mode(ui, "AI assistant", trip_id)
    send(ui, "Покажи текущий утверждённый маршрут.")
    assert any("Clock Museum" in item.value for item in ui.text)
    assert not any(version["id"] in item.value for item in ui.text)

    send(ui, "שמור בפרופיל שלי שאני אוהב טבע.")
    assert api("GET", "/preferences").json()["interests"] == {}
    button(ui, "Save proposed preferences").click().run()
    assert not ui.exception and api("GET", "/preferences").json()["interests"] == {"nature": 3}

    memory = api("GET", "/memory").json()
    for catalog_id in (ids[4], ids[7]):
        saved = api("PUT", path + "/memory/feedback", json={
            "poi_id": catalog_id, "rating": 5, "revision": memory["revision"],
        })
        status_is(saved, 200, "Save real feedback")
        memory = saved.json()
    assert memory["learned_interests"][0]["weight"] == 2
    send(ui, "Suggest four places for this trip based on my preferences.")
    result = ui.session_state["tm_chat_sessions"][(owner.id, trip_id)].turns[-1].result["evidence"][0]["ranking"]
    assert result["learned_ranking_adjusted"]
    assert {item["category"] for item in result["results"]} >= {"nature", "shopping"}
    assert any("Learned interest" in item.value for item in ui.text)

    send(ui, "Finish the second day at 16:00 and keep mandatory visits.")
    assert not approvals
    assert any("Mandatory visits preserved" in item.value for item in ui.caption)
    assert button(ui, "Approve itinerary changes").disabled
    next(item for item in ui.checkbox if item.label.startswith("I accept")).check().run()
    button(ui, "Approve itinerary changes").click().run()
    assert not ui.exception and len(approvals) == 1 and ui.chat_input[0].disabled
    assert set(approvals[0][0]) == {"input_sha256", "review_sha256", "idempotency_key", "acknowledge_assumptions"}
    button(ui, "Retry the same approval").click().run()
    assert not ui.exception and approvals == [(approvals[0][0], False), (approvals[0][0], True)]
    versions = api("GET", path + "/itinerary/versions").json()["results"]
    current = next(row for row in versions if row["is_current"])
    assert current["id"] != version["id"] and len(versions) == 2
    assert any("Current version 2" in item.value for item in ui.caption)
    assert any("Approved version 2" in item.value for item in ui.markdown)
    assert not any("Review deadline" in item.value for item in ui.caption)
    assert not any(item.label == "Approve itinerary changes" for item in ui.button)

    send(ui, "מה מזג האוויר היום ביעד?")
    assert ui.table and len(weather_paths) == 1 and any("Europe/Paris" in item.value for item in ui.text)
    send(ui, "Как в каталоге классифицируется достопримечательность Music House?")
    assert any("Источник" in item.value and "Каталог" in item.value for item in ui.caption)
    send(ui, "Who was the architect of this attraction?")
    send(ui, "Tell me the forecast and change the itinerary automatically.")
    assert len(llm_paths) == 18 and len(approvals) == 2
    ui.run()
    assert len(llm_paths) == 18

    disabled = api("PUT", "/memory/settings", json={"enabled": False, "revision": memory["revision"]}).json()
    assert not disabled["enabled"] and len(disabled["feedback"]) == 2
    reset = api("POST", "/memory/reset", json={"revision": disabled["revision"]}).json()
    assert reset["feedback"] == [] and reset["learned_interests"] == []
    button(ui, "Sign out").click().run()
    assert "tm_chat_sessions" not in ui.session_state
