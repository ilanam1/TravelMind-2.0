from datetime import date

import pytest

from frontend.api import APIClient, APIError
from frontend.session import Session

pytest.importorskip("streamlit")
from streamlit.testing.v1 import AppTest


def button(app, label):
    return next(widget for widget in app.button if widget.label == label)


def sign_in(app, email, password):
    app.text_input(key="tm_login_email").set_value(email)
    app.text_input(key="tm_login_password").set_value(password)
    return button(app, "Sign in").click().run()


def test_protected_navigation_failed_login_and_expiry(monkeypatch):
    calls = []

    def request(_self, method, path, **options):
        calls.append(path)
        if path == "/auth/login":
            raise APIError(401, "Could not sign in.")
        if path == "/auth/refresh":
            raise APIError(401)
        pytest.fail("Protected navigation was rendered without a validated session")

    monkeypatch.setattr(APIClient, "request", request)
    app = AppTest.from_file("frontend/app.py").run()
    assert not app.sidebar.radio and not calls
    sign_in(app, "person@example.test", "test-password")
    assert not app.sidebar.radio and app.error[0].value == "Could not sign in."
    app.session_state["tm_auth"] = Session("old", "expired", 0)
    app.run()
    assert not app.exception and not app.sidebar.radio
    assert "session expired" in app.info[0].value
    assert calls == ["/auth/login", "/auth/refresh"]


def test_trip_date_validation_and_api_error(monkeypatch):
    calls = []

    def request(_self, method, path, **options):
        calls.append((method, path))
        if path == "/auth/me":
            return {"email": "person@example.test"}
        if method == "GET" and path == "/trips":
            return {"results": []}
        raise APIError(503)

    monkeypatch.setattr(APIClient, "request", request)
    app = AppTest.from_file("frontend/app.py")
    app.session_state["tm_auth"] = Session("token", "refresh", 4_000_000_000)
    app.run()
    assert app.sidebar.radio[0].value == "My trips"
    assert "No trips" in app.info[0].value
    app.text_input[0].set_value("Test trip")
    app.date_input[0].set_value(date(2026, 12, 20))
    app.date_input[1].set_value(date(2026, 12, 19))
    button(app, "Create trip").click().run()
    assert "end date" in app.warning[0].value
    assert ("POST", "/trips") not in calls
    app.date_input[1].set_value(date(2026, 12, 21))
    button(app, "Create trip").click().run()
    assert ("POST", "/trips") in calls
    assert "unavailable" in app.error[0].value
    assert app.sidebar.radio[0].value == "My trips"


def test_streamlit_uses_saved_destination_for_discovery(monkeypatch):
    from test_trips import OWNER, PARIS_US, TRIP, TRIP_ID

    observed = []

    def request(_self, method, path, **options):
        assert method == "GET"
        if path == "/auth/me":
            return {"id": OWNER, "email": "person@example.test"}
        if path == f"/trips/{TRIP_ID}":
            return {**TRIP, "destination": PARIS_US}
        if path == f"/trips/{TRIP_ID}/itinerary/items/display":
            return {"results": []}
        if path == "/pois/search":
            observed.append(options["params"])
            return {"results": []}
        pytest.fail(f"Unexpected request: {path}")

    monkeypatch.setattr(APIClient, "request", request)
    app = AppTest.from_file("frontend/app.py")
    app.session_state["tm_auth"] = Session("token", "refresh", 4_000_000_000)
    app.session_state["tm_page"] = "Plan trip"
    app.session_state["tm_trip_id"] = TRIP_ID
    app.run()
    assert not app.exception
    assert any("Paris, US" in caption.value for caption in app.caption)
    assert all(widget.label != "Search destinations" for widget in app.button)
    button(app, "Find attractions").click().run()
    assert not app.exception
    params, = observed
    assert (params["latitude"], params["longitude"]) == (PARIS_US["latitude"], PARIS_US["longitude"])
