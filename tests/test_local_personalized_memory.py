"""Real loopback Auth, PostgreSQL, catalog, ranking API and scripted chat integration."""

import os
import secrets
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime
from zoneinfo import ZoneInfo

import duckdb
import httpx
import pytest
from pydantic import SecretStr

from backend.agents.personalization_contracts import RECOMMENDATION_TOOL
from backend.agents.context_contracts import KNOWLEDGE_TOOL, WEATHER_TOOL
from backend.config import Settings
from backend.main import create_app
from backend.weather import OpenMeteoProvider
from test_agents import Script, action
from test_local_supabase_itinerary import literal, local_admin, trip
from test_local_supabase_trips import live, status_is
from test_personalization_agents import interest, recommend_args
from test_recommendation_api import SEARCH, write_recommendation_pois
from test_trips import call
from test_weather_and_knowledge import daily_payload, profile, weather_args

pytestmark = pytest.mark.skipif(os.getenv("TRAVELMIND_RUN_SUPABASE_INTEGRATION") != "1",
                                reason="Use the existing real-local Supabase stack.")


@pytest.fixture(scope="module")
def memory_catalog(tmp_path_factory):
    root = tmp_path_factory.mktemp("memory_catalog")
    seed = 10000000000000000 + secrets.randbelow(70000000000000000)
    target = root / "memory.parquet"
    base = root / "base.parquet"
    cafe, park, hotel, _, _ = write_recommendation_pois(base, seed, "Memory fixture")
    garden = f"osm:Fixture:node:{seed + 10}"
    with duckdb.connect() as db:
        db.query("""
            SELECT * FROM read_parquet(?)
            UNION ALL
            SELECT * REPLACE (? AS poi_id, ? AS osm_source_id, 'Memory fixture Garden' AS name, 48.853 AS latitude)
            FROM read_parquet(?) WHERE poi_id = ?
        """, params=[str(base), garden, garden.removeprefix("osm:"), str(base), park]).write_parquet(str(target))
    return target, root / "unused-registry.duckdb", cafe, park, garden, hotel


@pytest.fixture(scope="module")
def live_backend_env(memory_catalog, fixture_settings):
    return {"TRAVELMIND_POIS_PARQUET": str(memory_catalog[0]), "TRAVELMIND_POI_REGISTRY": str(memory_catalog[1]),
            "TRAVELMIND_GEONAMES_PARQUET": str(fixture_settings.geonames_path)}


def test_real_local_rating_lifecycle(live, memory_catalog, fixture_settings, local_admin):
    owner, other = live.users
    headers = owner.bearer()
    api = live.backend
    path = f"/trips/{trip(live, 'memory rating trip')}"
    second_path = f"/trips/{trip(live, 'memory recommendation trip')}"
    trip_id = path.rsplit("/", 1)[1]
    second_trip_id = second_path.rsplit("/", 1)[1]
    dataset, registry, cafe, park, garden, hotel = memory_catalog

    def checked(response, operation, status=200):
        status_is(response, status, operation)
        return response.json()

    def read(route="/memory", auth=headers):
        return checked(api.get(route, headers=auth), f"Read {route}")

    def rate(poi_id, rating, revision, *, route=path, auth=headers):
        return api.put(route + "/memory/feedback", headers=auth,
                       json={"poi_id": poi_id, "rating": rating, "revision": revision})

    def rank(**overrides):
        return checked(api.post(second_path + "/recommendations", headers=headers, json=SEARCH | overrides), "Rank POIs")

    def learned(result, name="nature"):
        return next(item for item in result["learned_interests"] if item["interest"] == name)

    def first(result):
        return result["results"][0]["poi_id"]

    explicit = read("/preferences")
    trip_prefs = read(path + "/preferences")
    cold = read()
    assert cold["enabled"] and cold["writable"] and cold["feedback"] == cold["learned_interests"] == []
    assert first(rank()) == cafe
    assert api.get("/memory").status_code == 401
    assert rate(park, 5, cold["revision"], auth=other.bearer()).status_code == 404
    assert rate("osm:Fixture:node:1", 5, cold["revision"]).status_code == 404
    assert rate(hotel, 5, cold["revision"]).status_code == 422
    forged = api.put(path + "/memory/feedback", headers=headers, json={
        "poi_id": park, "rating": 5, "revision": cold["revision"], "feature_profile": {"nature": 1},
    })
    assert forged.status_code == 422 and read()["feedback"] == []

    one = checked(rate(park, 5, cold["revision"]), "Record a nature rating")
    assert learned(one)["weight"] is None and len(one["feedback"]) == 1 and first(rank()) == cafe
    record, = one["feedback"]
    assert record["trip_id"] == trip_id and record["provenance"] == "catalog_rating"
    assert record["feature_profile"]["features"][0]["strength"] == 0.75
    assert rate(park, 5, cold["revision"]).status_code == 409
    assert checked(rate(park, 5, one["revision"], route=second_path), "Repeat rating from another trip") == one
    two = checked(rate(garden, 5, one["revision"]), "Record second nature rating")
    assert learned(two)["feedback_count"] == 2 and learned(two)["weight"] == 2
    adapted = rank()
    assert adapted["learned_personalization_applied"] and first(adapted) == park
    assert adapted["results"][0]["matched_interests"][0]["preference_origin"] == "learned"
    effective = next(item for item in adapted["preferences"]["interests"] if item["interest"] == "nature")
    assert effective["supporting_feedback_count"] == 2 and effective["confidence"] == pytest.approx(1.5 / 3.5)
    assert first(rank(excluded_categories=["nature"])) == cafe

    config = Settings(supabase_url=str(live.supabase.base_url).rstrip("/"),
                      supabase_publishable_key=SecretStr(live.supabase.headers["apikey"]),
                      supabase_server_secret=SecretStr(live.server_secret), pois_path=dataset,
                      geonames_path=fixture_settings.geonames_path, poi_registry_path=registry)
    assert call(create_app(config), "GET", "/memory", owner.token).json() == two
    read_only_app = create_app(replace(config, supabase_server_secret=None))
    assert first(checked(call(read_only_app, "POST", second_path + "/recommendations", owner.token, json=SEARCH),
                         "Read learned ranking without writer credential")) == park
    local_admin(f"""
        INSERT INTO public.trip_destinations
            (trip_id, destination_name, country_code, latitude, longitude, timezone, destination_order, resolution_status)
        VALUES ({literal(second_trip_id)}, 'Memory Fixture Paris', 'FR', 48.85, 2.35, 'Europe/Paris', 1, 'resolved');
    """)
    try:
        provider = Script(
            action(RECOMMENDATION_TOOL, recommend_args(limit=3)),
            action(RECOMMENDATION_TOOL, recommend_args(limit=3, temporary_interests=[interest("nature", "dislike")])),
            action(WEATHER_TOOL, weather_args(relative_day="today")),
            action(KNOWLEDGE_TOOL, profile("attraction", "Memory fixture Garden")),
        )
        sent = []

        def weather_upstream(request):
            sent.append(request)
            assert request.url.params["timezone"] == "Europe/Paris"
            assert request.url.params["latitude"] == "48.85" and "authorization" not in request.headers
            return httpx.Response(200, json=daily_payload(datetime.now(ZoneInfo("Europe/Paris")).date()))

        chat_app = create_app(config, agent_provider=provider,
                              weather_provider=OpenMeteoProvider(transport=httpx.MockTransport(weather_upstream)))
        chat = second_path + "/agents/chat"
        normal = checked(call(chat_app, "POST", chat, owner.token, json={"message": "Suggest places for me."}), "Agent adapts")
        temporary = checked(call(chat_app, "POST", chat, owner.token, json={"message": "No nature boost this time."}),
                            "Agent handles a temporary interest")
        assert first(normal["evidence"][0]["ranking"]) == park and normal["trace"]["model_calls"] == 1
        ranking = temporary["evidence"][0]["ranking"]
        assert not ranking["learned_personalization_applied"] and first(ranking) == cafe
        assert next(item for item in ranking["preferences"]["interests"] if item["interest"] == "nature")["origin"] == "temporary"
        weather = checked(call(chat_app, "POST", chat, owner.token, json={"message": "מה התחזית להיום?"}),
                          "Weather with authenticated destination")
        knowledge = checked(call(chat_app, "POST", chat, owner.token,
                                 json={"message": "Что это за достопримечательность и как она обозначена в каталоге: Memory fixture Garden?"}),
                             "Read sourced attraction identity through chat")
        assert weather["language"] == "he" and weather["trace"]["model_calls"] == 1
        assert weather["evidence"][0]["days"][0]["weather_code"] == 61 and len(sent) == 1
        assert knowledge["language"] == "ru" and knowledge["trace"]["model_calls"] == 1
        assert knowledge["evidence"][0]["entity"]["source"]["catalog_id"] == garden
        assert call(chat_app, "POST", chat, other.token, json={"message": "Weather today?"}).status_code == 404
        assert len(sent) == 1 and len(provider.requests) == 4
        assert len(provider.requests[0].tools) == 7 and "Memory fixture Garden" not in repr(provider.requests[0].trip_summary)
    finally:
        local_admin(f"DELETE FROM public.trip_destinations WHERE trip_id={literal(second_trip_id)} "
                    "AND destination_name='Memory Fixture Paris';")

    assert read("/preferences") == explicit and read(path + "/preferences") == trip_prefs
    assert read("/memory", other.bearer())["feedback"] == []
    direct = live.supabase.post("/rest/v1/rpc/update_personalized_memory", headers=other.bearer(), json={
        "p_user_id": owner.id, "p_revision": two["revision"], "p_action": "reset", "p_data": {},
    })
    assert direct.status_code in {401, 403, 404} and read() == two
    local_admin("SET ROLE authenticated; SELECT * FROM travelmind_internal.poi_preference_feedback;",
                expected_error="42501")

    checked(api.patch("/preferences", headers=headers, json={"interests": {"nature": 0}}), "Set explicit zero")
    overridden = rank()
    assert first(overridden) == cafe and not overridden["learned_personalization_applied"]
    assert next(item for item in overridden["preferences"]["interests"] if item["interest"] == "nature")["origin"] == "global"
    checked(api.patch("/preferences", headers=headers, json={"unset_interests": ["nature"]}), "Clear explicit override")
    disabled = checked(api.put("/memory/settings", headers=headers, json={"revision": two["revision"], "enabled": False}),
                       "Disable learning")
    assert len(disabled["feedback"]) == 2 and first(rank()) == cafe
    enabled = checked(api.put("/memory/settings", headers=headers, json={"revision": disabled["revision"], "enabled": True}),
                      "Re-enable learning")
    assert first(rank()) == park
    corrected = checked(rate(park, 1, enabled["revision"]), "Correct the original park rating")
    assert learned(corrected)["weight"] == 0 and len(corrected["feedback"]) == 2 and first(rank()) == cafe

    # A later canonical merge coalesces two prior ratings before learning.
    from_id, to_id = [item["poi_id"] for item in corrected["feedback"]]
    names = [f"{live.marker} Memory redirect {index}" for index in (0, 1)]
    local_admin(f"""
        BEGIN;
        INSERT INTO public.poi_catalog (id, name, latitude, longitude, origin)
        VALUES ({literal(from_id)}, {literal(names[0])}, 48.85, 2.35, 'local'),
               ({literal(to_id)}, {literal(names[1])}, 48.85, 2.35, 'local');
        INSERT INTO public.poi_identity_redirects (from_poi_id, to_poi_id, decision_ref, reason)
        VALUES ({literal(from_id)}, {literal(to_id)}, {literal(live.marker)}, 'Synthetic memory identity merge');
        COMMIT;
    """)
    try:
        merged = read()
        assert len(merged["feedback"]) == 1 and learned(merged)["feedback_count"] == 1
        assert merged["feedback"][0]["poi_id"] == to_id and merged["feedback"][0]["rating"] == 1
        reset = checked(api.post("/memory/reset", headers=headers, json={"revision": merged["revision"]}), "Reset all feedback")
        assert reset["feedback"] == reset["learned_interests"] == [] and reset["enabled"]
        assert rate(park, 5, merged["revision"]).status_code == 409
    finally:
        local_admin(f"""
            DELETE FROM public.poi_identity_redirects WHERE from_poi_id={literal(from_id)}
                AND decision_ref={literal(live.marker)};
            DELETE FROM public.poi_catalog WHERE (id, name) IN (
                ({literal(from_id)}, {literal(names[0])}), ({literal(to_id)}, {literal(names[1])})
            );
        """)

    with ThreadPoolExecutor(max_workers=2) as workers:
        futures = [workers.submit(rate, poi_id, 5, reset["revision"]) for poi_id in (park, garden)]
        assert sorted(item.result().status_code for item in futures) == [200, 409]
    assert len(read()["feedback"]) == 1 and first(rank()) == cafe
    assert read(path + "/itinerary/versions")["results"] == []
    assert read(second_path + "/itinerary/versions")["results"] == []
    assert not registry.exists()
