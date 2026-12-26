from datetime import date

import pytest

from frontend.api import APIClient, APIError
from frontend.session import Session
from test_frontend_ui import AppTest, button
from test_trips import OWNER, OTHER, TRIP_ID


SECOND_TRIP = "eee28825-98e2-4551-8e6e-fc00c9dd5ff4"
POI_ID = "wv:wv_0231741"
TRIP_DAY = "2026-12-16"
DESTINATIONS = [
    {"geonameid": "0001", "name": "Rome", "country_code": "IT", "latitude": 41.9, "longitude": 12.5},
    {"geonameid": "0002", "name": "Paris", "country_code": "FR", "latitude": 48.8, "longitude": 2.3},
]


def select_label(app, label):
    return next(item for item in app.selectbox if item.label == label)


def destination(app, identifier="0001"):
    app.text_input(key=f"tm_city_query_{TRIP_ID}").set_value("Rome")
    button(app, "Search destinations").click().run()
    select_label(app, "Destination").select(identifier).run()


class LocalUIBackend:
    def __init__(self):
        self.saved = {"/preferences": {"food": 5, "nightlife": 0},
                      f"/trips/{TRIP_ID}/preferences": {"nature": 3},
                      f"/trips/{SECOND_TRIP}/preferences": {"food": 2}}
        self.revision = 1
        self.trip_status = "draft"
        self.calls = []
        self.items = []
        self.batch_changes = {}
        self.data_error = {}
        self.day = {"day_id": "day", "version_id": "version", "trip_date": TRIP_DAY, "day_number": 2, "version_number": 1}

    def request(self, method, path, **options):
        self.calls.append((method, path, options))
        token = options.get("token")
        error = self.data_error.get((method, path))
        if error:
            raise error
        if path == "/auth/me":
            return {"id": OWNER if token == "owner" else OTHER, "email": f"{token}@example.test"}
        if path == "/auth/logout":
            return {}
        if path == "/trips":
            return {"results": [self.trip(trip) for trip in (TRIP_ID, SECOND_TRIP)] if token == "owner" else []}
        if path in self.saved:
            values = self.saved[path]
            if method == "PATCH":
                assert options["if_match"] == f'"2026-12-07T10:00:{self.revision:02d}Z"'
                assert set(options["payload"]) == {"interests", "unset_interests"}
                for key in options["payload"]["unset_interests"]:
                    values.pop(key, None)
                values.update(options["payload"]["interests"])
                self.revision += 1
            interests = values.copy() if token == "owner" else {}
            return {"interests": interests, "updated_at": f"2026-12-07T10:00:{self.revision:02d}Z"}
        if path.endswith("/itinerary/items/display"):
            return {"results": self.items.copy()}
        if path.endswith("/itinerary/draft"):
            assert options["payload"] == {"trip_date": TRIP_DAY}
            return self.day
        if path.endswith("/itinerary/selections"):
            assert options["payload"] == {"poi_id": POI_ID, "day_id": "day", "version_id": "version"}
            self.items = [{"trip_date": TRIP_DAY, "version_number": 1, "position": 1, "poi_name": "Colosseum"}]
            return {"id": "selected", "trip_id": TRIP_ID, "day_id": "day", "version_id": "version"}
        if path == "/destinations/search":
            return {"results": DESTINATIONS}
        if path.endswith("/recommendations"):
            return self.batch(path.split("/")[2], options["payload"])
        if path in {f"/trips/{TRIP_ID}", f"/trips/{SECOND_TRIP}"}:
            return self.trip(path.split("/")[-1])
        pytest.fail(f"Unexpected UI request {method} {path}")

    def trip(self, trip_id):
        return {"id": trip_id, "title": f"Test trip {trip_id}", "status": self.trip_status,
                "start_date": "2026-12-15", "end_date": "2026-12-18", "travelers_count": 1}

    def batch(self, trip_id, payload):
        return {
            "trip_id": trip_id, "destination": next(row for row in DESTINATIONS if row["geonameid"] == payload["geonameid"]),
            "radius_km": payload["radius_km"], "requested_limit": payload["limit"],
            "interest_coverage": {"history_culture": 8, "food": 0}, "personalization_available": True,
            "unsupported_interests": ["food"], "result_count": 1, "candidate_count": 20,
            "enrichment_available": True, "enrichment_status": "matched",
            "preferences": {"interests": [{"interest": "history_culture", "weight": 5, "origin": "trip"}]},
            "results": [{"poi_id": POI_ID, "name": "Colosseum", "category": "sightseeing", "distance_km": 1.65,
                         "final_score": 96.8, "interest_score": 1.0, "distance_score": 0.79,
                         "interest_evidence_insufficient": True, "feature_profile": {"conflicting_sources": True,
                                                                                   "source_metadata_incomplete": True},
                         "matched_interests": [{"interest": "history_culture", "evidence": {
                             "provider": "wikivoyage", "field": "section_title", "value": "Ancient Rome",
                             "reference": "enwikivoyage:10:wv_20:wv_section_30",
                         }}], "price": "Injected price", "opening_hours": "Injected opening hours"}],
        } | self.batch_changes


@pytest.fixture
def ui(monkeypatch):
    backend = LocalUIBackend()
    monkeypatch.setattr(APIClient, "request", lambda _api, *args, **kwargs: backend.request(*args, **kwargs))
    app = AppTest.from_file("frontend/app.py")
    app.session_state["tm_auth"] = Session("owner", "refresh", 4_000_000_000)
    app.session_state["tm_trip_id"] = TRIP_ID
    app.run()
    return app, backend


def navigate(app, page):
    app.sidebar.radio(key="tm_page").set_value(page).run()
    assert not app.exception


def mode(app, name, trip_id=TRIP_ID):
    app.radio(key=f"tm_mode_{trip_id}").set_value(name).run()
    assert not app.exception


def captions(app):
    return " ".join(item.value for item in app.caption)


def test_global_partial_save_and_unset(ui):
    app, backend = ui
    navigate(app, "Global preferences")
    assert len(app.selectbox) == 8
    assert select_label(app, "Food and drink").value == 5
    assert select_label(app, "Nightlife").value == 0
    assert select_label(app, "Nature").value is None
    select_label(app, "Nature").select(0).run()
    select_label(app, "Nightlife").select(None).run()
    assert not any(method == "PATCH" for method, _, _ in backend.calls)
    button(app, "Save global preferences").click().run()
    assert not app.exception and app.success
    calls = [options["payload"] for method, path, options in backend.calls if method == "PATCH" and path == "/preferences"]
    assert calls == [{"interests": {"nature": 0}, "unset_interests": ["nightlife"]}]
    assert select_label(app, "Nature").value == 0
    assert select_label(app, "Nightlife").value is None
    assert backend.saved["/preferences"] == {"food": 5, "nature": 0}


@pytest.mark.parametrize("status", [409, 412])
def test_conflict_preserves_intent_until_refresh_and_explicit_retry(ui, status):
    app, backend = ui
    navigate(app, "Global preferences")
    select_label(app, "Food and drink").select(3).run()
    backend.data_error["PATCH", "/preferences"] = APIError(status, code="preference_conflict")
    button(app, "Save global preferences").click().run()
    assert select_label(app, "Food and drink").value == 3
    assert button(app, "Save global preferences").disabled
    assert "Refresh saved preferences" in app.warning[0].value
    backend.saved["/preferences"].update(nature=4, food=2)
    backend.revision += 1
    del backend.data_error["PATCH", "/preferences"]
    button(app, "Refresh saved preferences").click().run()
    assert select_label(app, "Food and drink").value == 3
    assert select_label(app, "Nature").value == 4
    assert backend.saved["/preferences"]["food"] == 2
    button(app, "Save global preferences").click().run()
    assert backend.saved["/preferences"] == {"food": 3, "nature": 4, "nightlife": 0}


def test_trip_inheritance_override_and_read_only_state(ui):
    app, backend = ui
    navigate(app, "Plan trip")
    mode(app, "Trip preferences")
    assert select_label(app, "Food and drink").value is None
    assert "Effective 5 · Global preference" in captions(app)
    select_label(app, "Food and drink").select(0).run()
    assert "Effective 0 · Trip override" in captions(app)
    button(app, "Save trip preferences").click().run()
    assert backend.saved[f"/trips/{TRIP_ID}/preferences"] == {"nature": 3, "food": 0}
    select_label(app, "Food and drink").select(None).run()
    assert "Effective 5 · Global preference" in captions(app)
    button(app, "Save trip preferences").click().run()
    assert backend.saved[f"/trips/{TRIP_ID}/preferences"] == {"nature": 3}
    backend.trip_status = "active"
    app.run()
    assert not app.exception and not app.selectbox
    assert any("while the trip is a draft" in info.value for info in app.info)
    assert not any(widget.label == "Save trip preferences" for widget in app.button)


def test_generate_saved_only_and_save_with_verified_day_then_refresh(ui):
    app, backend = ui
    navigate(app, "Plan trip")
    destination(app)
    mode(app, "Trip preferences")
    select_label(app, "Food and drink").select(0).run()
    mode(app, "Recommendations")
    assert select_label(app, "Destination").value == "0001"
    assert button(app, "Generate recommendations").disabled
    mode(app, "Trip preferences")
    button(app, "Save trip preferences").click().run()
    mode(app, "Recommendations")
    app.multiselect(key=f"tm_rec_excluded_{TRIP_ID}").select("support").run()
    button(app, "Generate recommendations").click().run()
    assert not app.exception and not app.error
    assert any(item.value == "Colosseum" for item in app.text)
    assert "Algorithmic match score 96.8/100" in captions(app)
    assert "No supporting evidence in this search for Food and drink" in captions(app)
    assert any("enwikivoyage:10:wv_20:wv_section_30" in item.value for item in app.text)
    assert not any("Injected" in item.value for item in [*app.text, *app.caption])
    assert button(app, "Add to itinerary").disabled
    app.run()
    post = [(path, opts["payload"]) for method, path, opts in backend.calls if method == "POST"]
    assert post == [(f"/trips/{TRIP_ID}/recommendations", {
        "geonameid": "0001", "radius_km": 10.0, "limit": 20, "excluded_categories": ["support"], "method": "personalized",
    })]
    app.date_input(key=f"tm_day_{TRIP_ID}").set_value(date.fromisoformat(TRIP_DAY)).run()
    button(app, "Prepare this day").click().run()
    backend.data_error["POST", f"/trips/{TRIP_ID}/itinerary/selections"] = APIError(503)
    button(app, "Add to itinerary").click().run()
    assert app.error and not app.success and not backend.items
    del backend.data_error["POST", f"/trips/{TRIP_ID}/itinerary/selections"]
    button(app, "Add to itinerary").click().run()
    assert app.success and any(item.value == "1. Colosseum" for item in app.text)
    assert app.session_state["tm_trip_id"] == TRIP_ID
    assert backend.calls[-1][1].endswith("/itinerary/items/display")


def test_memory_feedback_uses_backend_profile_and_compares_refreshed_scores(ui, monkeypatch):
    app, backend = ui
    base_request = backend.request
    revision = "00000000-0000-0000-0000-000000000000"
    profile = {"revision": revision, "writable": True, "enabled": True, "feedback": [], "learned_interests": []}
    submissions = []

    def request(method, path, **options):
        if method == "GET" and path == "/memory":
            return profile
        if method == "PUT" and path == f"/trips/{TRIP_ID}/memory/feedback":
            submissions.append(options["payload"])
            return profile | {"revision": "00000000-0000-0000-0000-000000000001",
                              "feedback": [{"poi_id": "canonical-id", "catalog_id": POI_ID, "poi_name": "Colosseum",
                                            "rating": 5, "updated_at": TRIP_DAY}],
                              "learned_interests": [{"interest": "history_culture", "weight": None,
                                                     "feedback_count": 1, "confidence": 0.27}]}
        response = base_request(method, path, **options)
        if submissions and path.endswith("/recommendations"):
            response["results"][0]["final_score"] = 92.5
        return response

    monkeypatch.setattr(backend, "request", request)
    navigate(app, "Plan trip")
    mode(app, "Recommendations")
    destination(app)
    button(app, "Generate recommendations").click().run()
    select_label(app, "Rate this recommendation").select(5).run()
    button(app, "Save rating").click().run()
    assert submissions == [{"revision": revision, "poi_id": POI_ID, "rating": 5}]
    assert app.success and not app.exception
    assert any("Collecting evidence" in item.value and "1 rating" in item.value for item in app.text)
    button(app, "Generate recommendations").click().run()
    assert any("96.8 → #1 · 92.5" in item.value for item in app.text)


@pytest.mark.parametrize(("changes", "message"), [
    ({"interest_coverage": {}, "unsupported_interests": []}, "ordered by proximity"),
    ({"personalization_available": False}, "candidate pool has no evidence"),
    ({"results": [], "result_count": 0, "candidate_count": 0}, "No eligible places"),
    ({"enrichment_available": False, "enrichment_status": "unavailable"}, "could not be read"),
    ({"enrichment_available": False, "enrichment_status": "stale"}, "out of date"),
    ({"enrichment_available": False, "enrichment_status": "missing"}, "dataset is missing"),
])
def test_coverage_and_fallback_states(ui, changes, message):
    app, backend = ui
    backend.batch_changes.update(changes)
    navigate(app, "Plan trip")
    mode(app, "Recommendations")
    destination(app)
    button(app, "Generate recommendations").click().run()
    assert not app.exception
    assert message in " ".join(item.value for item in [*app.info, *app.warning, *app.caption])


def test_stale_results_and_private_account_and_trip_state(ui):
    app, _ = ui
    navigate(app, "Plan trip")
    mode(app, "Recommendations")
    destination(app)
    button(app, "Generate recommendations").click().run()
    assert "tm_recommendations" in app.session_state
    app.number_input(key=f"tm_rec_limit_{TRIP_ID}").set_value(10).run()
    assert "tm_recommendations" not in app.session_state
    button(app, "Generate recommendations").click().run()
    select_label(app, "Destination").select("0002").run()
    assert "tm_recommendations" not in app.session_state
    button(app, "Generate recommendations").click().run()
    mode(app, "Trip preferences")
    select_label(app, "Food and drink").select(1).run()
    button(app, "Save trip preferences").click().run()
    assert "tm_recommendations" not in app.session_state
    mode(app, "Recommendations")
    button(app, "Generate recommendations").click().run()
    navigate(app, "My trips")
    app.button(key=f"tm_open_{SECOND_TRIP}").click().run()
    assert "tm_recommendations" not in app.session_state
    mode(app, "Trip preferences", SECOND_TRIP)
    assert select_label(app, "Food and drink").value == 2
    app.session_state["tm_auth"] = Session("other", "refresh-other", 4_000_000_000)
    app.run()
    assert app.session_state["tm_account"] == OTHER
    assert "tm_trip_id" not in app.session_state and not any("tm_preferences" in key for key in app.session_state.filtered_state)
    assert app.sidebar.radio(key="tm_page").value == "My trips"
    navigate(app, "Global preferences")
    assert select_label(app, "Food and drink").value is None
    button(app, "Sign out").click().run()
    assert not app.sidebar.radio and "tm_preferences_global" not in app.session_state


def test_frontend_refresh_failure_clears_recommendation_results_and_editors(ui):
    app, backend = ui
    navigate(app, "Global preferences")
    select_label(app, "Nature").select(2).run()
    app.session_state["tm_recommendations"] = ("private test data", {})
    app.session_state["tm_auth"] = Session("owner", "expired", 0)
    backend.data_error["POST", "/auth/refresh"] = APIError(401)
    app.run()
    assert not app.exception and not app.sidebar.radio
    assert "session expired" in app.info[0].value
    assert not {"tm_auth", "tm_trip_id", "tm_preferences_global", "tm_recommendations"} & app.session_state.filtered_state.keys()
