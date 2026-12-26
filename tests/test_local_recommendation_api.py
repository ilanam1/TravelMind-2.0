"""Opt-in, full HTTP check with controlled Parquet data and ordinary local Auth users."""

import os
import secrets
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4, uuid5

import pytest

from backend.catalog_identity import TrustedPOICatalog
from backend.db import DuckDBQueryService
from backend.poi_registry import REGISTRY_UUID_NAMESPACE
from test_local_supabase_itinerary import cleanup, initialize, literal, local_admin, payload_for, trip
from test_local_supabase_trips import live, status_is
from test_recommendation_api import SEARCH, write_recommendation_pois

pytestmark = pytest.mark.skipif(
    os.environ.get("TRAVELMIND_RUN_SUPABASE_INTEGRATION") != "1",
    reason="Set TRAVELMIND_RUN_SUPABASE_INTEGRATION=1 to use the existing local Supabase stack.",
)


@pytest.fixture(scope="module")
def controlled_catalog(tmp_path_factory):
    root = tmp_path_factory.mktemp("recommendation_local")
    marker = uuid4().hex
    label = f"TM007 {marker}"
    path = root / "controlled.parquet"
    seed = 10000000000000000 + secrets.randbelow(70000000000000000)
    ids = write_recommendation_pois(path, seed, label)
    return {"catalog": path, "registry": root / "registry.duckdb", "marker": marker,
            "rows": [{"poi_id": poi_id} for poi_id in ids[:2]]}


@pytest.fixture(scope="module")
def live_backend_env(controlled_catalog, fixture_settings):
    return {
        "TRAVELMIND_GEONAMES_PARQUET": str(fixture_settings.geonames_path),
        "TRAVELMIND_POIS_PARQUET": str(controlled_catalog["catalog"]),
        "TRAVELMIND_POI_REGISTRY": str(controlled_catalog["registry"]),
    }


def checked(response, expected, operation):
    status_is(response, expected, operation)
    return response.json()


def test_live_persisted_preferences_rank_then_explicitly_save(live, local_admin, controlled_catalog):
    owner, other = live.users
    headers = owner.bearer()
    trip_id = trip(live, "6.3B controlled preferences")
    root = f"/trips/{trip_id}"
    prefs = root + "/preferences"
    itinerary = root + "/itinerary"
    recommend = root + "/recommendations"
    global_url = "/preferences"

    def get(path):
        return checked(live.backend.get(path, headers=headers), 200, f"Read {path}")

    def patch(path, value):
        return checked(live.backend.patch(path, headers=headers, json=value), 200, f"Patch {path}")

    def rank():
        return checked(live.backend.post(recommend, headers=headers, json=SEARCH), 200, "Rank controlled POIs")

    assert get(global_url)["interests"] == {}
    assert get(prefs)["interests"] == {}
    # Seed unrelated legacy data using the actual user's scoped grants.
    pref_params = {"user_id": f"eq.{owner.id}"}
    seed = live.supabase.patch("/rest/v1/user_preferences", params=pref_params, headers=headers, json={
        "preferred_pace": "relaxed", "additional_preferences": {"diet": ["fixture"]},
        "interests": {"legacy_context": {"tag": "keep"}},
    })
    status_is(seed, 204, "Set unrelated global fixture fields")
    seed = live.supabase.patch("/rest/v1/trips", params={"id": f"eq.{trip_id}"}, headers=headers,
                               json={"trip_preferences": {"diet": {"tag": "keep"}}})
    status_is(seed, 204, "Set unrelated trip fixture fields")
    initial_global = patch(global_url, {"interests": {"food": 5, "nature": 1}})
    initial_trip = patch(prefs, {"interests": {"food": 0}})
    assert initial_trip["interests"] == {"food": 0}
    before_rank_trip = get(root)
    before_rank_prefs = get(prefs)
    before_rank_globals = get(global_url)
    first = rank()
    assert first["results"][0]["poi_id"] == controlled_catalog["rows"][1]["poi_id"]
    assert not controlled_catalog["registry"].exists()
    assert get(root) == before_rank_trip and get(prefs) == before_rank_prefs and get(global_url) == before_rank_globals
    assert get(itinerary + "/items") == {"results": []}
    assert local_admin(f"""
        SELECT (SELECT count(*) FROM public.trip_destinations WHERE trip_id={literal(trip_id)}),
               (SELECT count(*) FROM public.trip_days WHERE trip_id={literal(trip_id)}),
               (SELECT count(*) FROM public.itinerary_versions WHERE trip_id={literal(trip_id)}),
               (SELECT count(*) FROM public.poi_catalog WHERE name LIKE {literal('TM007 ' + controlled_catalog['marker'] + ' %')});
    """) == "0|0|0|0"
    assert patch(prefs, {"unset_interests": ["food"]})["interests"] == {}
    assert patch(global_url, {"interests": {"nature": 2}})["interests"] == {"food": 5, "nature": 2}
    changed = rank()
    assert changed["results"][0]["poi_id"] == controlled_catalog["rows"][0]["poi_id"]
    resolved = {item["interest"]: (item["weight"], item["origin"]) for item in changed["preferences"]["interests"]}
    assert resolved["food"] == (5, "global") and resolved["nature"] == (2, "global")

    login = checked(live.backend.post("/auth/login", json={"email": owner.email, "password": owner.password}),
                    200, "Sign in again")
    assert login["access_token"] != owner.token
    headers = {"Authorization": f"Bearer {login['access_token']}"}
    assert get(global_url)["interests"] == {"food": 5, "nature": 2}
    assert get(prefs)["interests"] == {}
    persisted = checked(live.supabase.get("/rest/v1/user_preferences", headers=headers, params=pref_params),
                        200, "Read persisted global JSON and columns")[0]
    assert persisted["preferred_pace"] == "relaxed" and persisted["additional_preferences"] == {"diet": ["fixture"]}
    assert persisted["interests"]["legacy_context"] == {"tag": "keep"}
    persisted_trip = checked(live.supabase.get("/rest/v1/trips", headers=headers, params={"id": f"eq.{trip_id}"}),
                             200, "Read persisted trip JSON")[0]
    assert persisted_trip["trip_preferences"] == {"diet": {"tag": "keep"}, "interests": {}}

    stale = checked(live.supabase.patch("/rest/v1/user_preferences", headers={**headers, "Prefer": "return=representation"},
                                        params=pref_params | {"updated_at": f"eq.{initial_global['updated_at']}"},
                                        json={"interests": {"shopping": 5}}), 200, "Reject a stale revision in PostgREST")
    assert stale == []
    stale_trip = checked(live.supabase.patch("/rest/v1/trips", headers={**headers, "Prefer": "return=representation"},
                                             params={"id": f"eq.{trip_id}", "updated_at": f"eq.{initial_trip['updated_at']}"},
                                             json={"trip_preferences": {"interests": {"food": 0}}}),
                         200, "Reject a stale trip revision in PostgREST")
    assert stale_trip == []
    for method, path, payload in (
        ("GET", prefs, None), ("PATCH", prefs, {"interests": {"food": 2}}), ("POST", recommend, SEARCH),
    ):
        response = live.backend.request(method, path, headers=other.bearer(), json=payload)
        status_is(response, 404, "Hide the owner's trip from the second account")
    assert checked(live.backend.get(global_url, headers=other.bearer()), 200,
                   "Read only the second user's preferences")["interests"] == {}
    denied = checked(live.supabase.patch("/rest/v1/user_preferences", params=pref_params,
                                         headers={**other.bearer(), "Prefer": "return=representation"},
                                         json={"interests": {"food": 1}}), 200, "Check cross-user preference update RLS")
    assert denied == []
    denied = checked(live.supabase.get("/rest/v1/user_preferences", params=pref_params, headers=other.bearer()),
                     200, "Check cross-user preference read RLS")
    assert denied == []
    assert not controlled_catalog["registry"].exists()

    # Calculate the fixture cleanup key without inserting a registry reservation.
    catalog = TrustedPOICatalog(DuckDBQueryService(), controlled_catalog["catalog"])
    poi = catalog.lookup(changed["results"][0]["poi_id"])
    canonical_id = uuid5(REGISTRY_UUID_NAMESPACE, f"{poi.key.namespace}\x00{poi.key.record_id}")
    tracked = {canonical_id: poi.key.record_id}
    try:
        draft = initialize(live, itinerary, "2026-12-16")
        request = payload_for({"poi_id": changed["results"][0]["poi_id"]}, draft)
        selected = checked(live.backend.post(itinerary + "/selections", headers=headers, json=request),
                           200, "Save the recommended catalog ID via explicit selection")
        assert selected["poi_id"] == str(canonical_id) and controlled_catalog["registry"].is_file()
        assert get(itinerary + "/items") == {"results": [selected]}
        status_is(live.backend.get(itinerary + "/items", headers=other.bearer()), 404, "Hide saved items")
    finally:
        cleanup(local_admin, live, trip_id, controlled_catalog, tracked)


def test_live_concurrent_partial_global_and_trip_updates(live):
    headers = live.users[0].bearer()
    trip_id = trip(live, "6.3B concurrent preferences")
    for path in ("/preferences", f"/trips/{trip_id}/preferences"):
        gate = Barrier(2, timeout=5)
        changes = ({"shopping": 3}, {"adventure": 5})

        def write(weights):
            gate.wait()
            return live.backend.patch(path, headers=headers, json={"interests": weights})

        with ThreadPoolExecutor(max_workers=2) as workers:
            responses = list(workers.map(write, changes))
        assert all(response.status_code in (200, 409) for response in responses)
        assert any(response.status_code == 200 for response in responses)
        print(f"Concurrent {path.rsplit('/', 1)[-1]} statuses: {sorted(response.status_code for response in responses)}")
        for response, weights in zip(responses, changes, strict=True):
            if response.status_code == 409:
                assert response.json()["error"]["code"] == "preference_conflict"
                status_is(live.backend.patch(path, headers=headers, json={"interests": weights}), 200, "Retry conflict")
        saved = checked(live.backend.get(path, headers=headers), 200, "Read both concurrent edits")["interests"]
        assert saved["shopping"] == 3 and saved["adventure"] == 5
