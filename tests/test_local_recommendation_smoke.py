"""Real-catalog HTTP smoke checks against the existing local Supabase stack."""

import os

import pytest

from test_local_supabase_trips import live, live_backend_env, status_is

pytestmark = pytest.mark.skipif(
    os.environ.get("TRAVELMIND_RUN_SUPABASE_INTEGRATION") != "1",
    reason="Set TRAVELMIND_RUN_SUPABASE_INTEGRATION=1 to use the existing local Supabase stack.",
)


def test_live_real_catalog_recommendations(live):
    headers = live.users[0].bearer()
    trip = live.backend.post("/trips", headers=headers, json={"title": f"TM2A {live.marker} 6.3B real catalog"})
    status_is(trip, 201, "Create an owned smoke-test trip")
    path = f"/trips/{trip.json()['id']}/recommendations"
    cases = (
        ("3169070", "history_culture", "Colosseum", "wv:wv_0231741"),
        ("1609350", "museums_art", "The Queen's Gallery", "wv:wv_0019108"),
        ("2988507", "museums_art", "Musée national du Moyen Âge", "wv:wv_0206834"),
        ("5856195", "beaches", "Kahanamoku Beach", "wv:wv_0113658"),
        ("5416005", "adventure", "Lost Paddle Rafting", "wv:wv_0042783"),
    )
    for geonameid, interest, name, catalog_id in cases:
        patch = {"interests": {interest: 5}, "unset_interests": sorted({item[1] for item in cases} - {interest})}
        status_is(live.backend.patch("/preferences", headers=headers, json=patch), 200, "Set real smoke-test interest")
        request = {"geonameid": geonameid, "radius_km": 8, "limit": 3}
        response = live.backend.post(path, headers=headers, json=request)
        status_is(response, 200, "Rank the real catalog")
        batch = response.json()
        assert batch["enrichment_available"] and batch["enrichment_status"] == "matched"
        assert batch["destination"]["geonameid"] == geonameid and batch["destination_scope"] == "request"
        assert batch["personalization_applied"] and batch["interest_coverage"][interest] > 0
        assert 3 == batch["result_count"] <= batch["candidate_count"] <= 1000
        assert len({item["poi_id"] for item in batch["results"]}) == 3
        assert all(item["distance_km"] <= 8 and item["category"] not in {"accommodation", "support"}
                   for item in batch["results"])
        top = batch["results"][0]
        assert (top["poi_id"], top["name"]) == (catalog_id, name)
        assert top["matched_interests"][0]["evidence"]["field"] == "section_title"
        if geonameid == "3169070":
            assert batch["retrieval"]["reserved_count"] == batch["interest_coverage"][interest] == 8
            distance = live.backend.post(path, headers=headers, json=request | {"method": "distance"})
            status_is(distance, 200, "Rank real Rome candidates by distance")
            by_distance = distance.json()
            assert by_distance["retrieval"]["reserved_count"] == 0
            assert by_distance["results"][0]["poi_id"] != catalog_id
        print(f"{geonameid}: {name} | {catalog_id} | {batch['candidate_count']} candidates | "
              f"{batch['interest_coverage'][interest]} supported | {batch['retrieval']['reserved_count']} reserved | "
              f"{top['distance_km']:.4f} km | {top['final_score']:.4f}")
