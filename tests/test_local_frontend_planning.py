"""Real Streamlit planning and transactional approval on the guarded loopback stack."""
from datetime import date, time
import os

import pytest

from frontend.api import APIClient, APIError
from frontend.planning_map import map_data
from test_frontend_planning import check_ack, choose
from test_frontend_ui import AppTest, button, sign_in
from test_local_supabase_itinerary import literal, local_admin
from test_local_supabase_planning import live_backend_env, planning_catalog, scenario
from test_local_supabase_trips import live, status_is


pytestmark = pytest.mark.skipif(os.environ.get("TRAVELMIND_RUN_SUPABASE_INTEGRATION") != "1",
                                reason="Enable existing loopback Supabase integration.")


def open_trip(app, trip_id):
    app.sidebar.radio(key="tm_page").set_value("My trips").run()
    app.button(key=f"tm_open_{trip_id}").click().run()


def select_city(app, trip_id, city, country, geonameid):
    app.text_input(key=f"tm_city_query_{trip_id}").set_value(city)
    app.text_input(key=f"tm_country_query_{trip_id}").set_value(country)
    button(app, "Search destinations").click().run()
    choose(app, "selectbox", "Destination").select(geonameid).run()


def test_streamlit_planning_approval_history_and_account_isolation(live, local_admin, planning_catalog, scenario, monkeypatch):
    path, auth, trip_id = scenario
    monkeypatch.setenv("TRAVELMIND_BACKEND_URL", str(live.backend.base_url))
    owner, other = live.users
    app = AppTest.from_file("frontend/app.py", default_timeout=45).run()
    sign_in(app, owner.email, owner.password)
    app.sidebar.radio(key="tm_page").set_value("Global preferences").run()
    choose(app, "selectbox", "History and culture").select(5).run()
    button(app, "Save global preferences").click().run()
    open_trip(app, trip_id)
    app.radio(key=f"tm_mode_{trip_id}").set_value("Trip preferences").run()
    choose(app, "selectbox", "Museums and art").select(3).run()
    button(app, "Save trip preferences").click().run()
    app.radio(key=f"tm_mode_{trip_id}").set_value("Nearby attractions").run()
    select_city(app, trip_id, "Paris", "FR", "2988507")
    button(app, "Find attractions").click().run()
    app.radio(key=f"tm_mode_{trip_id}").set_value("Trip Planner").run()
    assert choose(app, "selectbox", "Destination").value == "2988507"
    app.date_input(key=next(item.key for item in app.date_input if item.label == "Last planning date")).set_value(
        date(2026, 12, 16),
    ).run()
    choose(app, "radio", "Planning mode").set_value("selected_visits").run()
    choose(app, "number_input", "Maximum visits per day").set_value(1).run()
    choose(app, "selectbox", "Fixed breaks").select(1).run()
    mandatory = [row["poi_id"] for row in planning_catalog["rows"][:2]]
    choose(app, "multiselect", "Must-visit attractions").set_value(mandatory).run()
    button(app, "Generate Personalized Itinerary").click().run()
    assert not app.exception and not app.error
    planner = app.session_state["tm_planners"][(owner.id, trip_id)]
    first = planner.preview.proposal
    assert first["outcome"] == "provisional" and first["mandatory_satisfied"] == mandatory
    assert len(first["schedules"]) == 2 and all(day["breaks"] for day in first["schedules"])
    markers, _, missing = map_data(first)
    trusted_marker = next(item for item in markers if item["ref"] == mandatory[1])
    trusted_source = planning_catalog["rows"][1]
    assert trusted_marker["position"] == (trusted_source["longitude"], trusted_source["latitude"]) and not missing
    assert any("Schematic connections" in item.value for item in app.caption)
    assert any(trusted_source["name"] in item.value for item in app.text)
    assert local_admin(f"""SELECT (SELECT count(*) FROM public.itinerary_versions WHERE trip_id={literal(trip_id)}),
                                      (SELECT count(*) FROM public.trip_days WHERE trip_id={literal(trip_id)});""") == "0|0"
    assert not planning_catalog["registry"].exists()

    sent = []
    real_request = APIClient.request

    def simulate_lost_response(self, method, route, **options):
        result = real_request(self, method, route, **options)
        if route.endswith("/approve"):
            sent.append(options["payload"])
            if len(sent) == 1:
                raise APIError(503, "The approval response was lost.")
        return result

    monkeypatch.setattr(APIClient, "request", simulate_lost_response)
    assert not check_ack(app).value and button(app, "Approve & Save Itinerary").disabled
    check_ack(app).check().run()
    button(app, "Approve & Save Itinerary").click().run()
    assert local_admin(f"SELECT count(*) FROM public.itinerary_versions WHERE trip_id={literal(trip_id)}") == "1"
    button(app, "Retry the same approval").click().run()
    assert sent[0] == sent[1]
    assert any("saved as version 1" in item.value for item in app.success)
    initial = planner.accepted
    original_snapshot = initial["plan_snapshot"]
    assert original_snapshot["proposal"] == first and len(initial["items"]) == 2
    assert all(item["planned_start"] and item["planned_end"] for item in initial["items"])

    choose(app, "time_input", "Day starts").set_value(time(10)).run()
    button(app, "Generate Personalized Itinerary").click().run()
    assert planner.preview.proposal["input_sha256"] != first["input_sha256"] and not check_ack(app).value
    check_ack(app).check().run()
    button(app, "Approve & Save Itinerary").click().run()
    assert any("saved as version 2" in item.value for item in app.success)
    app.radio(key=f"tm_mode_{trip_id}").set_value("Saved Itineraries").run()
    assert any(item.value == "Version 2 · Active · Current" for item in app.text)
    choose(app, "selectbox", "Saved version").select(initial["id"]).run()
    button(app, "Open saved version").click().run()
    assert planner.opened["plan_snapshot"] == original_snapshot and planner.opened["status"] == "superseded"

    app.radio(key=f"tm_mode_{trip_id}").set_value("Nearby attractions").run()
    app.date_input(key=f"tm_day_{trip_id}").set_value(date(2026, 12, 16)).run()
    button(app, "Prepare this day").click().run()
    choose(app, "selectbox", "Attraction to save").select(2).run()
    button(app, "Save attraction").click().run()
    assert any("Attraction is on your itinerary" in item.value for item in app.success)
    app.radio(key=f"tm_mode_{trip_id}").set_value("Saved Itineraries").run()
    assert any(item.value == "Version 3 · Draft" for item in app.text)
    assert any(item.value == "Version 2 · Active · Current" for item in app.text)

    button(app, "Sign out").click().run()
    assert "tm_planners" not in app.session_state
    sign_in(app, other.email, other.password)
    assert app.session_state["tm_account"] == other.id and "tm_planners" not in app.session_state
    status_is(live.backend.get(path + f"/itinerary/versions/{initial['id']}", headers=other.bearer()), 404,
              "Hide historical itinerary from synthetic User B")
    status_is(live.backend.get(path + f"/planning/proposals/{first['proposal_id']}", headers=other.bearer()), 404,
              "Hide planning proposal from synthetic User B")
