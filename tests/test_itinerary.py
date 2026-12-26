import json

import httpx
import pytest
from pydantic import SecretStr

from backend.config import Settings
from backend.main import create_app

from test_trips import OWNER, PUBLISHABLE, TRIP, TRIP_ID, call, mock_token

VERSION = "77777777-7777-4777-8777-777777777777"
DAY = "88888888-8888-4888-8888-888888888888"
POI = "osm:Italy:node:7000"
OWNER_PATH = f"/trips/{TRIP_ID}/itinerary"
REQUEST = {"poi_id": POI, "version_id": VERSION, "day_id": DAY}
ITEM = {
    "id": "99999999-9999-4999-8999-999999999999", "trip_id": TRIP_ID, "version_id": VERSION,
    "day_id": DAY, "poi_id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", "position": 1, "is_locked": False,
    "created_at": "2026-12-01T10:00:00Z",
}
SERVER_KEY = "sb_secret_milestone7_mock_config"


def selection_app(path, registry, state, *, trip=TRIP, version_status="draft", correct_day=True, rpc=None):
    def transport(request):
        state.append(request.url.path)
        if request.url.path.startswith("/rest/v1/rpc/"):
            assert request.method == "POST" and rpc is not None
            assert request.headers["apikey"] == SERVER_KEY and "Authorization" not in request.headers
            return rpc(request)
        assert request.method == "GET"
        assert request.headers["apikey"] == PUBLISHABLE
        assert request.headers["Authorization"] == f"Bearer {mock_token()}"
        if request.url.path == "/auth/v1/user":
            return httpx.Response(200, json={"id": OWNER, "email": "owner@example.test"})
        if request.url.path == "/rest/v1/trips":
            assert request.url.params["user_id"] == f"eq.{OWNER}"
            return httpx.Response(200, json=[trip] if trip else [])
        assert request.url.params["trip_id"] == f"eq.{TRIP_ID}"
        if request.url.path == "/rest/v1/itinerary_versions":
            return httpx.Response(200, json=[{"id": VERSION, "trip_id": TRIP_ID, "status": version_status}])
        if request.url.path == "/rest/v1/trip_days":
            return httpx.Response(200, json=[{"id": DAY, "trip_id": TRIP_ID}] if correct_day else [])
        if request.url.path == "/rest/v1/itinerary_items":
            assert request.url.params["version_id"] == f"eq.{VERSION}"
            assert request.url.params["order"] == "version_id,day_id,position,id"
            return httpx.Response(200, json=[ITEM])
        pytest.fail("Unexpected Supabase endpoint")

    return create_app(Settings(
        pois_path=path, poi_registry_path=registry, supabase_publishable_key=SecretStr(PUBLISHABLE),
        supabase_server_secret=SecretStr(SERVER_KEY),
    ), supabase_transport=httpx.MockTransport(transport))


def test_valid_owned_selection_saves_using_atomic_writer(identity_parquet, tmp_path):
    state = []
    registry = tmp_path / "selection.duckdb"

    def rpc(request):
        payload = json.loads(request.content)
        assert payload["p_user_id"] == OWNER and payload["p_trip_id"] == TRIP_ID
        assert payload["p_version_id"] == VERSION and payload["p_day_id"] == DAY
        assert payload["p_sources"][0]["source_record_id"] == "7000"
        return httpx.Response(200, json={"effective_poi_id": ITEM["poi_id"], "item": ITEM})

    app = selection_app(identity_parquet("local.parquet", [{}]), registry, state, rpc=rpc)
    response = call(app, "POST", OWNER_PATH + "/selections", mock_token(), json=REQUEST)
    assert response.status_code == 200 and response.json() == ITEM
    assert state == ["/auth/v1/user", "/rest/v1/trips", "/rest/v1/itinerary_versions", "/rest/v1/trip_days",
                     "/rest/v1/rpc/select_draft_poi"]
    assert registry.is_file()


def test_initialize_uses_explicit_date_and_verified_owner(tmp_path):
    response_body = {"trip_id": TRIP_ID, "version_id": VERSION, "day_id": DAY,
                     "version_number": 1, "day_number": 2, "trip_date": "2026-12-03"}

    def rpc(request):
        assert request.url.path == "/rest/v1/rpc/initialize_draft_itinerary"
        assert json.loads(request.content) == {"p_user_id": OWNER, "p_trip_id": TRIP_ID, "p_trip_date": "2026-12-03"}
        return httpx.Response(200, json=response_body)

    app = selection_app(tmp_path / "unused.parquet", tmp_path / "unused.duckdb", [], rpc=rpc)
    response = call(app, "POST", OWNER_PATH + "/draft", mock_token(), json={"trip_date": "2026-12-03"})
    assert response.status_code == 200 and response.json() == response_body
    for body in ({}, {"trip_date": "2026-12-03", "user_id": OWNER}):
        response = call(app, "POST", OWNER_PATH + "/draft", mock_token(), json=body)
        assert response.status_code == 422


def test_unauthenticated_and_cross_user_selections_do_not_read_catalog(tmp_path):
    state = []
    app = selection_app(tmp_path / "missing.parquet", tmp_path / "registry.duckdb", state, trip=None)
    response = call(app, "POST", OWNER_PATH + "/selections", json=REQUEST)
    assert response.status_code == 401
    assert not state
    response = call(app, "POST", OWNER_PATH + "/selections", mock_token(), json=REQUEST)
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "trip_not_found"
    assert state == ["/auth/v1/user", "/rest/v1/trips"]


@pytest.mark.parametrize(("state_overrides", "status", "error"), [
    ({"version_status": "active"}, 409, "itinerary_not_draft"),
    ({"version_status": "superseded"}, 409, "itinerary_not_draft"),
    ({"trip": {**TRIP, "status": "completed"}}, 409, "trip_not_draft"),
    ({"correct_day": False}, 404, "trip_day_not_found"),
])
def test_requires_draft_trip_version_and_owned_day(tmp_path, state_overrides, status, error):
    app = selection_app(tmp_path / "missing.parquet", tmp_path / "registry.duckdb", [], **state_overrides)
    response = call(app, "POST", OWNER_PATH + "/selections", mock_token(), json=REQUEST)
    assert response.status_code == status
    assert response.json()["error"]["code"] == error


def test_uses_only_catalog_identity_and_rejects_client_uuid_or_mapping(identity_parquet, tmp_path):
    path = identity_parquet("fixture.parquet", [{"osm_source_id": None}])
    app = selection_app(path, tmp_path / "registry.duckdb", [])
    for body, status, error in [
        ({**REQUEST, "poi_id": "not-in-catalog"}, 404, "catalog_poi_not_found"),
        (REQUEST, 422, "unreliable_poi_identity"),
        ({**REQUEST, "canonical_poi_id": ITEM["poi_id"]}, 422, "invalid_request"),
        ({**REQUEST, "p_sources": [{"source_record_id": "789"}]}, 422, "invalid_request"),
    ]:
        response = call(app, "POST", OWNER_PATH + "/selections", mock_token(), json=body)
        assert response.status_code == status
        assert response.json()["error"]["code"] == error


def test_list_items_preserves_original_db_poi_id_and_rechecks_ownership(tmp_path):
    app = selection_app(tmp_path / "missing.parquet", tmp_path / "registry.duckdb", [], version_status="active")
    response = call(app, "GET", OWNER_PATH + f"/items?version_id={VERSION}", mock_token())
    assert response.status_code == 200
    assert response.json() == {"results": [ITEM]}
    state = []
    unowned = selection_app(tmp_path / "missing.parquet", tmp_path / "registry.duckdb", state, trip=None)
    response = call(unowned, "GET", OWNER_PATH + "/items", mock_token())
    assert response.status_code == 404
    assert state == ["/auth/v1/user", "/rest/v1/trips"]
