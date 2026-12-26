"""Opt-in HTTP approval tests using temporary catalog identities and guarded cleanup."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from datetime import time
import os
import secrets
from threading import Barrier
from uuid import uuid4

import duckdb
import httpx
import pytest
from pydantic import SecretStr

from backend.catalog_identity import TrustedPOICatalog
from backend.config import Settings
from backend.db import DuckDBQueryService
from backend.main import create_app
from backend.poi_promotion import promotion_sources
from backend.poi_registry import canonical_anchor
from conftest import write_identity_parquet
from test_local_supabase_itinerary import literal, local_admin, payload_for
from test_local_supabase_trips import live, status_is


pytestmark = pytest.mark.skipif(os.environ.get("TRAVELMIND_RUN_SUPABASE_INTEGRATION") != "1",
                                reason="Set TRAVELMIND_RUN_SUPABASE_INTEGRATION=1 for local planning integration.")


@pytest.fixture(scope="module")
def planning_catalog(tmp_path_factory):
    root = tmp_path_factory.mktemp("live_planning_catalog")
    record = 10000000000000000 + secrets.randbelow(70000000000000000)
    marker = uuid4().hex
    rows = [{"poi_id": f"osm:Fixture:node:{record+i}", "osm_source_id": f"Fixture:node:{record+i}",
             "name": f"TM65C {marker} {i}", "latitude": 48.85341, "longitude": 2.3488 + i * 0.0001}
            for i in range(6)]
    initial = write_identity_parquet(root / "identity.parquet", rows)
    catalog = root / "pois.parquet"
    with duckdb.connect() as db:
        db.read_parquet(str(initial)).project(
            "*, 'sightseeing' AS travel_category, 'FR' AS country_iso2_for_use",
        ).write_parquet(str(catalog))
    lookup = TrustedPOICatalog(DuckDBQueryService(), catalog)
    anchors = {str(canonical_anchor(lookup.lookup(row["poi_id"]).key)): str(record + i) for i, row in enumerate(rows)}
    return {"catalog": catalog, "registry": root / "registry.duckdb", "marker": marker, "rows": rows, "anchors": anchors}


@pytest.fixture(scope="module")
def live_backend_env(planning_catalog):
    return {"TRAVELMIND_POIS_PARQUET": str(planning_catalog["catalog"]),
            "TRAVELMIND_POI_REGISTRY": str(planning_catalog["registry"])}


@pytest.fixture
def scenario(live, local_admin, planning_catalog):
    owner = live.users[0]
    title = f"TM2A {live.marker} TM65C {uuid4().hex}"
    created = live.backend.post("/trips", headers=owner.bearer(), json={
        "title": title, "start_date": "2026-12-15", "end_date": "2026-12-19",
    })
    status_is(created, 201, "Create a dated synthetic planning trip")
    trip_id = created.json()["id"]
    try:
        yield f"/trips/{trip_id}", owner.bearer(), trip_id
    finally:
        tracked = planning_catalog["anchors"]
        ids = ",".join(map(literal, tracked))
        valid = " OR ".join(f"(poi_id={literal(anchor)} AND source_name='tm:osm:node' AND source_record_id={literal(record)})"
                            for anchor, record in tracked.items())
        local_admin(f"""BEGIN;
        DO $check$ BEGIN
            IF NOT EXISTS (SELECT FROM public.trips WHERE id={literal(trip_id)} AND user_id={literal(owner.id)}
                           AND title={literal(title)})
                OR EXISTS (SELECT FROM public.itinerary_items WHERE trip_id={literal(trip_id)} AND poi_id NOT IN ({ids}))
                OR EXISTS (SELECT FROM public.itinerary_items WHERE trip_id<>{literal(trip_id)} AND poi_id IN ({ids}))
                OR EXISTS (SELECT FROM public.poi_sources WHERE poi_id IN ({ids}) AND NOT ({valid}))
                OR EXISTS (SELECT FROM public.poi_catalog WHERE id IN ({ids}) AND
                           name NOT LIKE {literal('TM65C ' + planning_catalog['marker'] + ' %')})
            THEN RAISE EXCEPTION 'Unexpected planning fixture ownership or dependencies'; END IF;
        END $check$;
        UPDATE public.itinerary_versions SET status='draft', activated_at=NULL WHERE trip_id={literal(trip_id)};
        DELETE FROM public.itinerary_items WHERE trip_id={literal(trip_id)} AND poi_id IN ({ids});
        DELETE FROM public.itinerary_versions WHERE trip_id={literal(trip_id)};
        DELETE FROM public.trip_days WHERE trip_id={literal(trip_id)};
        DELETE FROM public.poi_operational_observations WHERE poi_id IN ({ids}) AND source_ref={literal(planning_catalog['marker'])};
        DELETE FROM public.poi_identity_redirects WHERE from_poi_id IN ({ids}) AND to_poi_id IN ({ids})
            AND decision_ref={literal(planning_catalog['marker'])};
        DELETE FROM public.poi_sources WHERE {valid};
        DELETE FROM public.poi_catalog WHERE id IN ({ids});
        COMMIT;""")
        assert local_admin(f"SELECT count(*) FROM public.poi_catalog WHERE id IN ({ids});") == "0"


def request_for(fixture, indices=(0, 1), *, strict=False):
    return {"geonameid": "2988507", "mode": "selected_visits",
            "opening_policy": "require_verified" if strict else "allow_unknown",
            "mandatory_poi_ids": [fixture["rows"][index]["poi_id"] for index in indices],
            "days": [{"date": f"2026-12-{n}", "start": "09:00", "end": "13:00", "max_visits": 1,
                      "breaks": [{"start": 630, "end": 645}]} for n in (15, 16)]}


def preview(live, path, auth, request):
    response = live.backend.post(path + "/planning/proposals", headers=auth, json=request, timeout=18)
    status_is(response, 200, "Generate a real authenticated planning proposal")
    return response.json()


def approval(path, preview, *, key=None, ack=True):
    proposal = preview["proposal"]
    return (f"{path}/planning/proposals/{proposal['proposal_id']}/approve",
            {"idempotency_key": str(key or uuid4()), "input_sha256": proposal["input_sha256"], "acknowledge_assumptions": ack})


def apply(live, auth, target, expected=200):
    url, payload = target
    response = live.backend.post(url, headers=auth, json=payload, timeout=22)
    status_is(response, expected, f"Approve exact held proposal (code {response.json().get('error', {}).get('code')})")
    return response.json()


def assert_readback(live, path, auth, result, proposal):
    version = result["version"]
    response = live.backend.get(f"{path}/itinerary/versions/{version['id']}", headers=auth)
    status_is(response, 200, "Read complete saved itinerary version through the owner API")
    read = response.json()
    assert read == version and read["status"] == "active" and read["is_current"]
    assert read["plan_snapshot"]["proposal"] == proposal and read["plan_snapshot"]["schema_version"] == 1
    assert read["plan_snapshot"]["acknowledged_assumptions"]
    for item in read["items"]:
        day = next(day for day in proposal["schedules"] if day["date"] == item["day"]["trip_date"])
        visit = day["visits"][item["position"] - 1]
        leg = day["legs"][item["position"] - 1]
        assert item["planned_start"] == time(visit["visit"]["start"] // 60, visit["visit"]["start"] % 60).isoformat()
        assert item["planned_end"] == time(visit["visit"]["end"] // 60, visit["visit"]["end"] % 60).isoformat()
        assert item["estimated_duration_minutes"] == visit["visit"]["end"] - visit["visit"]["start"]
        assert item["estimated_travel_minutes"] == leg["arrive"] - leg["depart"]
        public_poi = next(poi for poi in proposal["selected"] if poi["poi_id"] == visit["poi_id"])
        assert (item["poi"]["name"], item["poi"]["latitude"]) == (public_poi["name"], public_poi["coordinates"]["latitude"])
    assert len(read["items"]) == 2
    return read


def capture_transaction_request(live, fixture, trip_id, req, previewed):
    catalog = TrustedPOICatalog(DuckDBQueryService(), fixture["catalog"])
    result = previewed["proposal"]
    records = [catalog.lookup(poi_id) for poi_id in req["mandatory_poi_ids"]]
    keys = [{"poi_id": poi.catalog_id, "anchor_id": str(canonical_anchor(poi.key)),
             "source_name": poi.key.namespace, "source_record_id": poi.key.record_id} for poi in records]
    headers = {"apikey": live.server_secret}
    state_args = {"p_user_id": live.users[0].id, "p_trip_id": trip_id, "p_keys": keys}
    response = live.supabase.post("/rest/v1/rpc/read_planning_state_v1", headers=headers, json=state_args)
    status_is(response, 200, "Read the exact current transaction preconditions")
    state = response.json()
    by_poi = {entry["poi_id"]: entry for entry in state["identities"]}
    promotions = [{
        "poi_id": poi.catalog_id, "anchor_id": by_poi[poi.catalog_id]["anchor_id"],
        "effective_id": by_poi[poi.catalog_id]["effective_id"], "name": poi.name, "longitude": poi.longitude,
        "latitude": poi.latitude, "sources": promotion_sources(poi),
    } for poi in records]
    return state_args | {
        "p_proposal_id": result["proposal_id"], "p_input_sha256": result["input_sha256"], "p_key": str(uuid4()),
        "p_fingerprint": state["fingerprint"], "p_approve_before": (datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
        "p_snapshot": {"schema_version": 1, "request": req, "proposal": result}, "p_promotions": promotions,
    }


def test_live_planning_approval_version_history_and_access(live, local_admin, planning_catalog, scenario):
    path, auth, trip_id = scenario
    other = live.users[1].bearer()
    req = request_for(planning_catalog)
    status_is(live.backend.post(path + "/planning/proposals", json=req), 401, "Anonymous planning denied")
    status_is(live.backend.post(path + "/planning/proposals", headers=other, json=req), 404, "Cross-user planning hidden")
    status_is(live.backend.post(path + "/planning/proposals", headers=auth, json=req | {"candidate_limit": 61}),
              422, "Validate planning bounds")
    status_is(live.backend.patch("/preferences", headers=auth, json={"interests": {"food": 5, "nature": 3}}), 200, "Save global")
    status_is(live.backend.patch(path + "/preferences", headers=auth, json={"interests": {"food": 0}}), 200, "Save trip override")
    first = preview(live, path, auth, req)
    assert first["approvable"] and first["acknowledgment_required"] and first["proposal"]["outcome"] == "provisional"
    assert first["proposal"]["hybrid"]["selected_algorithm"] in {"greedy", "cp_sat"}
    assert not planning_catalog["registry"].exists()
    assert local_admin(f"SELECT count(*) FROM public.itinerary_versions WHERE trip_id={literal(trip_id)}") == "0"
    assert local_admin(f"SELECT count(*) FROM public.trip_days WHERE trip_id={literal(trip_id)}") == "0"
    target = approval(path, first)
    get_url = target[0].removesuffix("/approve")
    get = live.backend.get(get_url, headers=auth)
    status_is(get, 200, "Read server-held preview")
    assert get.json() == first
    status_is(live.backend.get(get_url, headers=other), 404, "Hide cross-user proposal")
    status_is(live.backend.post(target[0], json=target[1], headers=other), 404, "Reject cross-user approval")
    status_is(live.backend.post(target[0], json=target[1] | {"schedules": []}, headers=auth), 422, "Reject tampered payload")
    missing_ack = apply(live, auth, (target[0], target[1] | {"acknowledge_assumptions": False}), 409)
    assert missing_ack["error"]["code"] == "planning_acknowledgment_required"
    nonapprovable = preview(live, path, auth, request_for(planning_catalog, strict=True))
    assert not nonapprovable["approvable"] and nonapprovable["proposal"]["outcome"] == "missing_required_information"
    apply(live, auth, approval(path, nonapprovable), 404)

    initial = apply(live, auth, target)
    read = assert_readback(live, path, auth, initial, first["proposal"])
    assert apply(live, auth, target)["version"]["id"] == read["id"]
    settings = Settings(supabase_url=str(live.supabase.base_url), supabase_publishable_key=SecretStr(live.supabase.headers["apikey"]),
                        supabase_server_secret=SecretStr(live.server_secret), pois_path=planning_catalog["catalog"],
                        poi_registry_path=planning_catalog["registry"])
    async def check_restart():
        transport = httpx.ASGITransport(app=create_app(settings))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as restarted:
            status_is(await restarted.get(get_url, headers=auth), 404, "Fresh app has no held preview")
            replay = await restarted.post(target[0], headers=auth, json=target[1])
            status_is(replay, 200, "Fresh app replays the database receipt using the real local gateway")
            assert replay.json()["replayed"] and replay.json()["version"]["id"] == read["id"]

    asyncio.run(check_restart())
    assert local_admin(f"SELECT count(*) FROM public.itinerary_versions WHERE trip_id={literal(trip_id)}") == "1"

    second = preview(live, path, auth, req)
    second_target = approval(path, second)
    reused = (second_target[0], second_target[1] | {"idempotency_key": target[1]["idempotency_key"]})
    assert apply(live, auth, reused, 409)["error"]["code"] == "planning_idempotency_conflict"
    newer = assert_readback(live, path, auth, apply(live, auth, second_target), second["proposal"])
    assert newer["version_number"] == read["version_number"] + 1
    older = live.backend.get(f"{path}/itinerary/versions/{read['id']}", headers=auth).json()
    assert older == read | {"is_current": False, "status": "superseded"}
    local_admin(f"UPDATE public.itinerary_items SET position=99 WHERE id={literal(older['items'][0]['id'])}", expected_error="P0001")
    status_is(live.backend.get(f"{path}/itinerary/versions/{read['id']}", headers=other), 404, "Hide cross-user version")

    stale_plan = preview(live, path, auth, req)
    pending_write = capture_transaction_request(live, planning_catalog, trip_id, req, stale_plan)
    timestamp = live.backend.get(path, headers=auth).json()["updated_at"]
    draft = live.backend.post(path + "/itinerary/draft", headers=auth, json={"trip_date": "2026-12-15"})
    status_is(draft, 200, "Initialize a legacy manual draft alongside accepted history")
    status_is(live.backend.post(path + "/itinerary/selections", headers=auth,
                              json=payload_for(planning_catalog["rows"][4], draft.json())),
              200, "Write through the unchanged manual selection endpoint")
    assert live.backend.get(path, headers=auth).json()["updated_at"] == timestamp
    contested = live.supabase.post("/rest/v1/rpc/approve_planning_proposal_v1", json=pending_write,
                                   headers={"apikey": live.server_secret})
    assert contested.status_code >= 400 and contested.json()["code"] == "TM010"
    assert apply(live, auth, approval(path, stale_plan), 409)["error"]["code"] == "planning_proposal_stale"
    manual = live.backend.get(f"{path}/itinerary/versions/{draft.json()['version_id']}", headers=auth).json()
    assert manual["status"] == "draft" and manual["plan_snapshot"] is None and manual["items"][0]["planned_start"] is None
    versions = live.backend.get(path + "/itinerary/versions", headers=auth).json()["results"]
    assert [item["status"] for item in versions] == ["draft", "active", "superseded"]
    rpc_args = {"p_user_id": live.users[0].id, "p_trip_id": trip_id, "p_proposal_id": first["proposal"]["proposal_id"],
                "p_input_sha256": first["proposal"]["input_sha256"], "p_key": target[1]["idempotency_key"]}
    rpc = "/rest/v1/rpc/read_planning_receipt_v1"
    status_is(live.supabase.post(rpc, json=rpc_args, headers=auth), 403, "Deny direct authenticated privileged RPC")
    status_is(live.supabase.post(rpc, json=rpc_args | {"p_user_id": live.users[1].id},
                                headers={"apikey": live.server_secret}), 403, "Recheck owner inside PostgreSQL")


def test_live_stale_preferences_evidence_and_redirects(live, local_admin, planning_catalog, scenario):
    path, auth, trip_id = scenario
    req = request_for(planning_catalog)
    for endpoint, dimension in (("/preferences", "nature"), (path + "/preferences", "food")):
        before = preview(live, path, auth, req)
        status_is(live.backend.patch(endpoint, headers=auth, json={"interests": {dimension: 2}}), 200, "Change saved preference")
        assert apply(live, auth, approval(path, before), 409)["error"]["code"] == "planning_proposal_stale"

    registered = assert_readback(live, path, auth, apply(live, auth, approval(path, (before := preview(live, path, auth, req)))),
                                 before["proposal"])
    first, second = [item["poi_id"] for item in registered["items"]]
    evidence = preview(live, path, auth, req)
    ref = literal(planning_catalog["marker"])
    local_admin(f"""INSERT INTO public.poi_operational_observations
        (poi_id,fact_key,scope_key,source_ref,observation_ref,observed_at,value,value_schema_version)
        VALUES ({literal(first)}, 'visit_duration', 'default', {ref}, 'fixture-duration', now(),
                '{{"min_minutes":70,"max_minutes":70}}', 1);""")
    assert apply(live, auth, approval(path, evidence), 409)["error"]["code"] == "planning_proposal_stale"
    redirect = preview(live, path, auth, req)
    local_admin(f"""INSERT INTO public.poi_identity_redirects (from_poi_id,to_poi_id,reason,decision_ref)
        VALUES ({literal(first)}, {literal(second)}, '6.5C test', {ref});""")
    assert apply(live, auth, approval(path, redirect), 409)["error"]["code"] == "planning_proposal_stale"
    assert local_admin(f"SELECT count(*) FROM public.itinerary_versions WHERE trip_id={literal(trip_id)}") == "1"


def test_live_rollback_and_concurrent_retry(live, local_admin, planning_catalog, scenario):
    path, auth, trip_id = scenario
    req = request_for(planning_catalog, (2, 3))
    previewed = preview(live, path, auth, req)
    target = approval(path, previewed)
    marker = "tm65c_" + uuid4().hex
    local_admin(f"""BEGIN;
        CREATE FUNCTION travelmind_internal.{marker}() RETURNS trigger LANGUAGE plpgsql AS $fixture$
        BEGIN
            IF EXISTS (SELECT 1 FROM public.itinerary_items WHERE version_id = NEW.version_id)
            THEN RAISE EXCEPTION 'Scoped fixture second visit failure' USING ERRCODE = '23514'; END IF;
            RETURN NEW;
        END;
        $fixture$;
        CREATE TRIGGER {marker} BEFORE INSERT ON public.itinerary_items FOR EACH ROW
            WHEN (NEW.trip_id = {literal(trip_id)}::uuid) EXECUTE FUNCTION travelmind_internal.{marker}();
        COMMIT;""")
    try:
        apply(live, auth, target, 409)
        rollback_counts = local_admin(f"""SELECT (SELECT count(*) FROM public.itinerary_versions WHERE trip_id={literal(trip_id)}),
             (SELECT count(*) FROM public.trip_days WHERE trip_id={literal(trip_id)}),
             (SELECT count(*) FROM public.itinerary_items WHERE trip_id={literal(trip_id)}),
             (SELECT count(*) FROM travelmind_internal.planning_approval_receipts WHERE trip_id={literal(trip_id)}),
             (SELECT count(*) FROM public.poi_catalog WHERE name LIKE {literal('TM65C ' + planning_catalog['marker'] + ' %')});""")
        assert rollback_counts == "0|0|0|0|0"
        with duckdb.connect(str(planning_catalog["registry"]), read_only=True) as registry:
            anchor_ids = [list(planning_catalog["anchors"])[i] for i in (2, 3)]
            assert registry.execute("""SELECT count(*) FROM accepted_poi_identity_v1
                WHERE canonical_poi_id IN (?::uuid,?::uuid) AND last_promoted_at IS NULL""", anchor_ids).fetchone()[0] == 2
    finally:
        local_admin(f"BEGIN; DROP TRIGGER {marker} ON public.itinerary_items; DROP FUNCTION travelmind_internal.{marker}(); COMMIT;")

    def parallel(targets):
        barrier = Barrier(2)

        def call(target):
            barrier.wait(timeout=5)
            return live.backend.post(target[0], headers=auth, json=target[1], timeout=22)

        with ThreadPoolExecutor(max_workers=2) as pool:
            return list(pool.map(call, targets))

    duplicates = parallel((target, target))
    for response in duplicates:
        status_is(response, 200, "Concurrent duplicate retries converge on one committed version")
    assert len({response.json()["version"]["id"] for response in duplicates}) == 1
    assert sum(response.json()["replayed"] for response in duplicates) == 1
    candidates = [approval(path, preview(live, path, auth, req)) for _ in range(2)]
    opponents = parallel(candidates)
    assert sorted(response.status_code for response in opponents) == [200, 409]
    assert next(response.json() for response in opponents if response.status_code == 409)["error"]["code"] == "planning_proposal_stale"
    assert local_admin(f"SELECT count(*) FROM public.itinerary_versions WHERE trip_id={literal(trip_id)}") == "2"
