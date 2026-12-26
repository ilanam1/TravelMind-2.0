import asyncio
import base64
import json
from dataclasses import replace
from uuid import UUID

import httpx
import pytest
from pydantic import SecretStr

from backend.config import Settings
from backend.main import create_app

OWNER = "11111111-1111-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"
TRIP_ID = "33333333-3333-4333-8333-333333333333"
PROFILE = {"id": OWNER, "display_name": "Test Owner", "preferred_language": "en"}
TRIP = {
    "id": TRIP_ID, "user_id": OWNER, "title": "Test trip", "status": "draft",
    "start_date": None, "end_date": None, "travelers_count": 1,
    "created_at": "2026-12-01T10:00:00Z", "updated_at": "2026-12-01T10:00:00Z",
}
PUBLISHABLE = "sb_publishable_unit_test_placeholder"
SERVER_SECRET = "sb_secret_unit_test_placeholder"
PARIS_FR = {"geonameid": "0001", "name": "Paris", "country_code": "FR", "admin1_code": "11", "admin2_code": "75",
            "latitude": 48.85, "longitude": 2.35, "timezone": "Europe/Paris"}
PARIS_US = {"geonameid": "0002", "name": "Paris", "country_code": "US", "admin1_code": "TX", "admin2_code": "277",
            "latitude": 33.66, "longitude": -95.56, "timezone": "America/Chicago"}


def mock_token(user=OWNER, role="authenticated"):
    payload = base64.urlsafe_b64encode(json.dumps({"sub": user, "role": role}).encode()).decode().rstrip("=")
    return f"eyJhbGciOiJIUzI1NiJ9.{payload}.fixture_signature"


def call(app, method="GET", path="/auth/me", token=None, **kwargs):
    async def send():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            headers = kwargs.pop("headers", {}).copy()
            if token is not None:
                headers["Authorization"] = f"Bearer {token}"
            return await client.request(method, path, headers=headers, **kwargs)

    return asyncio.run(send())


def mock_app(handler, *, auth_status=200, auth_id=OWNER, key=PUBLISHABLE, url="http://127.0.0.1:54321"):
    def upstream(request):
        assert request.url.host == "127.0.0.1"
        assert request.headers["apikey"] == PUBLISHABLE
        assert request.headers["Authorization"] == f"Bearer {mock_token()}"
        if request.url.path == "/auth/v1/user":
            return httpx.Response(auth_status, json={"id": auth_id, "email": "owner@example.test", "msg": "private"})
        return handler(request)

    settings = Settings(supabase_url=url, supabase_publishable_key=SecretStr(key) if key else None)
    return create_app(settings, supabase_transport=httpx.MockTransport(upstream))


def no_request(_):
    pytest.fail("Unexpected request to the data API")


@pytest.mark.parametrize(("method", "path"), [
    ("GET", "/auth/me"), ("POST", "/trips"), ("GET", "/trips"), ("GET", f"/trips/{TRIP_ID}"),
])
def test_all_protected_endpoints_require_bearer(method, path):
    payload = {"json": {"title": "Test trip"}} if method == "POST" else {}
    response = call(mock_app(no_request), method, path, **payload)
    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == "Bearer"
    assert response.json()["error"]["code"] == "authentication_required"


@pytest.mark.parametrize("token", ["malformed", "header.not_json.signature", mock_token(role="service_role")])
def test_rejects_malformed_and_non_user_tokens(token):
    response = call(mock_app(no_request), token=token)
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "invalid_token"
    assert token not in response.text


def test_rejects_deeply_nested_malformed_token():
    nested = base64.urlsafe_b64encode(b"[" * 1500 + b"]" * 1500).decode().rstrip("=")
    response = call(mock_app(no_request), token=f"header.{nested}.signature")
    assert response.status_code == 401


@pytest.mark.parametrize("auth_status", [400, 401, 403])
def test_rejects_auth_denials_including_expiry(auth_status):
    response = call(mock_app(no_request, auth_status=auth_status), token=mock_token())
    assert response.status_code == 401
    assert "private" not in response.text


def test_authenticated_subject_must_agree_with_auth_service():
    response = call(mock_app(no_request, auth_id=OTHER), token=mock_token())
    assert response.status_code == 401


def test_auth_me_reads_only_verified_users_profile():
    def handler(request):
        assert request.url.path == "/rest/v1/profiles"
        assert request.url.params["id"] == f"eq.{OWNER}"
        return httpx.Response(200, json=[PROFILE])

    response = call(mock_app(handler), token=mock_token())
    assert response.status_code == 200
    assert response.json() == {**PROFILE, "email": "owner@example.test"}


def test_trip_create_is_one_insert_and_uses_verified_owner():
    writes = []

    def handler(request):
        assert request.method == "POST" and request.url.path == "/rest/v1/trips"
        assert request.headers["prefer"] == "return=representation"
        writes.append(json.loads(request.content))
        return httpx.Response(201, json=[TRIP])

    response = call(mock_app(handler), "POST", "/trips", mock_token(), json={"title": "  Test trip  "})
    assert response.status_code == 201
    assert response.json() == {**TRIP, "destination": None}
    assert writes == [{"user_id": OWNER, "title": "Test trip"}]


@pytest.mark.parametrize("body", [
    {"title": "Test trip", "user_id": OTHER}, {"title": "  "}, {"title": "Trip", "travelers_count": 0},
    {"title": "Trip", "start_date": "2026-12-05", "end_date": "2026-12-01"},
    {"title": "Trip", "travelers_count": 1.5}, {"title": "Trip", "travelers_count": 2_147_483_648},
    {"title": "Trip", "destination_geonameid": "Paris"}, {"title": "Trip", "destination_geonameid": 1},
    {"title": "Trip", "destination_geonameid": "0001", "destination": PARIS_US},
    {"title": "Trip", "destination_geonameid": "0001", "latitude": 33.66},
])
def test_trip_create_rejects_ownership_override_and_invalid_body(body):
    response = call(mock_app(no_request), "POST", "/trips", mock_token(), json=body)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_request"
    assert OTHER not in response.text


def test_list_has_verified_owner_filter_and_stable_pagination():
    def handler(request):
        assert request.url.path == "/rest/v1/trips"
        assert request.url.params["user_id"] == f"eq.{OWNER}"
        assert request.url.params["order"] == "created_at.desc,id.desc"
        assert request.url.params["limit"] == "1" and request.url.params["offset"] == "2"
        return httpx.Response(200, json=[TRIP])

    response = call(mock_app(handler), "GET", "/trips?limit=1&offset=2", mock_token())
    assert response.status_code == 200
    assert response.json() == {"results": [{**TRIP, "destination": None}]}


@pytest.mark.parametrize("rows", [[TRIP], [{**TRIP, "user_id": OTHER, "destination_rows": [PARIS_US]}], []])
def test_trip_detail_requires_matching_id_and_owner(rows):
    def handler(request):
        assert request.url.params["user_id"] == f"eq.{OWNER}"
        assert request.url.params["id"] == f"eq.{UUID(TRIP_ID)}"
        return httpx.Response(200, json=rows)

    response = call(mock_app(handler), "GET", f"/trips/{TRIP_ID}", mock_token())
    if rows == [TRIP]:
        assert response.status_code == 200
        assert response.json() == {**TRIP, "destination": None}
    else:
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "trip_not_found"
        assert "America/Chicago" not in response.text


@pytest.fixture
def destination_app(fixture_settings):
    def build(handler):
        def upstream(request):
            if request.url.path == "/rest/v1/rpc/create_trip_with_destination":
                assert request.headers["apikey"] == SERVER_SECRET
                assert "Authorization" not in request.headers
            else:
                assert request.headers["apikey"] == PUBLISHABLE
                assert request.headers["Authorization"] == f"Bearer {mock_token()}"
            if request.url.path == "/auth/v1/user":
                return httpx.Response(200, json={"id": OWNER})
            return handler(request)

        settings = replace(fixture_settings, supabase_server_secret=SecretStr(SERVER_SECRET),
                           supabase_publishable_key=SecretStr(PUBLISHABLE))
        return create_app(settings, supabase_transport=httpx.MockTransport(upstream))
    return build


@pytest.mark.parametrize("destination", [
    PARIS_FR, PARIS_US,
    {"geonameid": "0013", "name": "Missing Timezone", "country_code": "FR", "admin1_code": None, "admin2_code": None,
     "latitude": 30.0, "longitude": 10.0, "timezone": None},
])
def test_trip_destination_resolves_catalog_identity_and_round_trips(destination_app, destination):
    database = []

    def upstream(request):
        if request.method == "POST":
            assert request.url.path == "/rest/v1/rpc/create_trip_with_destination"
            payload = json.loads(request.content)
            assert payload == {
                "p_user_id": OWNER, "p_title": TRIP["title"], "p_travelers_count": 1,
                "p_start_date": None, "p_end_date": None,
                **{"p_" + key: value for key, value in destination.items()},
            }
            saved = {key: payload["p_" + key] for key in destination}
            database.append({**TRIP, "destination_rows": [saved]})
            return httpx.Response(200, json={**TRIP, "destination": saved})
        assert request.url.path == "/rest/v1/trips"
        assert request.url.params["user_id"] == f"eq.{OWNER}"
        assert request.url.params["destination_rows.geonameid"] == "not.is.null"
        return httpx.Response(200, json=database)

    response = call(destination_app(upstream), "POST", "/trips", mock_token(),
                    json={"title": TRIP["title"], "destination_geonameid": destination["geonameid"]})
    expected = {**TRIP, "destination": destination}
    assert response.status_code == 201 and response.json() == expected
    assert len(database) == 1
    app_after_restart = destination_app(upstream)
    assert call(app_after_restart, "GET", "/trips", mock_token()).json() == {"results": [expected]}
    assert call(app_after_restart, "GET", f"/trips/{TRIP_ID}", mock_token()).json() == expected


@pytest.mark.parametrize("identifier", ["999999", "0005", "0006", "0010", "0011", "0012"])
def test_unusable_destination_is_rejected_before_any_trip_write(destination_app, identifier):
    response = call(destination_app(no_request), "POST", "/trips", mock_token(),
                    json={"title": "Trip", "destination_geonameid": identifier})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_trip_destination"


def test_destination_write_failure_has_no_separate_trip_insert_or_retry(destination_app):
    calls = []

    def upstream(request):
        calls.append((request.method, request.url.path))
        return httpx.Response(400, json={"code": "23514", "message": "private destination constraint"})

    response = call(destination_app(upstream), "POST", "/trips", mock_token(),
                    json={"title": "Trip", "destination_geonameid": "0002"})
    assert response.status_code == 502
    assert "private" not in response.text
    assert calls == [("POST", "/rest/v1/rpc/create_trip_with_destination")]


@pytest.mark.parametrize(("status", "payload", "backend_status", "error_code"), [
    (409, {"code": "23503", "message": "private FK details"}, 409, "profile_required"),
    (400, {"code": "42703", "message": "private database details"}, 502, "database_error"),
    (201, [{"id": "malformed"}], 502, "database_error"),
    (503, {"message": "private database details"}, 503, "supabase_unavailable"),
])
def test_database_errors_are_structured_and_sanitized(status, payload, backend_status, error_code):
    app = mock_app(lambda req: httpx.Response(status, json=payload))
    response = call(app, "POST", "/trips", mock_token(), json={"title": "Test trip"})
    assert response.status_code == backend_status
    assert response.json()["error"]["code"] == error_code
    assert "private" not in response.text


def test_network_error_is_structured():
    def offline(request):
        raise httpx.ConnectError("upstream socket details", request=request)

    response = call(mock_app(offline), "GET", "/trips", mock_token())
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "supabase_unavailable"
    assert "socket details" not in response.text


@pytest.mark.parametrize(("url", "key"), [
    ("https://project.supabase.co", PUBLISHABLE), ("http://127.0.0.1:54321", None),
    ("http://127.0.0.1:54321", "sb_secret_example_should_not_be_used"),
])
def test_configuration_rejects_hosted_origin_and_non_publishable_key(url, key):
    response = call(mock_app(no_request, url=url, key=key), token=mock_token())
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "supabase_not_configured"
