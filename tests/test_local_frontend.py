"""Widget-driven Streamlit flow over genuine local FastAPI and Supabase HTTP."""

import os
import secrets
from datetime import date
from types import SimpleNamespace
from uuid import UUID

import duckdb
import pytest

from test_local_supabase_itinerary import cleanup, identities, itinerary_catalog, literal, local_admin
from test_local_supabase_trips import live, status_is


pytestmark = pytest.mark.skipif(
    os.environ.get("TRAVELMIND_RUN_SUPABASE_INTEGRATION") != "1",
    reason="Set TRAVELMIND_RUN_SUPABASE_INTEGRATION=1 to use the existing local Supabase stack.",
)


@pytest.fixture(scope="module")
def live_backend_env(itinerary_catalog):
    # Add the discovery projection only to the disposable fixture, keeping the identity projection intact.
    path = itinerary_catalog["catalog"].with_name("discovery.parquet")
    with duckdb.connect() as db:
        db.sql(
            "SELECT *, 'sightseeing' AS travel_category, 'IT' AS country_iso2_for_use FROM read_parquet(?)",
            params=[str(itinerary_catalog["catalog"])],
        ).write_parquet(str(path))
    return {"TRAVELMIND_POIS_PARQUET": str(path), "TRAVELMIND_POI_REGISTRY": str(itinerary_catalog["registry"])}


def test_streamlit_signup_to_persisted_itinerary(live, local_admin, itinerary_catalog, monkeypatch):
    app_test = pytest.importorskip("streamlit.testing.v1")
    from test_frontend_ui import button, sign_in

    monkeypatch.setenv("TRAVELMIND_BACKEND_URL", str(live.backend.base_url))
    email = f"tm62c-{live.marker}@example.test"
    password = secrets.token_urlsafe(24) + "Aa1!"
    title = f"TM2A {live.marker} M7 frontend"
    admin_headers = {"apikey": live.server_secret}
    account_id = trip_id = None
    _, pois, anchors = identities(itinerary_catalog)
    tracked = {canonical: poi.key.record_id for canonical, poi in zip(anchors, pois, strict=True)}
    try:
        status_is(live.backend.get("/health"), 200, "Readiness on the loopback FastAPI process")
        app = app_test.AppTest.from_file("frontend/app.py", default_timeout=30).run()
        assert not app.sidebar.radio
        credentials = {"email": email, "password": password}
        app.text_input(key="tm_signup_email").set_value(email)
        app.text_input(key="tm_signup_password").set_value(password)
        button(app, "Create account").click().run()
        assert not app.exception and not app.error
        assert app.sidebar.radio[0].value == "My trips"
        assert any(element.value == email for element in app.sidebar.text)
        account_id = local_admin(f"SELECT id FROM auth.users WHERE email={literal(email)};")
        UUID(account_id)

        button(app, "Sign out").click().run()
        assert not app.sidebar.radio
        sign_in(app, email, "incorrect-fixture-password")
        assert "Check your email and password" in app.error[0].value
        sign_in(app, email, password)
        assert app.sidebar.radio[0].value == "My trips"
        token = app.session_state["tm_auth"].access_token
        owner = {"Authorization": f"Bearer {token}"}
        app.text_input[0].set_value(title)
        app.date_input[0].set_value(date(2026, 12, 15))
        app.date_input[1].set_value(date(2026, 12, 17))
        app.number_input[0].set_value(2)
        button(app, "Create trip").click().run()
        assert not app.exception and not app.error
        assert app.sidebar.radio[0].value == "Plan trip"
        trip_id = app.session_state["tm_trip_id"]
        app.sidebar.radio[0].set_value("My trips").run()
        assert any(element.value == title for element in app.text)
        button(app, "Open trip").click().run()

        next(widget for widget in app.text_input if widget.label == "City name").set_value("Rome")
        button(app, "Search destinations").click().run()
        assert len(app.selectbox[0].options) > 1
        assert app.selectbox[0].value is None
        assert not any(widget.label == "Find attractions" for widget in app.button)
        rome = next(option for option in app.selectbox[0].options if "· IT ·" in option).rsplit(" ", 1)[-1]
        app.selectbox[0].select(rome).run()
        app.multiselect[0].select("sightseeing")
        button(app, "Find attractions").click().run()
        assert not app.exception and not app.error
        assert {poi.name for poi in pois} <= {element.value for element in app.text}
        assert sum(element.value.startswith("Sightseeing ·") for element in app.text) == len(pois)
        app.selectbox[1].select(0).run()
        assert button(app, "Save attraction").disabled
        app.date_input[0].set_value(date(2026, 12, 16)).run()
        button(app, "Prepare this day").click().run()
        prepared = app.session_state["tm_drafts"][(trip_id, "2026-12-16")]

        path = f"/trips/{trip_id}/itinerary/items/display"
        saved_id = None
        for _ in range(2):
            button(app, "Save attraction").click().run()
            assert not app.exception and not app.error
            assert "2026-12-16" in app.success[0].value
            names = [element.value for element in app.text if element.value.startswith("1. ")]
            assert names == [f"1. {pois[0].name}"]
            response = live.backend.get(path, headers=owner)
            status_is(response, 200, "Read persisted item with display fields through FastAPI")
            item, = response.json()["results"]
            assert saved_id is None or item["id"] == saved_id
            saved_id = item["id"]
            assert (item["poi_name"], item["trip_date"], item["position"], item["version_id"], item["day_id"]) == (
                pois[0].name, "2026-12-16", 1, prepared["version_id"], prepared["day_id"],
            )
        app.date_input[0].set_value(date(2026, 12, 15)).run()
        button(app, "Prepare this day").click().run()
        button(app, "Save attraction").click().run()
        assert not app.exception and not app.error
        response = live.backend.get(path, headers=owner)
        status_is(response, 200, "List both dates after saving in reverse date order")
        assert [item["trip_date"] for item in response.json()["results"]] == ["2026-12-15", "2026-12-16"]
        status_is(live.backend.get(path), 401, "Anonymous enriched item listing")
        status_is(live.backend.get(path, headers=live.users[0].bearer()), 404, "Cross-user enriched item listing")

        original = app.session_state["tm_auth"]
        app.session_state["tm_auth"] = type(original)(original.access_token, original.refresh_token, 0)
        app.run()
        renewed = app.session_state["tm_auth"]
        assert renewed.expires_at > 0 and not app.error
        secret_response = live.backend.post("/auth/login", json=credentials)
        status_is(secret_response, 200, "Open a separate synthetic session")
        separate = secret_response.json()
        button(app, "Sign out").click().run()
        assert "tm_auth" not in app.session_state and "tm_trip_id" not in app.session_state
        revoked = live.backend.post("/auth/refresh", json={"refresh_token": renewed.refresh_token})
        status_is(revoked, 401, "Signed-out session refresh revoked")
        status_is(live.backend.post("/auth/refresh", json={"refresh_token": separate["refresh_token"]}),
                  200, "Scoped logout preserves another refresh session")
    finally:
        account_id = account_id or local_admin(f"SELECT id FROM auth.users WHERE email={literal(email)};")
        if account_id:
            account_id = str(UUID(account_id))
            found = local_admin(f"SELECT id FROM public.trips WHERE user_id={literal(account_id)} AND title={literal(title)};")
            if found:
                trip_id = str(UUID(found))
                fixture_owner = SimpleNamespace(users=[SimpleNamespace(id=account_id)], marker=live.marker)
                cleanup(local_admin, fixture_owner, trip_id, itinerary_catalog, tracked)
                local_admin(f"""DELETE FROM public.trips WHERE id={literal(trip_id)} AND user_id={literal(account_id)}
                    AND title={literal(title)} AND NOT EXISTS (SELECT 1 FROM public.trip_destinations
                    WHERE trip_id={literal(trip_id)});""")
            assert local_admin(f"SELECT count(*) FROM public.trips WHERE user_id={literal(account_id)};") == "0"
            route = f"/auth/v1/admin/users/{account_id}"
            identity = live.supabase.get(route, headers=admin_headers)
            status_is(identity, 200, "Verify synthetic signup account for cleanup")
            assert identity.json()["email"] == email
            status_is(live.supabase.delete(route, headers=admin_headers), 200, "Delete synthetic signup account")
            status_is(live.supabase.get(route, headers=admin_headers), 404, "Verify signup account cleanup")
