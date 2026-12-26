from copy import deepcopy
from datetime import UTC, date, datetime, timedelta
import json
from uuid import UUID, uuid4

import pytest

from frontend.api import APIClient, APIError
from frontend.itinerary_view import clock, day_segments
from frontend.planning_client import ApprovalAttempt, PlanningClient
from frontend.planning_inputs import input_fingerprint, validate_inputs
from frontend.planning_map import build_deck, map_data, view_state
from frontend.session import Session
from test_frontend_ui import AppTest, button


ACCOUNT = str(UUID(int=1))
TRIP = str(UUID(int=2))
OTHER_TRIP = str(UUID(int=3))
TODAY = "2026-12-15"
TOMORROW = "2026-12-16"
CATALOG_ID = "wv:wv_0206834"
CENTER = {"latitude": 48.8534, "longitude": 2.3488}
POINT = {"latitude": 48.8505, "longitude": 2.3441}
CITY = {"name": "Paris", "geonameid": "2988507", "country_code": "FR", "timezone": "Europe/Paris", **CENTER}
TRIP_DATA = {"id": TRIP, "title": "Paris trip", "status": "draft", "start_date": TODAY, "end_date": TOMORROW,
             "updated_at": "2026-12-09T10:00:00Z", "travelers_count": 1}
POI = {"poi_id": CATALOG_ID, "name": "Musée national du Moyen Âge", "category": "sightseeing",
       "coordinates": POINT, "matched_interests": ["history_culture"], "recommendation_score": 88.5}


def preview(*, expired=False, approvable=True):
    now = datetime.now(UTC)
    proposal = {
        "trip_id": TRIP, "proposal_id": str(uuid4()), "input_sha256": "a" * 64,
        "destination": {"name": "Paris", "geonameid": "2988507", "timezone": "Europe/Paris"},
        "outcome": "provisional" if approvable else "missing_required_information",
        "schedules": [{
            "date": TODAY, "start_ref": "center", "end_ref": "center", "start_location": CENTER, "end_location": CENTER,
            "elapsed": {"start": 540, "end": 660}, "end_arrival": 660, "unused_minutes": 420,
            "legs": [{"origin": "center", "destination": CATALOG_ID, "depart": 540, "arrive": 555, "basis": "estimated"},
                     {"origin": CATALOG_ID, "destination": "center", "depart": 645, "arrive": 660, "basis": "estimated"}],
            "visits": [{"poi_id": CATALOG_ID, "order": 1, "arrival": 555, "visit": {"start": 570, "end": 630},
                        "duration_basis": "estimated", "opening_status": "unknown"}],
            "waiting": [{"start": 555, "end": 570}], "breaks": [{"start": 630, "end": 645}],
        }, {
            "date": TOMORROW, "start_ref": "second-center", "end_ref": "second-center",
            "start_location": CENTER, "end_location": CENTER, "elapsed": {"start": 540, "end": 540},
            "end_arrival": 540, "unused_minutes": 540, "visits": [], "legs": [], "waiting": [], "breaks": [],
        }] if approvable else [],
        "selected": [POI] if approvable else [], "selected_visit_count": int(approvable), "objective": 900,
        "travel_minutes": 30, "visit_minutes": 60, "waiting_minutes": 15, "break_minutes": 15,
        "mandatory_poi_ids": [CATALOG_ID], "mandatory_satisfied": [CATALOG_ID] if approvable else [],
        "warnings": ["Opening hours remain unverified."], "assumptions": ["Travel minutes are estimates."],
        "omitted": [] if approvable else [{"poi_id": CATALOG_ID, "code": "hours_unknown"}],
        "hybrid": {"selected_algorithm": "greedy", "modeled_optimality": False},
    }
    deadline = now + timedelta(minutes=-1 if expired else 30)
    return {"proposal": proposal, "approvable": approvable, "acknowledgment_required": approvable,
            "created_at": (now - timedelta(minutes=2)).isoformat(),
            "expires_at": deadline.isoformat() if approvable else None}


def plan_payload():
    return {"geonameid": "2988507", "mode": "selected_visits", "mandatory_poi_ids": [CATALOG_ID],
            "days": [{"date": TODAY, "start": "09:00", "end": "18:00", "breaks": [{"start": 780, "end": 840}]}]}


@pytest.mark.parametrize("variant", ["outside", "reverse", "bus", "too_many", "date_limit", "empty", "break", "overlap",
                                     "excluded", "no_mandatory"])
def test_planning_validation_rejects_unsupported_inputs(variant):
    payload = plan_payload()
    day = payload["days"][0]
    if variant == "outside":
        day["date"] = "2026-12-14"
    elif variant == "reverse":
        day["end"] = "08:59"
    elif variant == "bus":
        payload["transport"] = "transit"
    elif variant == "too_many":
        payload["candidate_limit"] = 61
    elif variant == "date_limit":
        payload["days"] = [day | {"date": (date(2026, 12, 15) + timedelta(days=i)).isoformat()} for i in range(15)]
    elif variant == "empty":
        payload["days"] = []
    elif variant == "break":
        day["breaks"] = [{"start": 480, "end": 600}]
    elif variant == "overlap":
        day["breaks"] = [{"start": 600, "end": 700}, {"start": 650, "end": 750}]
    elif variant == "excluded":
        payload["excluded_poi_ids"] = [CATALOG_ID]
    else:
        payload["mandatory_poi_ids"] = []
    with pytest.raises(ValueError):
        validate_inputs(payload, TRIP_DATA)


def test_client_preserves_approval_payload_and_uses_planning_timeouts(monkeypatch):
    inputs = validate_inputs(plan_payload(), TRIP_DATA)
    result = preview()
    requests = []
    monkeypatch.setenv("TRAVELMIND_PLANNING_PREVIEW_TIMEOUT", "40")

    def request(method, path, **kwargs):
        requests.append((method, path, kwargs))
        if path.endswith("/approve"):
            raise APIError(503)
        return result

    client = PlanningClient(request, TRIP)
    generated = client.generate(inputs)
    attempt = ApprovalAttempt.start(generated, True)
    for _ in range(2):
        with pytest.raises(APIError):
            client.approve(attempt)
    body = requests[0][2]["payload"]
    assert body["days"][0]["breaks"] == [{"start": 780, "end": 840}]
    assert body["days"][0]["start"] == "09:00:00" and body["transport"] == "walking"
    assert requests[0][2]["timeout"] == 40
    assert requests[1] == requests[2] and requests[1][2]["timeout"] == 30
    assert requests[1][2]["payload"] == {"input_sha256": "a" * 64, "idempotency_key": attempt.key,
                                         "acknowledge_assumptions": True}
    assert input_fingerprint(inputs, "r1", ("g", "t")) != input_fingerprint(inputs, "r2", ("g", "t"))


def test_geographic_markers_follow_scheduled_order_and_preserve_colocated_anchors():
    proposal = preview()["proposal"]
    markers, lines, missing = map_data(proposal)
    assert not missing
    assert [(point["day"], point["label"]) for point in markers] == [(TODAY, "S/E"), (TODAY, "1"), (TOMORROW, "S/E")]
    assert markers[1]["ref"] == CATALOG_ID and markers[1]["position"] == (POINT["longitude"], POINT["latitude"])
    assert markers[0]["position"] == markers[2]["position"] and markers[0]["offset"] != markers[2]["offset"]
    assert lines[0]["path"][1] == markers[1]["position"] and len(lines) == 2
    chart = json.loads(build_deck(markers, lines).to_json())
    assert chart["mapStyle"].startswith("data:application/json;base64,")
    paths, points, _ = chart["layers"]
    assert paths["widthUnits"] == points["radiusUnits"] == "pixels" and paths["widthMaxPixels"] == 3
    assert len(map_data(proposal, TOMORROW)[0]) == 1 and not map_data(proposal, TOMORROW)[1]
    assert 0 < view_state(markers).zoom <= 15
    invalid = deepcopy(proposal)
    invalid["selected"][0]["coordinates"] = {"latitude": 999, "longitude": 0}
    _, paths, missing = map_data(invalid)
    assert missing == 1 and not paths
    schedule = proposal["schedules"][0]
    assert [segment[2] for segment in day_segments(schedule)] == ["Travel", "Waiting", "Visit", "Fixed break", "Travel"]
    assert [clock(x) for x in (540, 630, 1080)] == ["09:00", "10:30", "18:00"]


class Scenario:
    def __init__(self):
        self.result = preview()
        self.approval_errors = []
        self.refresh_error = None
        self.requests = []
        self.active = str(uuid4())
        self.draft = str(uuid4())
        times = {"created_at": "2026-12-09T10:23:00Z", "activated_at": "2026-12-09T10:30:00Z"}
        self.saved = {"id": self.active, "trip_id": TRIP, "version_number": 1, "status": "active",
                      "is_current": True, **times, "items": [], "plan_snapshot": {"proposal": self.result["proposal"]}}
        self.manual = {"id": self.draft, "trip_id": TRIP, "version_number": 2, "status": "draft",
                       "is_current": False, **(times | {"activated_at": None}), "plan_snapshot": None,
                       "items": [{"day": {"trip_date": TODAY}, "position": 1, "poi": {"name": "Manual stop"},
                                  "planned_start": None, "planned_end": None}]}

    def request(self, method, path, **kwargs):
        self.requests.append((method, path, kwargs))
        if path == "/auth/me":
            return {"id": ACCOUNT, "email": "person@example.test"}
        if path == "/auth/logout":
            return {}
        if path == "/auth/refresh":
            raise APIError(401)
        if path in (f"/trips/{TRIP}", f"/trips/{OTHER_TRIP}"):
            return TRIP_DATA | {"id": path.split("/")[-1]}
        if path == "/trips":
            return {"results": [TRIP_DATA, TRIP_DATA | {"id": OTHER_TRIP, "title": "Other owned trip"}]}
        if path.endswith("/preferences"):
            return {"interests": {"history_culture": 5}, "updated_at": "r1"}
        if path == "/destinations/search":
            return {"results": [CITY]}
        if path.endswith("/recommendations"):
            return {"trip_id": TRIP, "destination": CITY, "results": [POI | {"final_score": 88.5}]}
        if path.endswith("/planning/proposals"):
            return self.result
        if path.endswith("/approve"):
            if self.approval_errors:
                raise self.approval_errors.pop(0)
            return {"version": self.saved, "replayed": bool(len(self.approval_requests()) > 1)}
        if "/planning/proposals/" in path:
            if self.refresh_error:
                raise self.refresh_error
            return self.result
        if path.endswith("/itinerary/versions"):
            return {"results": [self.manual, self.saved]}
        if path.endswith(self.draft):
            return self.manual
        if path.endswith(self.active):
            return self.saved
        if path.endswith("/itinerary/items/display"):
            return {"results": []}
        pytest.fail(f"Unexpected request {method} {path}")

    def approval_requests(self):
        return [kwargs["payload"] for method, path, kwargs in self.requests if method == "POST" and path.endswith("/approve")]


def choose(app, group, label):
    return next(item for item in getattr(app, group) if item.label == label)


def check_ack(app):
    return next(item for item in app.checkbox if item.label.startswith("I accept"))


def start_planner(monkeypatch, scenario):
    monkeypatch.setattr(APIClient, "request", lambda _, method, path, **kwargs: scenario.request(method, path, **kwargs))
    app = AppTest.from_file("frontend/app.py", default_timeout=30)
    app.session_state["tm_auth"] = Session("token", "refresh", 4_000_000_000)
    app.session_state["tm_page"] = "Plan trip"
    app.session_state["tm_trip_id"] = TRIP
    app.session_state[f"tm_mode_{TRIP}"] = "Trip Planner"
    app.session_state[f"tm_destinations_{TRIP}"] = [CITY]
    app.session_state[f"tm_search_center_{TRIP}"] = CITY["geonameid"]
    app.run()
    assert not app.exception
    return app


def generate(app):
    button(app, "Find planning attractions").click().run()
    choose(app, "multiselect", "Must-visit attractions").select(CATALOG_ID).run()
    button(app, "Generate Personalized Itinerary").click().run()
    assert not app.exception


def test_preview_requires_fresh_acknowledgment_and_explicit_generation(monkeypatch):
    scenario = Scenario()
    app = start_planner(monkeypatch, scenario)
    generate(app)
    assert any(item.value == "Provisional itinerary" for item in app.subheader)
    assert any("Schematic connections" in item.value for item in app.caption)
    assert any("No attraction visits" in item.value for item in app.caption)
    assert any("Musée national" in item.value for item in app.text)
    assert not check_ack(app).value and button(app, "Approve & Save Itinerary").disabled
    check_ack(app).check().run()
    assert not button(app, "Approve & Save Itinerary").disabled and not scenario.approval_requests()
    app.run()
    assert sum(path.endswith("/planning/proposals") for _, path, _ in scenario.requests) == 1
    choose(app, "selectbox", "Transportation").select("car").run()
    assert button(app, "Approve & Save Itinerary").disabled
    assert any("earlier inputs" in item.value for item in app.info)
    choose(app, "selectbox", "Transportation").select("walking").run()
    assert button(app, "Approve & Save Itinerary").disabled


def test_uncertain_approval_replays_after_expiry_and_opens_saved_history(monkeypatch):
    scenario = Scenario()
    scenario.approval_errors = [APIError(503, "Timed out.")]
    app = start_planner(monkeypatch, scenario)
    generate(app)
    check_ack(app).check().run()
    button(app, "Approve & Save Itinerary").click().run()
    assert "pending" in " ".join(item.value for item in app.warning).lower() and not app.success
    state = app.session_state["tm_planners"][(ACCOUNT, TRIP)]
    payload = scenario.approval_requests()[0]
    state.preview.response["expires_at"] = "2026-01-01T00:00:00Z"
    app.run()
    assert button(app, "Generate Personalized Itinerary").disabled
    button(app, "Retry the same approval").click().run()
    assert scenario.approval_requests() == [payload, payload]
    assert any("saved as version 1" in item.value for item in app.success)
    assert not any(item.label == "Retry the same approval" for item in app.button)
    app.radio(key=f"tm_mode_{TRIP}").set_value("Saved Itineraries").run()
    assert any(item.value == "Version 1 · Active · Current" for item in app.text)
    choose(app, "selectbox", "Saved version").select(scenario.draft).run()
    button(app, "Open saved version").click().run()
    assert any(item.value == "1. Manual stop" for item in app.text)
    assert not any("Schematic connections" in item.value for item in app.caption)


@pytest.mark.parametrize("failure", ["stale", "expired", "no_schedule"])
def test_nonapprovable_preview_and_confirmed_approval_conflict(monkeypatch, failure):
    scenario = Scenario()
    if failure == "expired":
        scenario.result = preview(expired=True)
    if failure == "no_schedule":
        scenario.result = preview(approvable=False)
    app = start_planner(monkeypatch, scenario)
    generate(app)
    if failure == "expired":
        assert button(app, "Approve & Save Itinerary").disabled and not scenario.approval_requests()
    elif failure == "no_schedule":
        assert not any(item.label == "Approve & Save Itinerary" for item in app.button)
        assert any("Opening hours are unknown" in item.value for item in app.text)
    else:
        scenario.approval_errors = [APIError(409, "Preview is stale.", code="planning_proposal_stale")]
        check_ack(app).check().run()
        button(app, "Approve & Save Itinerary").click().run()
        assert button(app, "Approve & Save Itinerary").disabled and len(scenario.approval_requests()) == 1
        assert not any(item.label == "Retry the same approval" for item in app.button)
        assert any(item.value == "Preview is stale." for item in app.error)


def test_trip_switch_and_authentication_expiry_hide_private_planning_state(monkeypatch):
    scenario = Scenario()
    app = start_planner(monkeypatch, scenario)
    generate(app)
    app.sidebar.radio(key="tm_page").set_value("My trips").run()
    app.button(key=f"tm_open_{OTHER_TRIP}").click().run()
    app.radio(key=f"tm_mode_{OTHER_TRIP}").set_value("Trip Planner").run()
    assert not any("Musée national" in item.value for item in app.text)
    app.session_state["tm_auth"] = Session("token", "expired", 0)
    app.run()
    assert "tm_planners" not in app.session_state and not app.sidebar.radio
    assert not scenario.approval_requests()


def test_preview_refresh_is_explicit_and_handles_backend_restart(monkeypatch):
    scenario = Scenario()
    app = start_planner(monkeypatch, scenario)
    generate(app)
    proposal_id = scenario.result["proposal"]["proposal_id"]
    exact = f"/trips/{TRIP}/planning/proposals/{proposal_id}"
    app.run()
    assert not any(method == "GET" and path == exact for method, path, _ in scenario.requests)
    scenario.refresh_error = APIError(404, "This preview is unavailable.", code="planning_proposal_not_found")
    button(app, "Check preview availability").click().run()
    assert button(app, "Approve & Save Itinerary").disabled
    assert choose(app, "multiselect", "Must-visit attractions").value == [CATALOG_ID]
    assert any(item.value == "This preview is unavailable." for item in app.error)
