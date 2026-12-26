import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from threading import Barrier, Lock

import duckdb
import httpx
import pytest
from pydantic import SecretStr

from backend.main import create_app
from backend.recommendations.features import FEATURE_ARTIFACT
from test_trips import OTHER, OWNER, PARIS_FR, PUBLISHABLE, TRIP, TRIP_ID, call, mock_token

GLOBAL_URL = "/preferences"
TRIP_URL = f"/trips/{TRIP_ID}/preferences"
RECOMMEND = f"/trips/{TRIP_ID}/recommendations"
SEARCH = {"geonameid": "0001", "radius_km": 3, "limit": 3}


def write_recommendation_pois(path, seed=70000, label="Fixture"):
    rows = [
        (seed, f"{label} Cafe", 48.851, "food_drink"),
        (seed + 1, f"{label} Park", 48.852, "nature"),
        (seed + 2, f"{label} Hotel", 48.850, "accommodation"),
        (seed + 3, f"{label} Station", 48.850, "support"),
        (seed + 4, f"{label} Outside", 49.000, "nature"),
    ]
    with duckdb.connect() as db:
        db.execute("CREATE TABLE items (key BIGINT, name VARCHAR, latitude DOUBLE, category VARCHAR)")
        db.executemany("INSERT INTO items VALUES (?, ?, ?, ?)", rows)
        db.sql("""
            SELECT 'osm:Fixture:node:' || key AS poi_id, 'Fixture:node:' || key AS osm_source_id,
                   name, latitude, 2.35::DOUBLE AS longitude, category AS travel_category,
                   category AS primary_category, 'FR' AS country_iso2_for_use, 'osm_only' AS source_type,
                   NULL::VARCHAR AS wv_source_id, NULL::VARCHAR AS listing_type,
                   NULL::VARCHAR AS travelmind_categories, NULL::VARCHAR AS article_id, NULL::VARCHAR AS article_title,
                   NULL::VARCHAR AS matching_method, NULL::VARCHAR AS resolution_status
            FROM items
        """).write_parquet(str(path))
    return tuple(f"osm:Fixture:node:{row[0]}" for row in rows)


class PreferenceUpstream:
    def __init__(self):
        self.global_rows = {
            OWNER: {"user_id": OWNER, "updated_at": TRIP["updated_at"], "interests": {"history_culture": 4},
                    "preferred_pace": "relaxed", "additional_preferences": {"ui": "private"}},
            OTHER: {"user_id": OTHER, "updated_at": TRIP["updated_at"], "interests": {"shopping": 2}},
        }
        self.trip = TRIP | {"trip_preferences": {"diet": {"quantity": "keep"}, "interests": {"legacy": ["keep"]}}}
        self.calls = []
        self.gate = None
        self.lock = Lock()
        self.error_status = None

    def __call__(self, request):
        assert request.url.host == "127.0.0.1"
        assert request.headers["apikey"] == PUBLISHABLE
        owner = {f"Bearer {mock_token(user)}": user for user in (OWNER, OTHER)}[request.headers["Authorization"]]
        path, params = request.url.path, request.url.params
        if path == "/auth/v1/user":
            return httpx.Response(200, json={"id": owner})
        self.calls.append((request.method, path))
        if self.error_status:
            return httpx.Response(self.error_status, json={"message": "raw data details"})
        if path == "/rest/v1/rpc/read_personalized_memory":
            assert request.method == "GET"
            return httpx.Response(200, json={"enabled": True, "feedback": [],
                                            "revision": "00000000-0000-0000-0000-000000000000"})
        assert params["user_id"] == f"eq.{owner}"
        if path == "/rest/v1/trips":
            row = self.trip
            fields = "id,user_id,status,trip_preferences,updated_at"
            if "destination_rows.geonameid" in params:
                assert request.method == "GET"
                assert params["destination_rows.geonameid"] == "not.is.null"
                fields += (",destination_rows:trip_destinations(geonameid,name:destination_name,"
                           "country_code,admin1_code,admin2_code,latitude,longitude,timezone)")
            assert params["select"] == fields
            if params["id"] != f"eq.{row['id']}" or owner != row["user_id"]:
                return httpx.Response(200, json=[])
            field = "trip_preferences"
        else:
            assert path == "/rest/v1/user_preferences"
            assert params["select"] == "user_id,interests,updated_at"
            row = self.global_rows.get(owner)
            field = "interests"
        if request.method == "GET":
            return httpx.Response(200, json=[row] if row else [])
        assert request.method == "PATCH" and row
        assert request.headers["Prefer"] == "return=representation"
        if self.gate:
            self.gate.wait(timeout=5)
        with self.lock:
            timestamp = datetime.fromisoformat(row["updated_at"])
            if params["updated_at"] != f"eq.{timestamp.isoformat()}" or (
                path == "/rest/v1/trips" and params["status"] != f"eq.{row['status']}"
            ):
                return httpx.Response(200, json=[])
            payload = json.loads(request.content)
            assert list(payload) == [field]
            row[field] = payload[field]
            row["updated_at"] = (timestamp + timedelta(microseconds=1)).isoformat()
            return httpx.Response(200, json=[row])


@pytest.fixture
def recommendation_app(fixture_settings, tmp_path):
    upstream = PreferenceUpstream()
    path = tmp_path / "pois.parquet"
    ids = write_recommendation_pois(path)
    settings = replace(fixture_settings, pois_path=path, poi_registry_path=tmp_path / "registry.duckdb",
                       supabase_publishable_key=SecretStr(PUBLISHABLE), recommendation_candidate_limit=10)
    return create_app(settings, supabase_transport=httpx.MockTransport(upstream)), upstream, settings, ids


def test_recommendations_use_saved_destination_and_reject_a_conflicting_search_center(recommendation_app, monkeypatch):
    app, upstream, _, _ = recommendation_app
    upstream.trip["destination_rows"] = [PARIS_FR]
    monkeypatch.setattr("backend.destinations.DestinationSearchService.lookup",
                       lambda *_: pytest.fail("Saved trip recommendation reread the GeoNames catalog"))
    rejected = authenticated_call(app, "POST", RECOMMEND, {**SEARCH, "geonameid": "0002"})
    assert rejected.status_code == 409
    assert rejected.json()["error"]["code"] == "trip_destination_mismatch"
    assert upstream.calls == [("GET", "/rest/v1/trips")]
    response = authenticated_call(app, "POST", RECOMMEND, SEARCH)
    assert response.status_code == 200
    assert response.json()["destination_scope"] == "trip"
    assert response.json()["destination"]["country_code"] == "FR"


def test_onboarding_skip_preserves_interests_and_requires_current_revision(recommendation_app):
    app, upstream, _, _ = recommendation_app
    upstream.trip["trip_preferences"]["interests"]["nature"] = 0
    response = call(app, "GET", TRIP_URL, mock_token())
    etag = response.headers["etag"]
    body = {"onboarding_complete": True}
    denied = call(app, "PATCH", TRIP_URL, mock_token(), json=body)
    assert denied.status_code == 412
    done = call(app, "PATCH", TRIP_URL, mock_token(), headers={"If-Match": etag}, json=body)
    assert done.status_code == 200
    assert done.json()["interests"] == {"nature": 0}
    assert upstream.trip["trip_preferences"]["interests"]["legacy"] == ["keep"]
    assert call(app, "GET", TRIP_URL, mock_token()).json()["onboarding_complete"] is True
    conflict = call(app, "PATCH", TRIP_URL, mock_token(), headers={"If-Match": etag},
                    json={**body, "interests": {"food": 4}})
    assert conflict.status_code == 412


def authenticated_call(app, method, path, payload=None, user=OWNER):
    kwargs = {"json": payload} if payload is not None else {}
    return call(app, method, path, mock_token(user), **kwargs)


@pytest.mark.parametrize(("method", "path", "payload"), [
    ("GET", GLOBAL_URL, None), ("PATCH", GLOBAL_URL, {}),
    ("GET", TRIP_URL, None), ("PATCH", TRIP_URL, {}),
    ("POST", RECOMMEND, SEARCH),
])
def test_authentication_required(recommendation_app, method, path, payload):
    app, upstream, _, _ = recommendation_app
    response = call(app, method, path, **({"json": payload} if payload is not None else {}))
    assert response.status_code == 401 and response.headers["www-authenticate"] == "Bearer"
    assert upstream.calls == []


@pytest.mark.parametrize("payload", [
    {"interests": {"unknown": 1}}, {"unset_interests": ["unknown"]},
    {"interests": {"nature": True}}, {"interests": {"nature": "3"}}, {"interests": {"nature": 3.0}},
    {"interests": {"nature": -1}}, {"interests": {"nature": 6}}, {"interests": None},
    {"interests": {"food": 0}, "unset_interests": ["food"]}, {"user_id": OTHER},
    {"trip_preferences": {"diet": 1}},
])
def test_interest_payload_validation(recommendation_app, payload):
    app, upstream, _, _ = recommendation_app
    assert authenticated_call(app, "PATCH", GLOBAL_URL, payload).status_code == 422
    assert authenticated_call(app, "PATCH", TRIP_URL, payload).status_code == 422
    assert upstream.calls == []


@pytest.mark.parametrize("weight", ["NaN", "Infinity", "-Infinity"])
def test_nonfinite_interest_weights(recommendation_app, weight):
    app, upstream, _, _ = recommendation_app
    response = call(app, "PATCH", GLOBAL_URL, mock_token(), content='{"interests":{"food":' + weight + '}}')
    assert response.status_code == 422 and upstream.calls == []


def test_global_and_trip_preserve_unrelated_data_and_merge(recommendation_app):
    app, upstream, _, _ = recommendation_app
    upstream.global_rows[OWNER]["interests"]["legacy"] = {"keep": True}
    first = authenticated_call(app, "GET", GLOBAL_URL)
    assert first.status_code == 200 and first.headers["cache-control"] == "private, no-store"
    assert first.json()["interests"] == {"history_culture": 4}
    updated = authenticated_call(app, "PATCH", GLOBAL_URL, {"interests": {"history_culture": 0, "food": 5}})
    assert updated.json()["interests"] == {"history_culture": 0, "food": 5}
    assert updated.json()["updated_at"] != first.json()["updated_at"]
    assert authenticated_call(app, "GET", GLOBAL_URL).json() == updated.json()
    assert authenticated_call(app, "GET", GLOBAL_URL, user=OTHER).json()["interests"] == {"shopping": 2}
    assert upstream.global_rows[OWNER]["preferred_pace"] == "relaxed"
    assert upstream.global_rows[OWNER]["additional_preferences"] == {"ui": "private"}
    assert upstream.global_rows[OWNER]["interests"]["legacy"] == {"keep": True}
    assert authenticated_call(app, "GET", TRIP_URL).json()["interests"] == {}
    changed = authenticated_call(app, "PATCH", TRIP_URL, {"interests": {"food": 0, "nature": 3}})
    assert changed.json()["interests"] == {"food": 0, "nature": 3}
    assert upstream.trip["trip_preferences"]["diet"] == {"quantity": "keep"}
    assert upstream.trip["trip_preferences"]["interests"]["legacy"] == ["keep"]
    assert authenticated_call(app, "PATCH", TRIP_URL, {}).json() == changed.json()
    after_unset = authenticated_call(app, "PATCH", TRIP_URL, {"unset_interests": ["food"]})
    assert after_unset.json()["interests"] == {"nature": 3}
    assert authenticated_call(app, "GET", GLOBAL_URL).json()["interests"] == {"history_culture": 0, "food": 5}


def test_trip_patch_preserves_exact_unrelated_json_numbers(fixture_settings):
    original = '[{"id":"%s","user_id":"%s","status":"draft","updated_at":"2026-12-01T10:00:00Z",' % (TRIP_ID, OWNER)
    original += '"trip_preferences":{"diet":[0.1234567890123456789012345678901],"interests":{"food":1}}}]'

    def upstream(request):
        if request.url.path == "/auth/v1/user":
            return httpx.Response(200, json={"id": OWNER})
        if request.method == "GET":
            return httpx.Response(200, content=original)
        data = json.loads(request.content, parse_float=Decimal)
        assert data["trip_preferences"]["diet"] == [Decimal("0.1234567890123456789012345678901")]
        assert data["trip_preferences"]["interests"] == {"food": 3}
        return httpx.Response(200, content=original.replace('"food":1', '"food":3'))

    settings = replace(fixture_settings, supabase_publishable_key=SecretStr(PUBLISHABLE))
    app = create_app(settings, supabase_transport=httpx.MockTransport(upstream))
    response = authenticated_call(app, "PATCH", TRIP_URL, {"interests": {"food": 3}})
    assert response.status_code == 200 and response.json()["interests"] == {"food": 3}


@pytest.mark.parametrize("path", [GLOBAL_URL, TRIP_URL])
def test_simultaneous_partials_reject_stale_revision_then_retry(recommendation_app, path):
    app, upstream, _, _ = recommendation_app
    upstream.gate = Barrier(2)
    patches = [{"interests": {"food": 1}}, {"interests": {"nature": 3}}]

    def patch(payload):
        return authenticated_call(app, "PATCH", path, payload)

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(patch, patches))
    upstream.gate = None
    assert sorted(response.status_code for response in responses) == [200, 409]
    loser = next(index for index, response in enumerate(responses) if response.status_code == 409)
    assert responses[loser].json()["error"]["code"] == "preference_conflict"
    recovered = patch(patches[loser])
    assert recovered.json()["interests"] == (
        {"history_culture": 4, "food": 1, "nature": 3} if path == GLOBAL_URL else {"food": 1, "nature": 3}
    )


def test_missing_row_and_unsafe_database_responses_are_sanitized(recommendation_app):
    app, upstream, _, _ = recommendation_app
    del upstream.global_rows[OWNER]
    for method, path, payload in (("GET", GLOBAL_URL, None), ("PATCH", GLOBAL_URL, {}), ("POST", RECOMMEND, SEARCH)):
        response = authenticated_call(app, method, path, payload)
        assert response.status_code == 409 and response.json()["error"]["code"] == "preferences_missing"
    assert all(method == "GET" for method, _ in upstream.calls)
    for status, expected in ((403, 502), (500, 503)):
        upstream.error_status = status
        response = authenticated_call(app, "GET", GLOBAL_URL)
        assert response.status_code == expected and "raw data details" not in response.text
    upstream.error_status = None
    upstream.trip["trip_preferences"]["interests"] = {"food": "invalid legacy weight"}
    response = authenticated_call(app, "GET", TRIP_URL)
    assert response.status_code == 502 and "invalid legacy weight" not in response.text


def test_cross_user_and_missing_trip_are_indistinguishable(recommendation_app):
    app, upstream, _, _ = recommendation_app
    missing = "00000000-0000-4000-8000-000000000001"
    for method, path, payload in (("GET", TRIP_URL, None), ("PATCH", TRIP_URL, {}), ("POST", RECOMMEND, SEARCH)):
        denied = authenticated_call(app, method, path, payload, user=OTHER)
        absent = authenticated_call(app, method, path.replace(TRIP_ID, missing), payload)
        assert denied.status_code == absent.status_code == 404
        assert denied.json() == absent.json()
    assert set(upstream.calls) == {("GET", "/rest/v1/trips")}
    upstream.trip["status"] = "archived"
    assert authenticated_call(app, "GET", TRIP_URL).status_code == 200
    assert authenticated_call(app, "POST", RECOMMEND, SEARCH).status_code == 200
    denied = authenticated_call(app, "PATCH", TRIP_URL, {"interests": {"food": 2}})
    assert denied.status_code == 409 and denied.json()["error"]["code"] == "trip_not_draft"


@pytest.mark.parametrize(("override", "value"), [
    ("geonameid", 1), ("geonameid", "1 SQL"), ("radius_km", 0), ("radius_km", 201),
    ("radius_km", "3"), ("radius_km", True), ("limit", 101), ("limit", 0), ("limit", 1.0),
    ("excluded_categories", ["opening_hours"]), ("method", "custom"), ("max_price", 100),
    ("ranking_weights", {"interest": 1}), ("poi_id", "forged"), ("latitude", 48.85),
    ("candidates", [{"interest_score": 1, "distance_km": 0, "evidence": {"value": "forged"}}]),
])
def test_recommendation_request_rejects_invalid_or_untrusted_fields(recommendation_app, override, value):
    app, upstream, _, _ = recommendation_app
    assert authenticated_call(app, "POST", RECOMMEND, SEARCH | {override: value}).status_code == 422
    assert upstream.calls == []


def test_strict_operational_query_constraints_are_rejected(recommendation_app):
    app, upstream, _, _ = recommendation_app
    response = authenticated_call(app, "POST", RECOMMEND + "?max_price=50", SEARCH)
    assert response.status_code == 422 and upstream.calls == []


@pytest.mark.parametrize("identifier", ["12345678", "0005", "0006"])
def test_owned_recommendation_requires_a_verified_center(recommendation_app, identifier):
    app, _, _, _ = recommendation_app
    response = authenticated_call(app, "POST", RECOMMEND, SEARCH | {"geonameid": identifier})
    assert response.status_code == 404 and response.json()["error"]["code"] == "destination_not_found"


def test_recommendation_uses_persisted_weights_coverage_and_public_ids(recommendation_app):
    app, upstream, settings, ids = recommendation_app
    authenticated_call(app, "PATCH", GLOBAL_URL, {"interests": {"food": 5, "nature": 1}})
    authenticated_call(app, "PATCH", TRIP_URL, {"interests": {"food": 0}})
    upstream.calls.clear()
    response = authenticated_call(app, "POST", RECOMMEND, SEARCH)
    assert response.status_code == 200
    data = response.json()
    assert data["destination_scope"] == "request" and data["destination"]["geonameid"] == "0001"
    assert (data["destination"]["latitude"], data["destination"]["longitude"]) == (48.85, 2.35)
    assert data["candidate_count"] == data["result_count"] == 2
    assert data["retrieval"]["excluded_category"] == 2
    resolved = {entry["interest"]: (entry["weight"], entry["origin"]) for entry in data["preferences"]["interests"]}
    assert resolved["food"] == (0, "trip") and resolved["nature"] == (1, "global")
    assert resolved["shopping"] == (0, "unspecified") and len(resolved) == 8
    assert data["interest_coverage"] == {"nature": 1, "history_culture": 0}
    assert data["unsupported_interests"] == ["history_culture"] and data["personalization_applied"]
    assert data["enrichment_status"] == "missing" and not data["enrichment_available"]
    assert data["requested_method"] == data["applied_method"] == "personalized"
    assert data["applied_weights"] == {"interest": 0.85, "distance": 0.15}
    assert data["mapping_version"] == "catalog-interest-v2" and data["scoring_version"] == "interest-cosine-distance-v1"
    assert [item["poi_id"] for item in data["results"]] == [ids[1], ids[0]]
    assert data["results"][0]["matched_interests"][0]["evidence"]["provider"] == "osm"
    assert all(item["distance_km"] <= 3 for item in data["results"])
    assert not any(key in response.text for key in ("tm:osm", "source_metadata\u0022", "osm_source_id",
                                                    "price", "opening_hours", "accessibility", "travel_time"))
    assert upstream.calls == [("GET", "/rest/v1/trips"), ("GET", "/rest/v1/user_preferences"),
                              ("GET", "/rest/v1/rpc/read_personalized_memory")]
    assert not settings.poi_registry_path.exists()

    authenticated_call(app, "PATCH", TRIP_URL, {"unset_interests": ["food"]})
    second = authenticated_call(app, "POST", RECOMMEND, SEARCH).json()
    assert second["results"][0]["poi_id"] == ids[0]
    assert next(item for item in second["preferences"]["interests"] if item["interest"] == "food")["origin"] == "global"
    filtered = authenticated_call(app, "POST", RECOMMEND, SEARCH | {"excluded_categories": ["food_drink"]}).json()
    assert [row["poi_id"] for row in filtered["results"]] == [ids[1]]
    assert filtered["retrieval"]["excluded_category"] == 3 and "food" in filtered["unsupported_interests"]


def test_empty_preferences_fall_back_and_stale_enrichment_is_reported(recommendation_app):
    app, upstream, settings, ids = recommendation_app
    features = settings.pois_path.with_name(FEATURE_ARTIFACT)
    with duckdb.connect() as db:
        db.sql("""
            SELECT 'different' AS catalog_sha256, 'catalog-interest-v2' AS mapping_version,
                   'source_section_classification' AS evidence_status
        """).write_parquet(str(features))
    missing = authenticated_call(app, "POST", RECOMMEND, SEARCH).json()
    assert missing["enrichment_status"] == "stale" and not missing["enrichment_available"]
    assert missing["unsupported_interests"] == ["history_culture"] and not missing["personalization_available"]
    assert missing["warnings"] and missing["results"][0]["poi_id"] == ids[0]
    upstream.global_rows[OWNER]["interests"] = {}
    empty = authenticated_call(app, "POST", RECOMMEND, SEARCH | {"method": "unweighted"}).json()
    assert empty["applied_method"] == "distance" and empty["requested_method"] == "unweighted"
    assert empty["applied_weights"] == {"interest": 0, "distance": 1}
    assert not empty["interest_coverage"] and not empty["personalization_applied"]
