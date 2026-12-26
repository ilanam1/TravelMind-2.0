import asyncio
from dataclasses import replace
from hashlib import sha256
import os
from types import SimpleNamespace
from uuid import UUID

import duckdb
import httpx
from pydantic import SecretStr
import pytest

from backend.config import Settings
from backend.models import TripDestination
from backend.planning.evaluation_fixtures import AS_OF, DESTINATION, IDS, MatrixFixture, candidate, days_for, trip_for
from backend.planning.models import PlanningRequest
from backend.planning.optimizer import optimize
from backend.planning.service import CatalogInputs, PlanningService, _fetch_operational
from backend.recommendations.preferences import resolve_preferences
from backend.supabase import SupabaseError, SupabaseSession, supabase_client, user_token_claims, verify_user
from conftest import write_identity_parquet
from test_local_supabase_trips import live, live_backend_env, status_is  # noqa: F401 - imported integration fixtures
from test_trips import PARIS_FR


POI = "osm:France:node:7000"
OTHER = "osm:France:node:7001"
FAR = "osm:France:node:7002"
HOTEL = "osm:France:node:7003"


@pytest.fixture
def settings(fixture_settings, tmp_path):
    source = write_identity_parquet(tmp_path / "identity.parquet", [
        {"poi_id": poi_id, "osm_source_id": poi_id.removeprefix("osm:"), "latitude": lat, "longitude": 2.35}
        for poi_id, lat in ((POI, 48.85), (OTHER, 48.86), (FAR, 50.0), (HOTEL, 48.85))
    ])
    target = tmp_path / "catalog.parquet"
    with duckdb.connect() as db:
        catalog = db.read_parquet(str(source)).project(
            "*, CASE WHEN poi_id = 'osm:France:node:7003' THEN 'accommodation' ELSE 'sightseeing' END travel_category"
        )
        catalog.write_parquet(str(target))
    return replace(fixture_settings, pois_path=target, poi_registry_path=tmp_path / "registry.duckdb")


def selected(*ids, **options):
    return PlanningRequest(geonameid="0001", days=days_for(2), mode="selected_visits", mandatory_poi_ids=ids, **options)


@pytest.mark.parametrize(("poi_id", "reason"), [(FAR, "outside_scope"), (HOTEL, "mandatory_excluded"),
                                                ("osm:France:node:9999", "identity_unresolved")])
def test_trusted_mandatory_conflicts(settings, poi_id, reason):
    request = selected(poi_id, radius_km=3)
    plan = PlanningService(settings).prepare(trip_for(request.days), request, resolve_preferences({}, {}), as_of=AS_OF)
    assert plan.blockers[0].poi_id == poi_id and plan.blockers[0].code == reason
    assert not plan.candidates and not optimize(plan).schedules


def test_mandatory_lookup_pins_catalog_and_does_not_create_registry(monkeypatch, settings):
    def unexpected(*args, **kwargs):
        pytest.fail("Selected-visits must not request optional recommendations.")

    monkeypatch.setattr("backend.planning.service.generate_recommendations", unexpected)
    request = selected(POI, candidate_limit=1)
    service = PlanningService(settings)
    before = sha256(settings.pois_path.read_bytes()).hexdigest()
    plan = service.prepare(trip_for(request.days), request, resolve_preferences({}, {}), as_of=AS_OF)
    result = optimize(plan)
    assert result.solver_outcome == "optimal" and result.mandatory_satisfied == (POI,)
    assert (plan.destination.geonameid, plan.destination.timezone) == ("0001", "Europe/Paris")
    assert len(plan.candidates) == 1 and plan.snapshot[0] == before
    assert result.input_sha256 == plan.digest() and sha256(settings.pois_path.read_bytes()).hexdigest() == before
    assert not settings.poi_registry_path.exists()
    assert "tm:osm" not in result.model_dump_json()


def test_planning_uses_saved_destination_and_rejects_conflicting_identity(settings, monkeypatch):
    request = selected(POI, candidate_limit=1)
    service = PlanningService(settings)
    monkeypatch.setattr(service.destinations, "lookup", lambda *_: pytest.fail("Unexpected catalog destination lookup"))
    saved = TripDestination.model_validate(PARIS_FR)
    trip = trip_for(request.days).model_copy(update={"destination": saved})
    preferences = resolve_preferences({}, {})
    plan = service.prepare(trip, request, preferences, as_of=AS_OF)
    assert plan.destination.geonameid == saved.geonameid
    assert plan.destination.coordinates.latitude == saved.latitude
    with pytest.raises(SupabaseError) as error:
        service.prepare(trip, request.model_copy(update={"geonameid": "0002"}), preferences, as_of=AS_OF)
    assert error.value.status == 409 and error.value.code == "trip_destination_mismatch"


def test_optional_candidates_bounded_and_mandatory_outside_top_list(settings, monkeypatch):
    from backend.recommendations.ranking import Recommendation

    optional = Recommendation.model_construct(
        poi_id=OTHER, latitude=48.86, longitude=2.35, category="sightseeing", final_score=70.0, interest_score=0.0,
        matched_interests=(), interest_evidence_insufficient=True,
    )
    observed = []

    def recommendations(*args, resolved, memory_status):
        observed.append(args[-2])
        assert resolved.geonameid == "0001"
        return SimpleNamespace(results=(optional,))

    monkeypatch.setattr("backend.planning.service.generate_recommendations", recommendations)
    request = PlanningRequest(geonameid="0001", days=days_for(1), candidate_limit=2, mandatory_poi_ids=(POI,))
    plan = PlanningService(settings).prepare(trip_for(request.days), request, resolve_preferences({}, {}), as_of=AS_OF)
    assert tuple(item.poi_id for item in plan.candidates) == (POI, OTHER)
    assert observed[0].geonameid == "0001" and observed[0].limit == 2


def test_known_effective_identity_aliases_and_exclusions():
    service = PlanningService(Settings(), travel=MatrixFixture({}))
    known = UUID(int=11)
    source = CatalogInputs(DESTINATION, (candidate(0), candidate(1)), (), (), ())
    prefs = resolve_preferences({}, {})
    request = PlanningRequest(geonameid="1", days=days_for(1), candidate_limit=2, mandatory_poi_ids=IDS[:2])
    identities = dict.fromkeys(IDS[:2], known)
    plan = service._assemble(trip_for(request.days), request, prefs, source, AS_OF, identities, {})
    result = optimize(plan)
    assert result.mandatory_aliases == {IDS[0]: IDS[0], IDS[1]: IDS[0]}
    assert result.mandatory_satisfied == IDS[:2] and result.selected_visit_count == 1
    assert str(known) not in result.model_dump_json()
    exclusion = request.model_copy(update={"mandatory_poi_ids": IDS[:1], "excluded_poi_ids": (IDS[1],)})
    source = replace(source, candidates=(candidate(0),), exclusions=(candidate(1),))
    blocked = service._assemble(trip_for(request.days), exclusion, prefs, source, AS_OF, identities, {})
    assert blocked.blockers[0].code == "mandatory_excluded"


def test_registry_reads_only_previously_promoted(settings):
    service = PlanningService(settings)
    request = selected(POI, OTHER)
    source = service._collect(trip_for(request.days), request, resolve_preferences({}, {}))
    with duckdb.connect(str(settings.poi_registry_path)) as db:
        db.execute("""CREATE TABLE accepted_poi_identity_v1 (
            source_name VARCHAR, source_record_id VARCHAR, last_effective_poi_id UUID, last_promoted_at TIMESTAMP)""")
        db.execute("""INSERT INTO accepted_poi_identity_v1 VALUES
            ('tm:osm:node', '7000', '00000000-0000-0000-0000-000000000001', now()),
            ('tm:osm:node', '7001', '00000000-0000-0000-0000-000000000002', NULL)""")
    before = sha256(settings.poi_registry_path.read_bytes()).hexdigest()
    assert service._registered(source.candidates) == {POI: UUID(int=1)}
    assert sha256(settings.poi_registry_path.read_bytes()).hexdigest() == before


def test_protected_reader_follows_scoped_redirect_with_get_only():
    first, final = UUID(int=7), UUID(int=8)
    received = []

    def api(req):
        assert req.method == "GET"
        received.append(req.url.path)
        if req.url.path.endswith("poi_identity_redirects"):
            origins = req.url.params["from_poi_id"]
            if origins == f"in.({first})":
                return httpx.Response(200, json=[{"from_poi_id": str(first), "to_poi_id": str(final)}])
            assert origins == f"in.({final})"
            return httpx.Response(200, json=[])
        assert req.url.params["poi_id"] == f"in.({final})" and req.url.params["scope_key"] == "eq.default"
        return httpx.Response(200, json=[{
            "poi_id": str(final), "fact_key": "opening_hours", "scope_key": "default", "source_ref": "private-fixture",
            "observation_ref": "private-row", "observed_at": AS_OF.isoformat(), "value_schema_version": 1,
            "value": {"status": "closed"},
        }])

    async def run():
        async with httpx.AsyncClient(base_url="http://127.0.0.1:54321", transport=httpx.MockTransport(api)) as client:
            source = CatalogInputs(DESTINATION, (candidate(0),), (), (), ())
            return await _fetch_operational(client, {IDS[0]: first}, source)

    aliases, observations = asyncio.run(run())
    assert aliases == {IDS[0]: final} and observations[final][0].value.closed
    assert len(received) == 3


@pytest.mark.skipif(os.environ.get("TRAVELMIND_RUN_SUPABASE_INTEGRATION") != "1",
                    reason="Set TRAVELMIND_RUN_SUPABASE_INTEGRATION=1 to verify the existing local stack.")
def test_live_owned_planning_reads_saved_preferences_and_never_saves(live, settings):
    owner, other = live.users
    request = selected(POI, candidate_limit=1)
    created = live.backend.post("/trips", headers=owner.bearer(), json={
        "title": f"TM2A {live.marker} Planning read-only",
        "start_date": request.days[0].date.isoformat(), "end_date": request.days[-1].date.isoformat(),
    })
    status_is(created, 201, "Create dated synthetic planning trip")
    trip_id = UUID(created.json()["id"])
    status_is(live.backend.patch("/preferences", headers=owner.bearer(), json={"interests": {"food": 5, "nature": 3}}),
              200, "Save synthetic global preferences")
    status_is(live.backend.patch(f"/trips/{trip_id}/preferences", headers=owner.bearer(), json={"interests": {"food": 0}}),
              200, "Save synthetic trip override")
    configured = replace(settings, supabase_url=str(live.supabase.base_url),
                         supabase_publishable_key=SecretStr(live.supabase.headers["apikey"]))
    service = PlanningService(configured)

    async def run():
        async with supabase_client(configured, None, owner.token) as client:
            user = await verify_user(client, user_token_claims(owner.token))
            session = SupabaseSession(client, user)
            plan = await service.prepare_owned(session, trip_id, request)
            assert plan.preferences == resolve_preferences({"food": 5, "nature": 3}, {"food": 0}).vector
            result = await service.propose_owned(session, trip_id, request)
            assert result.mandatory_satisfied == (POI,) and result.outcome == "provisional"
            assert result.trip_revision == (await session.trip(trip_id)).updated_at
        async with supabase_client(configured, None, other.token) as client:
            user = await verify_user(client, user_token_claims(other.token))
            with pytest.raises(SupabaseError) as error:
                await service.propose_owned(SupabaseSession(client, user), trip_id, request)
            assert error.value.status == 404

    asyncio.run(run())
    response = live.supabase.get("/rest/v1/itinerary_versions", params={"trip_id": f"eq.{trip_id}"}, headers=owner.bearer())
    status_is(response, 200, "Check that planning did not create an itinerary version")
    assert response.json() == [] and not settings.poi_registry_path.exists()
