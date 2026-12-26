"""Genuine loopback HTTP tests for the Migration 007 itinerary workflow."""

import os
import secrets
import subprocess
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import pytest

from backend.catalog_identity import TrustedPOICatalog
from backend.db import DuckDBQueryService
from backend.poi_registry import POIIdentityRegistry
from conftest import write_identity_parquet
from test_local_supabase_trips import live, status_is  # noqa: F401 - imported live fixture

pytestmark = pytest.mark.skipif(
    os.environ.get("TRAVELMIND_RUN_SUPABASE_INTEGRATION") != "1",
    reason="Set TRAVELMIND_RUN_SUPABASE_INTEGRATION=1 to use the existing local Supabase stack.",
)


def literal(value):
    return "'" + str(value).replace("'", "''") + "'"


@pytest.fixture
def local_admin():
    context = subprocess.run(
        ["docker", "context", "inspect", "desktop-linux", "--format", "{{.Endpoints.docker.Host}}"],
        capture_output=True, text=True, timeout=15,
    )
    if context.returncode or context.stdout.strip() != "npipe:////./pipe/dockerDesktopLinuxEngine":
        pytest.fail("The local Docker Desktop endpoint could not be verified", pytrace=False)
    docker = ["docker", "--context", "desktop-linux"]
    inspection = subprocess.run(docker + [
        "inspect", "supabase_db_TravelMind_2.0", "--format", "{{.Id}}|{{.Name}}|{{.State.Running}}",
    ], capture_output=True, text=True, timeout=15)
    if inspection.returncode or not inspection.stdout.strip().endswith("|/supabase_db_TravelMind_2.0|true"):
        pytest.fail("The existing local TravelMind DB container could not be verified", pytrace=False)
    container_id = inspection.stdout.strip().split("|")[0]
    command = docker + ["exec", "-i", container_id, "psql", "-X", "-w", "-h", "/var/run/postgresql", "-U",
                        "postgres", "-d", "postgres", "-qAt", "-v", "ON_ERROR_STOP=1", "-v", "VERBOSITY=verbose"]

    def sql(statement, expected_error=None):
        result = subprocess.run(command, input=statement, capture_output=True, text=True, timeout=20)
        if expected_error:
            assert result.returncode and f"ERROR:  {expected_error}:" in result.stderr
        elif result.returncode:
            pytest.fail("A scoped local SQL fixture operation failed", pytrace=False)
        return result.stdout.strip()

    assert sql("SELECT current_database(), inet_server_addr() IS NULL;") == "postgres|t"
    assert sql("SELECT count(*) FROM supabase_migrations.schema_migrations WHERE version='20261201000100';") == "1"
    return sql


@pytest.fixture(scope="module")
def itinerary_catalog(tmp_path_factory):
    root = tmp_path_factory.mktemp("live_itinerary_catalog")
    marker = uuid4().hex
    seed = 10000000000000000 + secrets.randbelow(70000000000000000)
    rows = [{"poi_id": f"osm:Fixture:node:{seed+i}", "osm_source_id": f"Fixture:node:{seed+i}",
             "name": f"TM007 {marker} {i}"} for i in range(6)]
    catalog = write_identity_parquet(root / "synthetic.parquet", rows)
    return {"catalog": catalog, "registry": root / "registry.duckdb", "marker": marker, "rows": rows}


@pytest.fixture(scope="module")
def live_backend_env(itinerary_catalog):
    return {"TRAVELMIND_POIS_PARQUET": str(itinerary_catalog["catalog"]),
            "TRAVELMIND_POI_REGISTRY": str(itinerary_catalog["registry"])}


def trip(live, label, owner=None, *, dated=True):
    owner = owner or live.users[0]
    payload = {"title": f"TM2A {live.marker} M7 {label}"}
    if dated:
        payload |= {"start_date": "2026-12-15", "end_date": "2026-12-18"}
    response = live.backend.post("/trips", headers=owner.bearer(), json=payload)
    status_is(response, 201, "Create a synthetic trip")
    return response.json()["id"]


def initialize(live, path, day):
    response = live.backend.post(path + "/draft", headers=live.users[0].bearer(), json={"trip_date": day})
    status_is(response, 200, "Initialize owned draft and explicit day")
    return response.json()


def payload_for(row, initialized):
    return {"poi_id": row["poi_id"], "version_id": initialized["version_id"], "day_id": initialized["day_id"]}


def identities(fixture):
    catalog = TrustedPOICatalog(DuckDBQueryService(), fixture["catalog"])
    registry = POIIdentityRegistry(fixture["registry"])
    pois = [catalog.lookup(row["poi_id"]) for row in fixture["rows"]]
    return registry, pois, [registry.reserve(poi).canonical_id for poi in pois]


def cleanup(local_admin, live, trip_id, fixture, tracked, *, seed_visit=None, seed_rating=None):
    ids = ",".join(literal(x) for x in tracked)
    known = " OR ".join(f"(poi_id={literal(poi_id)} AND source_name='tm:osm:node' AND source_record_id={literal(record)})"
                        for poi_id, record in tracked.items())
    history = ""
    if seed_visit and seed_rating:
        history = f"""
            DELETE FROM public.attraction_ratings WHERE id={literal(seed_rating)} AND visit_id={literal(seed_visit)};
            DELETE FROM public.visit_records WHERE id={literal(seed_visit)} AND trip_id={literal(trip_id)};
        """
    local_admin(f"""BEGIN; SET LOCAL lock_timeout = '3s';
        DO $guard$ BEGIN
            IF NOT EXISTS (SELECT 1 FROM public.trips WHERE id={literal(trip_id)}
                    AND user_id={literal(live.users[0].id)} AND title LIKE {literal('TM2A ' + live.marker + ' M7 %')})
               OR EXISTS (SELECT 1 FROM public.itinerary_items i JOIN public.itinerary_versions v ON v.id=i.version_id
                    WHERE i.trip_id={literal(trip_id)} AND (i.poi_id NOT IN ({ids}) OR v.status <> 'draft'))
               OR EXISTS (SELECT 1 FROM public.poi_sources WHERE poi_id IN ({ids}) AND NOT ({known})) THEN
                RAISE EXCEPTION 'Unexpected fixture dependencies' USING ERRCODE='55000';
            END IF;
        END $guard$;
        {history}
        DELETE FROM public.itinerary_items WHERE trip_id={literal(trip_id)} AND poi_id IN ({ids});
        DELETE FROM public.poi_identity_redirects WHERE from_poi_id IN ({ids}) AND to_poi_id IN ({ids})
          AND decision_ref={literal(fixture['marker'])};
        DELETE FROM public.poi_sources WHERE {known};
        DELETE FROM public.poi_catalog WHERE id IN ({ids}) AND name LIKE {literal('TM007 ' + fixture['marker'] + ' %')};
        DELETE FROM public.trip_days WHERE trip_id={literal(trip_id)};
        DELETE FROM public.itinerary_versions WHERE trip_id={literal(trip_id)};
        COMMIT;
    """)
    assert local_admin(f"SELECT count(*) FROM public.poi_catalog WHERE id IN ({ids});") == "0"


def promote_incumbent(live, poi, poi_id):
    response = live.supabase.post("/rest/v1/rpc/promote_poi", headers={"apikey": live.server_secret}, json={
        "p_poi_id": str(poi_id), "p_name": poi.name, "p_latitude": poi.latitude, "p_longitude": poi.longitude,
        "p_origin": "local", "p_sources": [{"source_name": poi.key.namespace, "source_record_id": poi.key.record_id}],
    })
    status_is(response, 200, "Create a synthetic catalog fixture via the existing promotion RPC")


def test_live_draft_initialization_and_rpc_authorization(live, local_admin):
    owner, other = live.users
    undated = trip(live, "undated", dated=False)
    bound = trip(live, "authorization")
    path = f"/trips/{bound}/itinerary/draft"
    day = {"trip_date": "2026-12-16"}
    status_is(live.backend.post(path, json=day), 401, "Deny an anonymous request")
    status_is(live.backend.post(path, headers=other.bearer(), json=day), 404, "Hide a cross-user trip")
    response = live.backend.post(f"/trips/{undated}/itinerary/draft", headers=owner.bearer(), json=day)
    status_is(response, 409, "Refuse a trip without recorded dates")
    assert response.json()["error"]["code"] == "trip_dates_required"
    assert local_admin(f"SELECT count(*) FROM public.itinerary_versions WHERE trip_id={literal(undated)};") == "0"
    response = live.backend.post(path, headers=owner.bearer(), json={"trip_date": "2026-12-28"})
    status_is(response, 422, "Reject date outside trip range")
    assert response.json()["error"]["code"] == "trip_date_out_of_range"

    rpc = "/rest/v1/rpc/initialize_draft_itinerary"
    args = {"p_user_id": owner.id, "p_trip_id": bound, "p_trip_date": "2026-12-16"}
    status_is(live.supabase.post(rpc, json=args), 401, "Deny direct anon initialization RPC")
    status_is(live.supabase.post(rpc, headers=owner.bearer(), json=args), 403, "Deny direct authenticated initialization RPC")
    status_is(live.supabase.post(rpc, headers={"apikey": live.server_secret}, json={**args, "p_user_id": other.id}),
              403, "Recheck owner inside PostgreSQL even with the service credential")
    assert local_admin(f"SELECT count(*) FROM public.itinerary_versions WHERE trip_id={literal(bound)};") == "0"


def test_live_selection_retries_redirect_history_and_grants(live, local_admin, itinerary_catalog):
    owner, other = live.users
    trip_id = trip(live, "selection")
    path = f"/trips/{trip_id}/itinerary"
    registry, pois, anchors = identities(itinerary_catalog)
    incumbent = uuid4()
    tracked = {**{anchors[i]: pois[i].key.record_id for i in range(3)}, incumbent: pois[2].key.record_id}
    visit, rating = uuid4(), uuid4()
    admin = {"apikey": live.server_secret}
    try:
        draft = initialize(live, path, "2026-12-16")
        assert draft["day_number"] == 2 and draft["version_number"] == 1
        assert initialize(live, path, "2026-12-16") == draft
        assert local_admin(f"SELECT count(*) FROM public.itinerary_versions WHERE trip_id={literal(trip_id)};") == "1"
        assert local_admin(f"SELECT count(*) FROM public.trip_days WHERE trip_id={literal(trip_id)};") == "1"
        assert local_admin(f"SELECT count(*) FROM public.trip_destinations WHERE trip_id={literal(trip_id)};") == "0"
        selection = payload_for(itinerary_catalog["rows"][0], draft)
        status_is(live.backend.post(path + "/selections", json=selection), 401, "Deny anonymous selection")
        status_is(live.backend.post(path + "/selections", headers=other.bearer(), json=selection), 404, "Hide cross-user trip")
        status_is(live.backend.post(path + "/selections", headers=owner.bearer(),
                                   json={**selection, "poi_id": "missing"}), 404, "Reject unknown catalog ID")

        args = {"p_user_id": owner.id, "p_trip_id": trip_id, "p_version_id": draft["version_id"], "p_day_id": draft["day_id"],
                "p_poi_id": str(anchors[0]), "p_name": pois[0].name, "p_latitude": pois[0].latitude,
                "p_longitude": pois[0].longitude, "p_sources": [{"source_name": pois[0].key.namespace,
                                                                  "source_record_id": pois[0].key.record_id}]}
        rpc = "/rest/v1/rpc/select_draft_poi"
        status_is(live.supabase.post(rpc, json=args), 401, "Deny direct anon selection RPC")
        status_is(live.supabase.post(rpc, headers=owner.bearer(), json=args), 403, "Deny direct authenticated selection RPC")
        status_is(live.supabase.post(rpc, headers=admin, json={**args, "p_user_id": other.id}),
                  403, "Database checks selection owner even for service role")
        direct_item = {name: draft[name] for name in ("trip_id", "version_id", "day_id")}
        for headers in (owner.bearer(), admin):
            status_is(live.supabase.post("/rest/v1/itinerary_items", headers=headers,
                                        json={**direct_item, "poi_id": str(anchors[0]), "position": 1}),
                      403, "Roles remain unable to insert itinerary items directly")

        first = live.backend.post(path + "/selections", headers=owner.bearer(), json=selection)
        status_is(first, 200, "Select the catalog POI and save it on the draft")
        item = first.json()
        assert item["poi_id"] == str(anchors[0]) and item["position"] == 1
        assert item["day_id"] == draft["day_id"] and item["version_id"] == draft["version_id"]
        repeat = live.backend.post(path + "/selections", headers=owner.bearer(), json=selection)
        status_is(repeat, 200, "Retry returns the same saved item")
        assert repeat.json() == item

        active = uuid4()
        local_admin(f"""BEGIN;
            INSERT INTO public.itinerary_versions(id,trip_id,version_number,status,activated_at)
                VALUES ({literal(active)},{literal(trip_id)},2,'active',now());
            INSERT INTO public.visit_records(id,user_id,trip_id,poi_id,itinerary_item_id) VALUES
                ({literal(visit)},{literal(owner.id)},{literal(trip_id)},{literal(anchors[0])},{literal(item['id'])});
            INSERT INTO public.attraction_ratings(id,visit_id,user_id,rating) VALUES
                ({literal(rating)},{literal(visit)},{literal(owner.id)},4);
            COMMIT;
        """)
        response = live.backend.post(path + "/selections", headers=owner.bearer(), json={**selection, "version_id": str(active)})
        status_is(response, 409, "Reject selection into an active version")
        assert response.json()["error"]["code"] == "itinerary_not_draft"
        response = live.supabase.post(rpc, headers=admin, json={**args, "p_version_id": str(active)})
        assert response.json()["code"] == "TM005"
        local_admin(f"""INSERT INTO public.itinerary_items (trip_id,version_id,day_id,poi_id,position)
            VALUES ({literal(trip_id)},{literal(active)},{literal(draft['day_id'])},{literal(anchors[0])},1);
        """, expected_error="P0001")
        assert initialize(live, path, "2026-12-16") == draft

        promote_incumbent(live, pois[1], anchors[1])
        redirect = live.supabase.post("/rest/v1/poi_identity_redirects", headers=admin, json={
            "from_poi_id": str(anchors[0]), "to_poi_id": str(anchors[1]),
            "decision_ref": itinerary_catalog["marker"], "reason": "Synthetic merge fixture",
        })
        status_is(redirect, 201, "Install a synthetic redirect")
        for request in (selection, payload_for(itinerary_catalog["rows"][1], draft)):
            result = live.backend.post(path + "/selections", headers=owner.bearer(), json=request)
            status_is(result, 200, "Deduplicate original and survivor against history")
            assert result.json() == item
        assert registry.reserve(pois[0]).canonical_id == anchors[0]
        assert registry.reserve(pois[0]).last_effective_id == anchors[1]

        promote_incumbent(live, pois[2], incumbent)
        collision = live.backend.post(path + "/selections", headers=owner.bearer(), json=payload_for(itinerary_catalog["rows"][2], draft))
        status_is(collision, 409, "A different canonical POI already owns this source")
        assert collision.json()["error"]["code"] == "poi_source_conflict"
        assert local_admin(f"SELECT count(*) FROM public.poi_catalog WHERE id={literal(anchors[2])};") == "0"

        listed = live.backend.get(path + "/items", headers=owner.bearer(), params={"version_id": draft["version_id"]})
        status_is(listed, 200, "Owner reads one unchanged saved item")
        assert listed.json() == {"results": [item]}
        status_is(live.backend.get(path + "/items", headers=other.bearer()), 404, "Cross-user listing remains hidden")
        history = local_admin(f"""
            SELECT i.poi_id,v.poi_id,a.rating,t.user_id,t.status
            FROM public.trips t JOIN public.itinerary_items i ON i.trip_id=t.id
            JOIN public.visit_records v ON v.itinerary_item_id=i.id
            JOIN public.attraction_ratings a ON a.visit_id=v.id WHERE a.id={literal(rating)};
        """)
        assert history == f"{anchors[0]}|{anchors[0]}|4|{owner.id}|draft"
    finally:
        cleanup(local_admin, live, trip_id, itinerary_catalog, tracked, seed_visit=visit, seed_rating=rating)


def test_live_concurrent_positions_and_promotion_rollback_on_failed_insert(live, local_admin, itinerary_catalog):
    owner = live.users[0]
    trip_id = trip(live, "concurrent")
    path = f"/trips/{trip_id}/itinerary"
    _, pois, anchors = identities(itinerary_catalog)
    tracked = {anchors[i]: pois[i].key.record_id for i in range(3, 6)}
    try:
        draft = initialize(live, path, "2026-12-15")
        later = initialize(live, path, "2026-12-18")
        assert later["version_id"] == draft["version_id"] and later["day_number"] == 4

        gate = Barrier(3, timeout=5)

        def concurrent(index):
            gate.wait()
            return live.backend.post(path + "/selections", headers=owner.bearer(),
                                     json=payload_for(itinerary_catalog["rows"][index], draft))

        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(concurrent, [3, 4, 3]))
        for result in results:
            status_is(result, 200, "Save or reuse an item through concurrent HTTP calls")
        a, b, replay = [result.json() for result in results]
        assert a == replay and a["id"] != b["id"]
        assert {a["position"], b["position"]} == {1, 2}
        assert {a["poi_id"], b["poi_id"]} == {str(anchors[3]), str(anchors[4])}
        listed = live.backend.get(path + "/items", headers=owner.bearer(), params={"version_id": draft["version_id"]})
        status_is(listed, 200, "Read the concurrently saved items")
        assert [row["position"] for row in listed.json()["results"]] == [1, 2]

        # A positive max-integer position is legal. The next append fails on the INSERT assignment to integer.
        local_admin(f"""
            INSERT INTO public.itinerary_items(trip_id,version_id,day_id,poi_id,position)
            VALUES ({literal(trip_id)},{literal(later['version_id'])},{literal(later['day_id'])},{literal(anchors[3])},2147483647);
        """)
        failed = live.backend.post(path + "/selections", headers=owner.bearer(),
                                   json=payload_for(itinerary_catalog["rows"][5], later))
        status_is(failed, 409, "Force item insertion failure after promotion")
        assert failed.json()["error"]["code"] == "itinerary_capacity"
        assert local_admin(f"""SELECT
          (SELECT count(*) FROM public.poi_catalog WHERE id={literal(anchors[5])}),
          (SELECT count(*) FROM public.poi_sources WHERE source_name='tm:osm:node' AND source_record_id={literal(pois[5].key.record_id)}),
          (SELECT count(*) FROM public.itinerary_items WHERE day_id={literal(later['day_id'])}),
          (SELECT max(position) FROM public.itinerary_items WHERE day_id={literal(later['day_id'])});
        """) == "0|0|1|2147483647"
    finally:
        cleanup(local_admin, live, trip_id, itinerary_catalog, tracked)
