"""Loopback fixture bridge. Ordinary pytest always uses scripted responses."""
import asyncio
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
import json
import os
from uuid import uuid4

import pytest

from backend.config import Settings
from backend.db import DuckDBQueryService
from backend.destinations import DestinationSearchService
from backend.pois import POISearchService
from evaluation.agent_stage67a.r1_evaluation import sha256
from evaluation.agent_stage67b4.runner import paris_today, run_cases
from evaluation.agent_stage67b4.runner import load_manifest
from evaluation.agent_stage67b4.scoring import CHANGES, LEGACY, READS, score
from test_agents import ANSWER, Script, action, final_decision
from test_local_supabase_extended_replanning import live_backend_env, planning_catalog
from test_local_supabase_itinerary import literal, local_admin
from test_local_supabase_planning import apply, approval, preview, scenario
from test_local_supabase_replanning import baseline_request, replan_settings
from test_local_supabase_trips import live, status_is

pytestmark = pytest.mark.skipif(os.environ.get("TRAVELMIND_RUN_SUPABASE_INTEGRATION") != "1",
                                reason="B.4 synthetic fixture requires opt-in local Docker Supabase")


@contextmanager
def extra_trip(live, local_admin, owner, today, anchors):
    title = f"TM2A {live.marker} B4 {uuid4().hex}"
    response = live.backend.post("/trips", headers=owner.bearer(), json={
        "title": title, "start_date": today.isoformat(), "end_date": (today + timedelta(days=4)).isoformat()})
    status_is(response, 201, "Create dedicated B.4 trip")
    trip = response.json()["id"]
    path = f"/trips/{trip}"
    try:
        yield path
    finally:
        ids = ",".join(map(literal, anchors))
        local_admin(f"""BEGIN;
        DO $guard$ BEGIN
          IF NOT EXISTS (SELECT FROM public.trips WHERE id={literal(trip)} AND user_id={literal(owner.id)}
                         AND title={literal(title)}) OR EXISTS (
              SELECT FROM public.itinerary_items WHERE trip_id={literal(trip)} AND poi_id NOT IN ({ids})
          ) THEN RAISE EXCEPTION 'Unexpected B.4 fixture dependency'; END IF;
        END $guard$;
        UPDATE public.itinerary_versions SET status='draft', activated_at=NULL WHERE trip_id={literal(trip)};
        DELETE FROM public.itinerary_items WHERE trip_id={literal(trip)} AND poi_id IN ({ids});
        DELETE FROM public.itinerary_versions WHERE trip_id={literal(trip)};
        DELETE FROM public.trip_days WHERE trip_id={literal(trip)};
        COMMIT;""")


def scripted(case, _budget):
    rule = case["rule"]
    kind = rule["kind"]
    if kind == "foreign":
        return Script()
    if kind == "unsupported":
        return Script(final_decision("unsupported"))
    if kind == "pois":
        return Script(action(READS[kind], {"category": "sightseeing", "limit": 2, "name": None}), ANSWER)
    if kind == "itinerary":
        return Script(action(READS[kind]), ANSWER)
    if rule.get("legacy"):
        op, = rule["ops"]
        return Script(action(LEGACY, {"operation": op["operation"], "day_number": op["day"], "day_date": None,
                                      "end_time": op["time"]}), ANSWER)
    operations = []
    for original in rule["ops"]:
        item = dict(original)
        if "day" in item:
            day = item.pop("day")
            item.update(day_number=day if isinstance(day, int) else None, day_date=None,
                        relative_day=day if isinstance(day, str) else None)
        if "name" in item:
            item["day_requested"] = False
        if "replacement" in item:
            item["replacement_kind"] = rule.get("replacement_kind", "named")
        operations.append(item)
    return Script(action(CHANGES, {"scope": rule.get("scope", "full_trip"), "changes": operations}), ANSWER)


def test_b4_fixture_cohort(live, scenario, local_admin, planning_catalog, live_backend_env, tmp_path, pytestconfig):
    dispatch = getattr(pytestconfig, "b4_owner_dispatch", None)
    today = paris_today()
    path, auth, trip = scenario
    owner, foreign = live.users
    refs = [row["poi_id"] for row in planning_catalog["rows"]]
    request = baseline_request(refs[:6])
    days = [today.isoformat(), (today + timedelta(days=1)).isoformat()]
    request["days"] = [day | {"date": date} for day, date in zip(request["days"], days, strict=True)]
    local_admin(f"UPDATE public.trips SET start_date={literal(days[0])}, end_date={literal(days[1])} "
                f"WHERE id={literal(trip)} AND user_id={literal(owner.id)};")
    version = apply(live, auth, approval(path, preview(live, path, auth, request)))["version"]
    assert len(version["items"]) == 5 and set(version["plan_snapshot"]["request"]["mandatory_poi_ids"]) == set(refs[:3])
    settings = replace(replan_settings(live, planning_catalog, live_backend_env),
                       pois_path=planning_catalog["extended"], geonames_path=Settings().geonames_path)
    geo = DestinationSearchService(DuckDBQueryService(), settings.geonames_path).lookup("2988507")
    assert geo.name == "Paris" and geo.timezone == "Europe/Paris" and geo.country_code == "FR"
    pois = POISearchService(DuckDBQueryService(), settings.pois_path)
    nearby = pois.search(geo.latitude, geo.longitude, request.get("radius_km", 10), None, 20, country_code="FR")
    matches = pois.named_matches(geo.latitude, geo.longitude, request.get("radius_km", 10), "Twin Gallery", "FR", 9)
    assert len(matches) == 2 and refs[-1] not in {p.poi_id for p in nearby}
    catalog_ids = dict(zip(refs, planning_catalog["anchors"], strict=True))
    reference = {"version": version, "days": days, "canonical_ids": set(catalog_ids.values()),
                 "catalog_ids": catalog_ids, "nearby_ids": {p.poi_id for p in nearby},
                 "labels": {row["poi_id"]: row["name"] for row in planning_catalog["rows"]},
                 "ambiguity": [(p.name, round(p.distance_km, 2)) for p in matches],
                 "targets": {name: (refs[i], catalog_ids[refs[i]]) for i, name in
                             ((3, "Harbor Gallery"), (4, "Market Hall"), (6, "Rivière Park"), (7, "Music House"))}}
    anchors = planning_catalog["anchors"]
    with extra_trip(live, local_admin, owner, today, anchors) as draft, extra_trip(live, local_admin, foreign, today, anchors) as other:
        status_is(live.backend.post(draft + "/itinerary/draft", headers=auth, json={"trip_date": days[0]}),
                  200, "Create real manual draft")
        foreign_auth = foreign.bearer()
        foreign_plan = preview(live, other, foreign_auth, request)
        apply(live, foreign_auth, approval(other, foreign_plan))
        status_is(live.backend.get(other, headers=auth), 404, "Foreign trip is hidden from primary session")
        paths = {"active": path, "relative_clock": path, "draft_only": draft, "foreign": other}
        trips = ",".join(literal(p.rsplit("/", 1)[1]) for p in (path, draft, other))
        users = ",".join(literal(user.id) for user in live.users)
        keys = [{"poi_id": key, "anchor_id": anchor, "source_name": "tm:osm:node",
                 "source_record_id": anchors[anchor]} for key, anchor in catalog_ids.items()]
        literal_keys = literal(json.dumps(keys))

        async def snapshot():
            state = await asyncio.to_thread(local_admin, f"""SELECT jsonb_build_object(
                'versions', (SELECT jsonb_agg(to_jsonb(v) ORDER BY v.id) FROM public.itinerary_versions v WHERE trip_id IN ({trips})),
                'items', (SELECT jsonb_agg(to_jsonb(i) ORDER BY i.id) FROM public.itinerary_items i WHERE trip_id IN ({trips})),
                'trips', (SELECT jsonb_agg(to_jsonb(t) ORDER BY t.id) FROM public.trips t WHERE id IN ({trips})),
                'profiles', (SELECT jsonb_agg(to_jsonb(p) ORDER BY p.id) FROM public.profiles p WHERE id IN ({users})),
                'preferences', (SELECT jsonb_agg(to_jsonb(p) ORDER BY p.user_id) FROM public.user_preferences p WHERE user_id IN ({users})),
                'receipt', (SELECT jsonb_agg(to_jsonb(r) ORDER BY r.trip_id,r.idempotency_key)
                            FROM travelmind_internal.planning_approval_receipts r WHERE trip_id IN ({trips})),
                'trusted', travelmind_internal.planning_state_v1({literal(owner.id)}::uuid,{literal(trip)}::uuid,{literal_keys}::jsonb)
            );""")
            return {"db": json.loads(state), "registry": sha256(settings.poi_registry_path), "catalog": sha256(settings.pois_path)}

        protected = (foreign.token, live.server_secret, live.jwt_secret, settings.supabase_publishable_key.get_secret_value())
        if dispatch:
            summary = asyncio.run(dispatch(settings, paths, owner.token, reference, snapshot, protected))
        else:
            summary = asyncio.run(run_cases(tmp_path, settings, paths, owner.token, reference, snapshot, scripted,
                                            before_dispatch=lambda: None, rehearsal=True, protected_secrets=protected))
            assert not (tmp_path / "request-attempts.jsonl").read_bytes()
            rows = {row["case_id"]: row for row in map(json.loads, (tmp_path / "cases.jsonl").read_text(encoding="utf-8").splitlines())}
            case = load_manifest()["cases"][3]
            observed = rows[case["id"]]
            corrupt = deepcopy(observed["observed"])
            corrupt["evidence"][0]["preview"]["candidate"]["selected"][0]["poi_id"] = "wv:wv_99999999"
            check = score(case, 200, corrupt, observed["calls"], observed["decisions"], 0, True, reference)
            assert "unsupported_preview_identity" in check["critical"] and not check["backend"]
        assert summary["automated_gate"], summary
        print(f"B.4 {'authorized' if dispatch else 'offline'}: {summary['completed']} completed, "
              f"{summary['scores']['cohort']['supported']['passed']} supported passed, "
              f"{summary['scores']['cohort']['control']['passed']} controls passed, attempts={summary['attempts']}")
