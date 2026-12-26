"""Streamlit widgets over the real local FastAPI and Supabase stack."""

import os
from datetime import date
from uuid import uuid5

import pytest

from backend.catalog_identity import TrustedPOICatalog
from backend.db import DuckDBQueryService
from backend.poi_registry import REGISTRY_UUID_NAMESPACE
from test_frontend_recommendations import select_label
from test_frontend_ui import AppTest, button, sign_in
from test_local_recommendation_api import checked, controlled_catalog, live_backend_env
from test_local_supabase_itinerary import cleanup, literal, local_admin
from test_local_supabase_trips import live, status_is

pytestmark = pytest.mark.skipif(
    os.environ.get("TRAVELMIND_RUN_SUPABASE_INTEGRATION") != "1",
    reason="Set TRAVELMIND_RUN_SUPABASE_INTEGRATION=1 to use the existing local Supabase stack.",
)


def test_streamlit_preferences_to_ranked_save_and_account_isolation(live, local_admin, controlled_catalog, monkeypatch):
    monkeypatch.setenv("TRAVELMIND_BACKEND_URL", str(live.backend.base_url))
    owner, other = live.users
    app = AppTest.from_file("frontend/app.py", default_timeout=40).run()
    sign_in(app, owner.email, owner.password)
    app.sidebar.radio(key="tm_page").set_value("Global preferences").run()
    assert select_label(app, "Food and drink").value is None
    select_label(app, "Food and drink").select(5).run()
    select_label(app, "Nature").select(1).run()
    button(app, "Save global preferences").click().run()
    assert not app.exception and not app.error and app.success
    preferences = checked(live.backend.get("/preferences", headers=owner.bearer()), 200, "Read global preference from API")
    assert preferences["interests"] == {"food": 5, "nature": 1}

    app.sidebar.radio(key="tm_page").set_value("My trips").run()
    title = f"TM2A {live.marker} M7 recommendations UI"
    app.text_input(key="tm_trip_title").set_value(title)
    app.date_input(key="tm_trip_start").set_value(date(2026, 12, 15))
    app.date_input(key="tm_trip_end").set_value(date(2026, 12, 18))
    button(app, "Create trip").click().run()
    assert not app.exception and not app.error
    trip_id = app.session_state["tm_trip_id"]
    trip_path = f"/trips/{trip_id}"
    headers = owner.bearer()
    catalog = TrustedPOICatalog(DuckDBQueryService(), controlled_catalog["catalog"])
    poi = catalog.lookup(controlled_catalog["rows"][0]["poi_id"])
    canonical = uuid5(REGISTRY_UUID_NAMESPACE, f"{poi.key.namespace}\x00{poi.key.record_id}")
    try:
        app.text_input(key=f"tm_city_query_{trip_id}").set_value("Paris")
        app.text_input(key=f"tm_country_query_{trip_id}").set_value("FR")
        button(app, "Search destinations").click().run()
        select_label(app, "Destination").select("0001").run()
        assert any("GeoNames 0001" in item.value for item in app.caption)
        app.radio(key=f"tm_mode_{trip_id}").set_value("Trip preferences").run()
        assert select_label(app, "Food and drink").value is None
        select_label(app, "Food and drink").select(0).run()
        button(app, "Save trip preferences").click().run()
        assert "Effective 0 · Trip override" in [item.value for item in app.caption]
        saved = checked(live.backend.get(trip_path + "/preferences", headers=headers), 200, "Read trip override from API")
        assert saved["interests"] == {"food": 0}

        app.radio(key=f"tm_mode_{trip_id}").set_value("Recommendations").run()
        assert select_label(app, "Destination").value == "0001"
        button(app, "Generate recommendations").click().run()
        assert not app.exception and not app.error
        first = app.session_state["tm_recommendations"][1]
        assert first["results"][0]["poi_id"] == controlled_catalog["rows"][1]["poi_id"]
        assert button(app, "Add to itinerary").disabled
        assert not controlled_catalog["registry"].exists()
        assert local_admin(f"SELECT count(*) FROM public.itinerary_versions WHERE trip_id={literal(trip_id)};") == "0"

        app.radio(key=f"tm_mode_{trip_id}").set_value("Trip preferences").run()
        select_label(app, "Food and drink").select(None).run()
        button(app, "Save trip preferences").click().run()
        assert "tm_recommendations" not in app.session_state
        assert "Effective 5 · Global preference" in [item.value for item in app.caption]
        app.radio(key=f"tm_mode_{trip_id}").set_value("Recommendations").run()
        button(app, "Generate recommendations").click().run()
        second = app.session_state["tm_recommendations"][1]
        assert second["results"][0]["poi_id"] == poi.catalog_id
        assert any(item["interest"] == "food" and item["origin"] == "global" and item["weight"] == 5
                   for item in second["preferences"]["interests"])
        assert any("OpenStreetMap primary category" in item.value for item in app.text)
        assert not controlled_catalog["registry"].exists()

        app.date_input(key=f"tm_day_{trip_id}").set_value(date(2026, 12, 16)).run()
        button(app, "Prepare this day").click().run()
        app.button(key=f"tm_add_recommended_{trip_id}_{poi.catalog_id}").click().run()
        assert not app.exception and not app.error and app.success
        button(app, "Refresh itinerary").click().run()
        assert any(item.value == f"1. {poi.name}" for item in app.text)
        saved = checked(live.backend.get(trip_path + "/itinerary/items/display", headers=headers), 200, "List saved itinerary")
        item, = saved["results"]
        assert (item["poi_id"], item["poi_name"], item["trip_date"]) == (str(canonical), poi.name, "2026-12-16")

        button(app, "Sign out").click().run()
        assert not app.sidebar.radio
        assert not any(key.startswith(("tm_preference", "tm_recommendation", "tm_trip", "tm_drafts", "tm_search_center"))
                       for key in app.session_state.filtered_state)
        sign_in(app, other.email, other.password)
        assert app.session_state["tm_account"] == other.id
        assert not any(item.value == title for item in app.text)
        app.sidebar.radio(key="tm_page").set_value("Global preferences").run()
        assert select_label(app, "Food and drink").value is None
        status_is(live.backend.get(trip_path + "/preferences", headers=other.bearer()), 404, "Reject cross-user trip prefs")
        status_is(live.backend.get(trip_path + "/itinerary/items/display", headers=other.bearer()), 404, "Hide saved trip")
        button(app, "Sign out").click().run()
    finally:
        cleanup(local_admin, live, trip_id, controlled_catalog, {canonical: poi.key.record_id})
