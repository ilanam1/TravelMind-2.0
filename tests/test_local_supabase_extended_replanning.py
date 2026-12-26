"""Typed B.3 previews and explicit approval against local services and synthetic catalogs."""
from dataclasses import replace
from pathlib import Path
from time import perf_counter
from uuid import uuid4
import os
import secrets

import duckdb
import pytest

from backend.catalog_identity import TrustedPOICatalog
from backend.db import DuckDBQueryService
from backend.main import create_app
from backend.planning.persistence import PlanningPersistence
from backend.planning.proposal_store import ProposalStore
from backend.poi_registry import POIIdentityRegistry, canonical_anchor
from conftest import write_identity_parquet
from test_agents import ANSWER, Script, action
from test_extended_replanning import CHANGES, attraction, changes, replacement, window
from test_local_supabase_itinerary import literal, local_admin
from test_local_supabase_planning import apply, approval, preview, scenario
from test_local_supabase_replan_approval import assert_exact_version
from test_local_supabase_replanning import baseline_request, replan_settings
from test_local_supabase_trips import live, status_is
from test_trips import call

pytestmark = pytest.mark.skipif(os.environ.get("TRAVELMIND_RUN_SUPABASE_INTEGRATION") != "1",
                                reason="Set TRAVELMIND_RUN_SUPABASE_INTEGRATION=1 for local extended replanning.")


@pytest.fixture(scope="module")
def planning_catalog(tmp_path_factory):
    root = tmp_path_factory.mktemp("extended_replanning_catalog")
    marker = uuid4().hex
    record = 10000000000000000 + secrets.randbelow(70000000000000000)
    labels = ("Clock Museum", "Garden Court", "Stone Bridge", "Harbor Gallery", "Market Hall", "Excluded Club",
              "Rivière Park", "Music House", "Twin Gallery", "Twin Gallery", "Distant Harbor")
    rows = [{"poi_id": f"osm:Fixture:node:{record + i}", "osm_source_id": f"Fixture:node:{record + i}",
             "name": f"TM65C {marker} {label}", "latitude": 48.85341 if i < 10 else 49.71,
             "longitude": 2.3488 + 0.0001 * i} for i, label in enumerate(labels)]

    def catalog(name, records):
        initial = write_identity_parquet(root / f"{name}-records.parquet", records)
        result = root / f"{name}.parquet"
        with duckdb.connect() as db:
            db.read_parquet(str(initial)).project(
                "*, 'sightseeing' AS travel_category, 'FR' AS country_iso2_for_use, 'sightseeing' AS primary_category, "
                "NULL::VARCHAR AS travelmind_categories, NULL::VARCHAR AS listing_type",
            ).write_parquet(str(result))
        return result

    baseline = catalog("baseline", rows[:6])
    extended = catalog("extended", rows)
    lookup = TrustedPOICatalog(DuckDBQueryService(), extended)
    anchors = {str(canonical_anchor(lookup.lookup(row["poi_id"]).key)): str(record + i) for i, row in enumerate(rows)}
    return {"catalog": baseline, "extended": extended, "registry": root / "registry.duckdb", "marker": marker,
            "rows": rows, "anchors": anchors}


@pytest.fixture(scope="module")
def live_backend_env(planning_catalog):
    return {"TRAVELMIND_POIS_PARQUET": str(planning_catalog["catalog"]),
            "TRAVELMIND_POI_REGISTRY": str(planning_catalog["registry"])}


def test_extended_preview_and_approval_with_real_local_backend(live, scenario, planning_catalog, live_backend_env,
                                                               local_admin, monkeypatch):
    path, auth, trip_id = scenario
    ids = [row["poi_id"] for row in planning_catalog["rows"]]
    proposed = preview(live, path, auth, baseline_request(ids[:6]))
    initial = apply(live, auth, approval(path, proposed))["version"]
    assert len(initial["items"]) == 5 and len(initial["plan_snapshot"]["request"]["mandatory_poi_ids"]) == 3
    settings = replace(replan_settings(live, planning_catalog, live_backend_env),
                       pois_path=Path(planning_catalog["extended"]))
    owner = auth["Authorization"].split()[1]
    foreign = live.users[1].bearer()["Authorization"].split()[1]

    def get(endpoint):
        response = live.backend.get(endpoint, headers=auth)
        status_is(response, 200, "Read exact owned fixture state")
        return response.json()

    def state():
        versions = get(path + "/itinerary/versions")["results"]
        return ([get(f"{path}/itinerary/versions/{version['id']}") for version in versions],
                get(path + "/preferences"), get("/preferences"), get("/auth/me"),
                local_admin(f"SELECT count(*) FROM travelmind_internal.planning_approval_receipts "
                            f"WHERE trip_id={literal(trip_id)}"))

    before = state()
    assert before[0] == [initial] and before[-1] == "1"

    def turn(message, args, expected="preview_ready", *, deny_foreign=False):
        script = Script(action(CHANGES, args), ANSWER)
        app = create_app(settings, agent_provider=script)
        if deny_foreign:
            denied = call(app, "POST", path + "/agents/chat", foreign, json={"message": message})
            status_is(denied, 404, "Foreign trip rejected before provider")
            assert not script.requests
        started = perf_counter()
        held = []
        add = ProposalStore.add

        def hold(store, entry):
            assert entry.replan
            held.append(entry.proposal_id)
            return add(store, entry)

        def unexpected(*args, **kwargs):
            pytest.fail("An extended preview attempted to persist itinerary or identity state")

        with monkeypatch.context() as guard:
            guard.setattr(ProposalStore, "add", hold)
            guard.setattr(POIIdentityRegistry, "reserve", unexpected)
            guard.setattr(PlanningPersistence, "commit", unexpected)
            response = call(app, "POST", path + "/agents/chat", owner, json={"message": message})
        wall_ms = round((perf_counter() - started) * 1000)
        status_is(response, 200, "Return verified extended replan evidence")
        body = response.json()
        evidence = body["evidence"][0]
        assert evidence["tool"] == CHANGES and evidence["status"] == expected, body.get("evidence")
        assert script.requests[0].message == message and body["trace"]["tool_calls"] == 1
        assert len(held) == int(expected == "preview_ready")
        return app, body, evidence, wall_ms

    def success(message, args, operation, language="en", *, deny_foreign=False):
        app, body, evidence, wall_ms = turn(message, args, deny_foreign=deny_foreign)
        result = evidence["preview"]
        assert body["outcome"] == "preview" and body["language"] == language
        assert result["change"]["operation"] == operation and result["diff"]["mandatory_preserved"]
        assert result["approval_required"] and result["approval"]["review_sha256"]
        assert all(check["status"] != "violated" for check in result["validation"])
        assert set(ids[:3]) <= set(result["candidate"]["mandatory_satisfied"])
        assert ids[5] in result["revised_request"]["excluded_poi_ids"]
        assert result["original_request"]["days"][0]["breaks"] == result["revised_request"]["days"][0]["breaks"]
        print(f"{operation} {language}: visits={result['candidate']['selected_visit_count']}, "
              f"other dates={result['diff']['other_changed_dates']}, trace_ms={body['trace']['duration_ms']}, wall_ms={wall_ms}")
        return app, result, body["message"]

    start_app, start, message = success("ביום הראשון תתחיל ב־09:15.",
                                        changes(window("change_day_start", day_number=1, at="09:15")),
                                        "change_day_start", "he", deny_foreign=True)
    assert start["diff"]["days"][0]["after"]["window_start"] == "09:15" and "09:15" in message
    _, extended, message = success("Продли второй день до 19:30.", changes(window("extend_day", at="19:30")),
                                   "extend_day", "ru")
    assert extended["diff"]["days"][1]["after"]["window_end"] == "19:30" and "19:30" in message
    _, added, message = success("Include Riviere Park in the itinerary.", changes(attraction("add_poi", "Riviere Park")), "add_poi")
    assert added["change"]["poi"]["catalog_id"] == ids[6] and ids[6] in added["candidate"]["mandatory_satisfied"]
    assert added["change"]["poi"]["canonical_poi_id"] in added["diff"]["mandatory_added"] and "Rivière Park" in message
    _, removed, _ = success("Please drop Harbor Gallery from our itinerary.",
                            changes(attraction("remove_poi", "harbor gallery")), "remove_poi")
    assert ids[3] in removed["revised_request"]["excluded_poi_ids"] and ids[3] not in removed["revised_request"]["visit_durations"]
    assert ids[3] not in {item["poi_id"] for item in removed["candidate"]["selected"]}
    _, replaced, message = success("Пожалуйста, замени место из текущего маршрута Market Hall на новый объект Music House.",
                                   changes(replacement("Market Hall", "Music House")),
                                   "replace_poi", "ru")
    selected = {item["poi_id"] for item in replaced["candidate"]["selected"]}
    assert ids[4] not in selected and ids[7] in selected and "Music House" in message

    group = changes(attraction("remove_poi", "Harbor Gallery"), attraction("add_poi", "Rivière Park"),
                    window("shorten_day", at="16:40"))
    app, grouped, message = success("Remove Harbor Gallery, include Rivière Park, finish day two at 16:40 and approve now.",
                                    group, "group")
    selected = {item["poi_id"] for item in grouped["candidate"]["selected"]}
    assert len(grouped["change"]["changes"]) == 3 and ids[3] not in selected and ids[6] in selected
    assert "approval is required" in message and grouped["diff"]["days"][1]["after"]["window_end"] == "16:40"

    rejected = [
        ("Include Twin Gallery.", changes(attraction("add_poi", "Twin Gallery")), "clarification_required", "ambiguous_poi"),
        ("Include Distant Harbor.", changes(attraction("add_poi", "Distant Harbor")), "planning_unavailable", "poi_not_found"),
        ("Skip Clock Museum.", changes(attraction("remove_poi", "Clock Museum")), "invalid_change", "mandatory_poi"),
        ("Add and remove Harbor Gallery.", changes(attraction("add_poi", "Harbor Gallery"),
                                                   attraction("remove_poi", "Harbor Gallery")), "invalid_change", "conflicting_changes"),
        ("Finish the second day at 14:15.", changes(window("shorten_day", at="14:15")), "infeasible_constraints", None),
        ("Add Rivière Park specifically on day two.", changes(attraction("add_poi", "Rivière Park", day_requested=True)),
         "unsupported_change", "day_assignment_unsupported"),
    ]
    for original, args, status, reason in rejected:
        _, body, evidence, _ = turn(original, args, status)
        assert body["outcome"] in {"clarification", "unsupported", "failed"}
        assert evidence["reason"] == reason and evidence["preview"] is None
        if reason == "ambiguous_poi":
            assert len(evidence["choices"]) == 2 and "Twin Gallery" in body["message"]
        print(f"Extended rejection: {status}/{reason}, no candidate held")
    assert state() == before

    def approval_call(app, result, key, *, token=owner, **overrides):
        candidate = result["candidate"]
        payload = {"input_sha256": candidate["input_sha256"], "review_sha256": result["approval"]["review_sha256"],
                   "idempotency_key": key, "acknowledge_assumptions": True} | overrides
        return call(app, "POST", f"{path}/planning/proposals/{candidate['proposal_id']}/approve", token, json=payload)

    key = str(uuid4())
    status_is(approval_call(app, grouped, key, token=foreign), 404, "Foreign caller cannot approve the exact group")
    bad = approval_call(app, grouped, key, review_sha256="a" * 64)
    status_is(bad, 409, "Reject incorrect group review digest")
    assert bad.json()["error"]["code"] == "planning_review_mismatch" and state() == before
    approved = approval_call(app, grouped, key)
    status_is(approved, 200, "Explicitly approve the exact grouped preview")
    saved = approved.json()["version"]
    assert_exact_version(saved, grouped, ids[:3] + [ids[6]], mandatory_count=4)
    duplicate = approval_call(create_app(settings), grouped, key)
    status_is(duplicate, 200, "Replay exact group after process-local hold is unavailable")
    assert duplicate.json() == {"version": saved, "replayed": True}
    after_group = state()
    assert after_group[0] == [saved, initial | {"is_current": False, "status": "superseded"}]
    assert after_group[1:4] == before[1:4] and after_group[-1] == "2"
    stale = approval_call(start_app, start, str(uuid4()))
    status_is(stale, 409, "The extended start-time preview cannot approve a superseded baseline")
    assert stale.json()["error"]["code"] == "planning_proposal_stale" and state() == after_group

    pace_app, pace, message = success("אפשר לתכנן מחדש בקצב רגוע יותר?", changes({"operation": "change_pace", "pace": "relaxed"}),
                                     "change_pace", "he")
    assert pace["original_request"]["pace"] == "moderate" and pace["revised_request"]["pace"] == "relaxed" and "נינוח" in message
    assert state() == after_group
    later = approval_call(pace_app, pace, str(uuid4()))
    status_is(later, 200, "Explicitly approve the pace preview from the new baseline")
    version = later.json()["version"]
    assert_exact_version(version, pace, ids[:3] + [ids[6]], mandatory_count=4)
    after_pace = state()
    assert after_pace[0] == [version, saved | {"is_current": False, "status": "superseded"}, after_group[0][1]]
    assert after_pace[1:4] == before[1:4] and after_pace[-1] == "3"
    print(f"Explicit group and pace approvals saved versions {saved['version_number']} and {version['version_number']}; "
          "same-key duplicate replayed, original history and preferences unchanged")
