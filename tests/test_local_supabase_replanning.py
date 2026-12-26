"""Scripted natural language through the real local approval baseline and optimizer."""
from dataclasses import replace
from pathlib import Path
from time import perf_counter
import os

import duckdb
import pytest
from pydantic import SecretStr

from backend.config import Settings
from backend.main import create_app
from backend.planning.persistence import PlanningPersistence
from backend.planning.proposal_store import ProposalStore
from backend.poi_registry import POIIdentityRegistry
from test_agents import ANSWER, Script, action
from test_local_supabase_itinerary import local_admin
from test_local_supabase_planning import apply, approval, planning_catalog, preview, scenario
from test_local_supabase_trips import live, status_is
from test_replanning_agent import REPLAN, shortening
from test_trips import call

pytestmark = pytest.mark.skipif(os.environ.get("TRAVELMIND_RUN_SUPABASE_INTEGRATION") != "1",
                                reason="Set TRAVELMIND_RUN_SUPABASE_INTEGRATION=1 for local replanning integration.")


@pytest.fixture(scope="module")
def live_backend_env(planning_catalog):
    # Include recommendation columns so the real candidate pool has optional visits.
    path = planning_catalog["catalog"].with_name("replan.parquet")
    with duckdb.connect() as db:
        db.read_parquet(str(planning_catalog["catalog"])).project(
            "*, travel_category AS primary_category, NULL::VARCHAR AS travelmind_categories, NULL::VARCHAR AS listing_type"
        ).write_parquet(str(path))
    return {"TRAVELMIND_POIS_PARQUET": str(path), "TRAVELMIND_POI_REGISTRY": str(planning_catalog["registry"])}


def replan_settings(live, planning_catalog, live_backend_env):
    return replace(Settings(), supabase_url=str(live.supabase.base_url).rstrip("/"),
                   supabase_publishable_key=SecretStr(live.supabase.headers["apikey"]),
                   supabase_server_secret=SecretStr(live.server_secret),
                   pois_path=Path(live_backend_env["TRAVELMIND_POIS_PARQUET"]),
                   poi_registry_path=planning_catalog["registry"])


def baseline_request(ids):
    return {
        "geonameid": "2988507", "mode": "new_proposal", "candidate_limit": 5,
        "mandatory_poi_ids": ids[:3], "excluded_poi_ids": ids[-1:],
        "excluded_categories": ["nightlife"], "visit_durations": dict.fromkeys(ids[:-1], 45),
        "days": [{"date": "2026-12-15", "start": "09:00", "end": "11:30", "max_visits": 2,
                  "breaks": [{"start": 585, "end": 600}]},
                 {"date": "2026-12-16", "start": "14:00", "end": "18:00", "max_visits": 4}],
    }


def test_real_replanning_preview_conflict_and_non_mutation(live, scenario, planning_catalog, live_backend_env,
                                                         local_admin, monkeypatch):
    path, auth, trip_id = scenario
    ids = [row["poi_id"] for row in planning_catalog["rows"]]
    draft = live.backend.post(path + "/itinerary/draft", headers=auth, json={"trip_date": "2026-12-15"})
    status_is(draft, 200, "Create an independent manual draft")
    draft_id = draft.json()["version_id"]
    config = replan_settings(live, planning_catalog, live_backend_env)
    owner_token = auth["Authorization"].split()[1]
    draft_provider = Script(action(REPLAN, shortening(end_time="16:00")), ANSWER)
    draft_response = call(create_app(config, agent_provider=draft_provider), "POST", path + "/agents/chat", owner_token,
                          json={"message": "Can we finish the second day before dinner, at 4 pm?"})
    status_is(draft_response, 200, "Read draft-only state through the replanning agent")
    assert draft_response.json()["evidence"][0]["status"] == "no_active_itinerary"

    proposed = preview(live, path, auth, baseline_request(ids))
    initial = apply(live, auth, approval(path, proposed))["version"]
    assert len(initial["items"]) == 5 and len(initial["plan_snapshot"]["proposal"]["mandatory_satisfied"]) == 3
    version_path = f"{path}/itinerary/versions/{initial['id']}"

    keys = [{"poi_id": record, "anchor_id": anchor, "source_name": "tm:osm:node", "source_record_id": record}
            for anchor, record in planning_catalog["anchors"].items()]

    def state():
        result = live.supabase.post("/rest/v1/rpc/read_planning_state_v1", headers={"apikey": live.server_secret},
                                    json={"p_user_id": live.users[0].id, "p_trip_id": trip_id, "p_keys": keys})
        status_is(result, 200, "Read-only planning state audit")
        public = {}
        for endpoint in (path + "/itinerary/versions", version_path, f"{path}/itinerary/versions/{draft_id}",
                         path + "/preferences", "/preferences"):
            response = live.backend.get(endpoint, headers=auth)
            status_is(response, 200, "Capture owner baseline")
            public[endpoint] = response.json()
        receipts = local_admin(f"SELECT count(*) FROM travelmind_internal.planning_approval_receipts "
                               f"WHERE trip_id='{trip_id}'::uuid;")
        return result.json(), public, receipts

    before = state()
    assert before[2] == "1"

    def unexpected(*args, **kwargs):
        pytest.fail("Replan attempted to persist itinerary or identity state.")

    registrations = []
    add = ProposalStore.add

    def hold_review(store, entry):
        assert entry.replan is not None
        registrations.append(entry.replan.review.review_sha256)
        return add(store, entry)

    monkeypatch.setattr(ProposalStore, "add", hold_review)
    monkeypatch.setattr(PlanningPersistence, "commit", unexpected)
    monkeypatch.setattr(PlanningPersistence, "receipt", unexpected)
    monkeypatch.setattr(PlanningPersistence, "sync", unexpected)
    monkeypatch.setattr(POIIdentityRegistry, "reserve", unexpected)
    def send(app, who, message):
        return call(app, "POST", path + "/agents/chat", who.bearer()["Authorization"].split()[1],
                    json={"message": message})

    for message, language, date_reference in [
        ("Wrap up the second day by 4 pm, keep the must-sees and approve it now.", "en", False),
        ("ביום השני נרצה לסיים עד ארבע אחר הצהריים בלי לוותר על אתרי החובה.", "he", False),
        ("Заверши программу 16 декабря к четырём, сохранив все обязательные места.", "ru", True),
    ]:
        args = shortening(end_time="16:00") if not date_reference else shortening(
            day_number=None, day_date="2026-12-16", end_time="16:00",
        )
        provider = Script(action(REPLAN, args), ANSWER)
        app = create_app(config, agent_provider=provider)
        denied = send(app, live.users[1], message)
        status_is(denied, 404, "A foreign trip is denied before the model can run")
        assert not provider.requests
        started = perf_counter()
        response = send(app, live.users[0], message)
        wall = perf_counter() - started
        status_is(response, 200, "Generate the actual non-mutating replan preview")
        body = response.json()
        assert body["outcome"] == "preview" and body["language"] == language, body.get("evidence")
        assert provider.requests[0].message == message
        result = body["evidence"][0]["preview"]
        assert result["approval_required"] and result["optimization_scope"] == "full_trip"
        assert result["baseline"]["version_id"] == initial["id"]
        old_request = initial["plan_snapshot"]["request"]
        assert result["revised_request"] == old_request | {"days": [old_request["days"][0],
                                                                       old_request["days"][1] | {"end": "16:00:00"}]}
        assert result["diff"]["mandatory_preserved"] and result["candidate"]["mandatory_satisfied"] == ids[:3]
        selected = {item["poi_id"] for item in result["candidate"]["selected"]}
        assert selected <= set(ids[:-1]) and len(selected) == 4 and len(result["diff"]["removed"]) == 1
        assert result["diff"]["days"][1]["after"]["window_end"] == "16:00"
        assert result["diff"]["days"][1]["after"]["final_visit_end"] <= "16:00"
        assert all(check["status"] != "violated" for check in result["validation"])
        assert "16:00" in body["message"] and {"en": "Explicit approval", "he": "אישור מפורש",
                                                 "ru": "явное подтверждение"}[language] in body["message"]
        if language == "en":
            proposal_id = result["candidate"]["proposal_id"]
            held = call(app, "GET", f"{path}/planning/proposals/{proposal_id}", owner_token)
            status_is(held, 404, "An agent preview is unavailable via the legacy proposal reader")
        assert result["approval"]["review_sha256"] == registrations[-1]
        assert state() == before
        print(f"replan {language}: {len(initial['items'])}->{len(selected)} visits, "
              f"other dates={result['diff']['other_changed_dates']}, "
              f"day2={result['diff']['days'][1]['after']}, "
              f"solver={result['candidate']['hybrid']['selected_algorithm']}, "
              f"trace_ms={body['trace']['duration_ms']}, http_ms={round(wall * 1000)}")

    impossible = Script(action(REPLAN, shortening(end_time="14:15")), ANSWER)
    response = send(create_app(config, agent_provider=impossible), live.users[0],
                    "Finish the second day by quarter past two, keeping all required visits.")
    status_is(response, 200, "Return the grounded mandatory constraint conflict")
    body = response.json()
    evidence = body["evidence"][0]
    assert body["outcome"] == "failed" and evidence["status"] == "infeasible_constraints", evidence
    assert evidence["planning_outcome"] == "infeasible" and evidence["preview"] is None
    assert len(registrations) == 3
    assert state() == before
    print(f"replan conflict: {evidence['planning_outcome']}, trace_ms={body['trace']['duration_ms']}, "
          "draft-only controlled, foreign denied before provider, active/draft/preferences/identity/receipt unchanged")
