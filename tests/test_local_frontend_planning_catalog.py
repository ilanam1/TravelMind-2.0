"""Drive realistic real-catalog proposals through Streamlit without saving real POIs."""
from datetime import date
import json
import os

import pytest

from frontend.planning_map import map_data
from test_frontend_planning import choose
from test_frontend_ui import AppTest, button, sign_in
from test_local_frontend_planning import select_city
from test_local_supabase_trips import live, live_backend_env, status_is


pytestmark = pytest.mark.skipif(os.environ.get("TRAVELMIND_RUN_SUPABASE_INTEGRATION") != "1",
                                reason="Enable existing loopback Supabase integration.")


def test_streamlit_real_rome_and_paris_proposals(live, monkeypatch):
    monkeypatch.setenv("TRAVELMIND_BACKEND_URL", str(live.backend.base_url))
    owner = live.users[0]
    app = AppTest.from_file("frontend/app.py", default_timeout=45).run()
    sign_in(app, owner.email, owner.password)
    for city, country, geonameid, length, mode, prefs, must in (
        ("Rome", "IT", "3169070", 3, "walking", {"History and culture": 5, "Museums and art": 4}, "wv:wv_0231741"),
        ("Paris", "FR", "2988507", 2, "car", {"Nature": 3, "Shopping": 5}, None),
    ):
        app.sidebar.radio(key="tm_page").set_value("Global preferences").run()
        for interest in ("Nature", "Shopping", "History and culture", "Museums and art"):
            choose(app, "selectbox", interest).select(prefs.get(interest)).run()
        button(app, "Save global preferences").click().run()
        app.sidebar.radio(key="tm_page").set_value("My trips").run()
        app.text_input(key="tm_trip_title").set_value(f"TM2A {live.marker} UI catalog {city}")
        app.date_input(key="tm_trip_start").set_value(date(2026, 12, 15))
        app.date_input(key="tm_trip_end").set_value(date(2026, 12, 14 + length))
        button(app, "Create trip").click().run()
        trip_id = app.session_state["tm_trip_id"]
        app.radio(key=f"tm_mode_{trip_id}").set_value("Trip Planner").run()
        select_city(app, trip_id, city, country, geonameid)
        choose(app, "selectbox", "Fixed breaks").select(1).run()
        choose(app, "selectbox", "Transportation").select(mode).run()
        choose(app, "number_input", "Optimization candidate limit").set_value(12).run()
        if must:
            button(app, "Find planning attractions").click().run()
            choose(app, "multiselect", "Must-visit attractions").select(must).run()
        button(app, "Generate Personalized Itinerary").click().run()
        assert not app.exception and not app.error
        preview = app.session_state["tm_planners"][(owner.id, trip_id)].preview
        result = preview.proposal
        assert result["destination"]["geonameid"] == geonameid and len(result["schedules"]) == length
        assert result["outcome"] == "provisional" and result["selected_visit_count"] > 0
        assert not must or must in result["mandatory_satisfied"]
        markers, _, missing = map_data(result)
        assert len(markers) >= length + result["selected_visit_count"] and not missing
        assert any("Schematic connections" in item.value for item in app.caption)
        versions = live.backend.get(f"/trips/{trip_id}/itinerary/versions", headers=owner.bearer())
        status_is(versions, 200, "Check preview left version list empty")
        assert versions.json()["results"] == []
        names = {item["poi_id"]: item["name"] for item in result["selected"]}
        print("REAL-UI", json.dumps({
            "city": city, "outcome": result["outcome"], "algorithm": result["hybrid"]["selected_algorithm"],
            "interests": sorted({i for item in result["selected"] for i in item["matched_interests"]}),
            "travel": result["travel_minutes"], "waiting": result["waiting_minutes"],
            "days": [{"date": day["date"], "unused": day["unused_minutes"], "visits": [
                [names[item["poi_id"]], item["visit"]["start"], item["visit"]["end"]] for item in day["visits"]
            ]} for day in result["schedules"]],
        }, ensure_ascii=False), flush=True)
