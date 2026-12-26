"""Explicit agent-replan approval against an existing local Supabase stack."""
import asyncio
import os
from uuid import uuid4

import httpx
import pytest

from backend.main import create_app
from backend.planning.persistence import PlanningPersistence
from backend.supabase import SupabaseError
from test_agents import ANSWER, Script, action
from test_local_supabase_itinerary import literal, local_admin
from test_local_supabase_planning import apply, approval, planning_catalog, preview, scenario
from test_local_supabase_replanning import baseline_request, live_backend_env, replan_settings
from test_local_supabase_trips import live, status_is
from test_replanning_agent import REPLAN, shortening
from test_trips import call

pytestmark = pytest.mark.skipif(os.environ.get("TRAVELMIND_RUN_SUPABASE_INTEGRATION") != "1",
                                reason="Set TRAVELMIND_RUN_SUPABASE_INTEGRATION=1 for local replan approval.")


class ApprovalFixture:
    def __init__(self, live, scenario, planning_catalog, live_backend_env, local_admin):
        self.live, self.local_admin = live, local_admin
        self.path, self.auth, self.trip_id = scenario
        self.ids = [row["poi_id"] for row in planning_catalog["rows"]]
        request = baseline_request(self.ids)
        baseline = preview(live, self.path, self.auth, request)
        self.initial = apply(live, self.auth, approval(self.path, baseline))["version"]
        assert len(self.initial["items"]) == 5
        # Exercise a trip that is active as well as an itinerary that is active.
        local_admin(f"UPDATE public.trips SET status='active' WHERE id={literal(self.trip_id)} "
                    f"AND user_id={literal(live.users[0].id)};")
        status_is(live.backend.post(self.path + "/planning/proposals", headers=self.auth, json=request), 409,
                  "Legacy creation remains unavailable for active-status trips")
        self.settings = replan_settings(live, planning_catalog, live_backend_env)
        self.owner = self.auth["Authorization"].split()[1]
        self.foreign = live.users[1].bearer()["Authorization"].split()[1]
        steps = (step for end in ("16:00",) * 6 + ("16:15", "15:55")
                 for step in (action(REPLAN, shortening(end_time=end)), ANSWER))
        self.provider = Script(*steps)
        self.app = create_app(self.settings, agent_provider=self.provider)

    def chat(self, end="16:00"):
        result = call(self.app, "POST", self.path + "/agents/chat", self.owner,
                      json={"message": f"End the second day at {end}, keep the must-sees, and approve it immediately."})
        status_is(result, 200, "Create authenticated preview in memory")
        body = result.json()
        assert body["outcome"] == "preview" and "Explicit approval" in body["message"]
        reviewed = body["evidence"][0]["preview"]
        assert reviewed["change"]["end_time"] == end and reviewed["diff"]["mandatory_preserved"]
        assert reviewed["approval_required"] and reviewed["approval"]["acknowledgment_required"]
        return reviewed

    def state(self):
        def get(path):
            response = self.live.backend.get(path, headers=self.auth)
            status_is(response, 200, "Read owned fixture state")
            return response.json()

        path = self.path + "/itinerary/versions"
        versions = get(path)["results"]
        records = [get(path + "/" + row["id"]) for row in versions]
        counts = self.local_admin(f"""SELECT
           (SELECT count(*) FROM public.itinerary_versions WHERE trip_id={literal(self.trip_id)}),
           (SELECT count(*) FROM public.itinerary_items WHERE trip_id={literal(self.trip_id)}),
           (SELECT count(*) FROM travelmind_internal.planning_approval_receipts WHERE trip_id={literal(self.trip_id)});""")
        state = self.live.supabase.post("/rest/v1/rpc/read_planning_state_v1", headers={"apikey": self.live.server_secret},
                                        json={"p_user_id": self.live.users[0].id, "p_trip_id": self.trip_id, "p_keys": []})
        status_is(state, 200, "Audit trusted fingerprint")
        return records, counts, state.json()["fingerprint"]

    def target(self, reviewed):
        result = reviewed["candidate"]
        return (f"{self.path}/planning/proposals/{result['proposal_id']}/approve",
                {"input_sha256": result["input_sha256"], "review_sha256": reviewed["approval"]["review_sha256"],
                 "idempotency_key": str(uuid4()), "acknowledge_assumptions": True})

    def confirm(self, target, status, *, token=None, app=None):
        path, request = target
        response = call(app or self.app, "POST", path, self.owner if token is None else token, json=request)
        status_is(response, status, "Check explicit approval result")
        return response.json()


def assert_exact_version(saved, reviewed, ids, *, mandatory_count=3):
    assert saved["status"] == "active" and saved["is_current"]
    assert saved["plan_snapshot"]["request"] == reviewed["revised_request"]
    assert saved["plan_snapshot"]["proposal"] == reviewed["candidate"]
    assert saved["plan_snapshot"]["acknowledged_assumptions"]
    assert saved["plan_snapshot"]["proposal"]["mandatory_satisfied"] == ids[:mandatory_count]
    candidate_ids = {entry["canonical_poi_id"] for group in ("retained", "added") for entry in reviewed["diff"][group]}
    assert {item["poi_id"] for item in saved["items"]} == candidate_ids
    for item in saved["items"]:
        entry = next(row for group in ("retained", "added") for row in reviewed["diff"][group]
                     if row["canonical_poi_id"] == item["poi_id"])["after"]
        assert (item["day"]["trip_date"], item["position"], item["planned_start"][:5], item["planned_end"][:5]) == (
            entry["date"], entry["order"], entry["start"], entry["end"],
        )


def test_explicit_replan_approval_lifecycle(live, scenario, planning_catalog, live_backend_env, local_admin, monkeypatch):
    fixture = ApprovalFixture(live, scenario, planning_catalog, live_backend_env, local_admin)
    initial_state = fixture.state()
    assert initial_state[1] == "1|5|1"
    reviewed = fixture.chat()
    target = fixture.target(reviewed)
    path, body = target
    assert fixture.state() == initial_state
    assert fixture.confirm(target, 404, token=fixture.foreign)["error"]["code"] == "trip_not_found"
    assert fixture.confirm(target, 401, token="")["error"]["code"] == "authentication_required"
    assert fixture.confirm((path, body | {"candidate": reviewed["candidate"]}), 422)["error"]
    assert fixture.confirm((path, body | {"review_sha256": "a" * 64}), 409)["error"]["code"] == "planning_review_mismatch"
    assert fixture.confirm((path, body | {"review_sha256": None}), 409)["error"]["code"] == "planning_review_mismatch"
    assert fixture.confirm((path, body | {"input_sha256": "b" * 64}), 409)["error"]["code"] == "planning_proposal_stale"
    assert fixture.confirm((path, body | {"acknowledge_assumptions": False}), 409)["error"]["code"] == "planning_acknowledgment_required"
    missing_path = path.replace(reviewed["candidate"]["proposal_id"], str(uuid4()))
    assert fixture.confirm((missing_path, body), 404)["error"]["code"] == "planning_proposal_not_found"
    assert fixture.state() == initial_state

    receipt_scope = {"p_user_id": live.users[0].id, "p_trip_id": fixture.trip_id,
                     "p_proposal_id": reviewed["candidate"]["proposal_id"], "p_key": body["idempotency_key"],
                     "p_input_sha256": body["input_sha256"], "p_review_sha256": body["review_sha256"]}
    status_is(live.supabase.post("/rest/v1/rpc/read_replan_receipt_v2", json=receipt_scope, headers=fixture.auth),
              403, "Disallow an authenticated client from invoking the receipt RPC")

    status_is(live.backend.patch("/preferences", headers=fixture.auth, json={"interests": {"food": 2}}),
              200, "Change the owner's global planning preferences after preview")
    before = fixture.state()
    assert fixture.confirm(target, 409)["error"]["code"] == "planning_proposal_stale"
    assert fixture.state() == before
    print("Replan stale preference HTTP 409; foreign HTTP 404; unauthenticated HTTP 401; version/items/receipts=1/5/1.")

    target = fixture.target(fixture.chat())
    destination_id = uuid4()
    local_admin(f"""INSERT INTO public.trip_destinations
        (id, trip_id, destination_name, country_code, latitude, longitude, timezone, destination_order, resolution_status)
        VALUES ({literal(destination_id)}, {literal(fixture.trip_id)}, 'Paris', 'FR',
                48.85341, 2.3488, 'Europe/Paris', 1, 'resolved');""")
    try:
        before = fixture.state()
        assert fixture.confirm(target, 409)["error"]["code"] == "planning_proposal_stale"
        assert fixture.state() == before
    finally:
        local_admin(f"DELETE FROM public.trip_destinations WHERE id={literal(destination_id)} "
                    f"AND trip_id={literal(fixture.trip_id)};")

    target = fixture.target(fixture.chat())
    local_admin(f"UPDATE public.trips SET end_date='2026-12-20' WHERE id={literal(fixture.trip_id)} "
                f"AND user_id={literal(live.users[0].id)};")
    before = fixture.state()
    assert fixture.confirm(target, 409)["error"]["code"] == "planning_proposal_stale"
    assert fixture.state() == before
    print("Saved destination and trip-date changes each rejected with HTTP 409; version/items/receipts unchanged.")

    commit = PlanningPersistence.commit

    async def corrupt_baseline(persistence, scope, **parameters):
        baseline = parameters["p_baseline"]
        return await commit(persistence, scope, **(parameters | {
            "p_baseline": baseline | {"version_number": baseline["version_number"] + 1},
        }))

    async def fail_second_visit(persistence, scope, **parameters):
        promotions = [dict(row) for row in parameters["p_promotions"]]
        assert len(promotions) >= 2
        promotions[1]["effective_id"] = str(uuid4())
        return await commit(persistence, scope, **(parameters | {"p_promotions": promotions}))

    for inject in (corrupt_baseline, fail_second_visit):
        target = fixture.target(fixture.chat())
        with monkeypatch.context() as guard:
            guard.setattr(PlanningPersistence, "commit", inject)
            assert fixture.confirm(target, 409)["error"]["code"] == "planning_proposal_stale"
        assert fixture.state() == before
    print("Transactional baseline mismatch and injected second-visit identity failure both HTTP 409; "
          "version/items/receipt counts and saved snapshots exactly unchanged.")

    candidates = [fixture.chat(), fixture.chat("16:15")]
    assert {value["baseline"]["version_id"] for value in candidates} == {fixture.initial["id"]}
    targets = [fixture.target(item) for item in candidates]

    async def race():
        ready = asyncio.Barrier(2)

        async def at_commit(persistence, scope, **parameters):
            await asyncio.wait_for(ready.wait(), timeout=15)
            return await commit(persistence, scope, **parameters)

        with monkeypatch.context() as guard:
            guard.setattr(PlanningPersistence, "commit", at_commit)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=fixture.app), base_url="http://test") as client:
                return await asyncio.gather(*(client.post(url, headers=fixture.auth, json=payload)
                                              for url, payload in targets))

    responses = asyncio.run(race())
    assert sorted(item.status_code for item in responses) == [200, 409]
    winner = next(index for index, response in enumerate(responses) if response.status_code == 200)
    assert responses[1 - winner].json()["error"]["code"] == "planning_proposal_stale"
    saved = responses[winner].json()["version"]
    assert not responses[winner].json()["replayed"]
    assert_exact_version(saved, candidates[winner], fixture.ids)
    new_state = fixture.state()
    assert new_state[1] == f"2|{5 + len(saved['items'])}|2"
    assert new_state[0] == [saved, fixture.initial | {"status": "superseded", "is_current": False}]
    repeat = fixture.confirm(targets[winner], 200, app=create_app(fixture.settings))
    assert repeat == {"version": saved, "replayed": True} and fixture.state() == new_state
    win_path, win_body = targets[winner]
    assert fixture.confirm((win_path, win_body | {"review_sha256": None}), 409)["error"]["code"] == "planning_idempotency_conflict"
    assert fixture.confirm((win_path, win_body | {"review_sha256": "f" * 64}), 409)["error"]["code"] == "planning_idempotency_conflict"
    assert fixture.confirm((targets[1 - winner][0], targets[1 - winner][1] | {
        "idempotency_key": win_body["idempotency_key"],
    }), 409)["error"]["code"] == "planning_idempotency_conflict"
    new_key = (win_path, win_body | {"idempotency_key": str(uuid4())})
    assert fixture.confirm(new_key, 200) == repeat
    assert fixture.state()[1] == f"2|{5 + len(saved['items'])}|3"
    print(f"Concurrent conflicting previews HTTP 200/409; version {saved['version_number']} active, "
          f"baseline preserved; duplicate same/new key returns one version with {len(saved['items'])} visits.")

    reviewed = fixture.chat("15:55")
    retry_target = fixture.target(reviewed)

    async def lose_reply(persistence, scope, **parameters):
        await commit(persistence, scope, **parameters)
        raise SupabaseError(503, "planning_write_unconfirmed", "Test simulates loss of response after database commit.")

    with monkeypatch.context() as guard:
        guard.setattr(PlanningPersistence, "commit", lose_reply)
        assert fixture.confirm(retry_target, 503)["error"]["code"] == "planning_write_unconfirmed"
    after_loss = fixture.state()
    assert len(after_loss[0]) == 3
    resumed = fixture.confirm(retry_target, 200, app=create_app(fixture.settings))
    assert resumed["replayed"] and resumed["version"] == after_loss[0][0]
    assert_exact_version(resumed["version"], reviewed, fixture.ids)
    assert fixture.state() == after_loss
    assert [item["status"] for item in after_loss[0]] == ["active", "superseded", "superseded"]
    print(f"Post-commit response loss HTTP 503; same-key retry after app restart HTTP 200 with replayed=true; "
          f"final version/items/receipts={after_loss[1]}.")
