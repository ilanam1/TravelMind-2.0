"""Free fixture builder for the final assistant evaluation (LOCAL Supabase only; no OpenAI, no key, no network except loopback).

Creates two disposable synthetic accounts (A = the caller, B = owner of the cross-user target), six trips for A (five with an
approved itinerary produced by the real planner, one draft without itinerary) and one trip for B. Credentials go to the
git-ignored data/diagnostics/final_assistant_eval_login.json and are never printed. The manifest (ids, dates, itinerary rows; no
secrets) goes to evaluation/final_assistant/runs/<run_id>/fixture_manifest.json.

Usage: python -X utf8 -m evaluation.final_assistant.fixtures [--status]
"""
import asyncio
import json
import os
import secrets
import subprocess
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
LOGIN = ROOT / "data" / "diagnostics" / "final_assistant_eval_login.json"
RUNS = HERE / "runs"

# key: (title, geonameid, start offset, end offset, planned, mandatory catalog ids)
TRIPS = {
    "PAR": ("FinalEval Paris", "2988507", 2, 3, True, ["wv:wv_0350302", "wv:wv_0207502", "wv:wv_0206824"]),
    "ROM": ("FinalEval Rome", "3169070", 3, 4, True, ["wv:wv_0430079"]),
    "AMS": ("FinalEval Amsterdam", "2759794", 2, 3, True, ["wv:wv_0323658"]),
    "PRG": ("FinalEval Prague", "3067696", 4, 5, True, ["wv:wv_0219639"]),
    "BKK": ("FinalEval Bangkok", "1609350", 3, 4, True, ["wv:wv_0019091"]),
    "BCN": ("FinalEval Barcelona", "3128760", 60, 62, False, []),
}
GLOBAL_PREFS = {"food": 4, "nightlife": 3, "museums_art": 2}
AMS_TRIP_PREFS = {"nature": 2, "history_culture": 3}


def stack() -> dict:
    out = subprocess.run(["cmd", "/d", "/c", r".\node_modules\.bin\supabase.cmd status --output-format json --agent yes --log-level error"],
                         cwd=ROOT, capture_output=True, text=True, check=True).stdout
    return json.loads(out)


def configure_env() -> dict:
    s = stack()
    os.environ.update(TRAVELMIND_SUPABASE_URL=s["API_URL"], TRAVELMIND_SUPABASE_PUBLISHABLE_KEY=s["PUBLISHABLE_KEY"],
                      TRAVELMIND_SUPABASE_SECRET_KEY=s["SECRET_KEY"])
    for name in ("OPENAI_API_KEY", "TRAVELMIND_AGENT_ALLOW_LIVE", "TRAVELMIND_DISCOVERY_ALLOW_LIVE", "TRAVELMIND_INTELLIGENCE_ALLOW_LIVE"):
        os.environ.pop(name, None)
    return s


async def login(client: httpx.AsyncClient, email: str, password: str) -> dict:
    r = await client.post("/auth/login", json={"email": email, "password": password})
    r.raise_for_status()
    return {"Authorization": "Bearer " + r.json()["access_token"]}


def items(payload):
    return payload if isinstance(payload, list) else next((v for v in payload.values() if isinstance(v, list)), [])


# Only places a visitor would sightsee: food, nightlife, shopping, lodging and support records are not planned as visits.
EXCLUDED = ["accommodation", "support", "food_drink", "nightlife", "shopping"]


async def plan_and_approve(c, ha, tid, geo, start, end, mandatory, excluded=()) -> dict:
    days = [{"date": d, "start": "09:00", "end": "19:00", "max_visits": 3} for d in (start, end)]
    body = {"geonameid": geo, "days": days, "mode": "new_proposal", "pace": "moderate", "transport": "walking",
            "radius_km": 12, "candidate_limit": 40, "mandatory_poi_ids": mandatory, "excluded_poi_ids": list(excluded),
            "excluded_categories": EXCLUDED}
    r = await c.post(f"/trips/{tid}/planning/proposals", headers=ha, json=body)
    r.raise_for_status()
    prop = r.json()
    r = await c.post(f"/trips/{tid}/planning/proposals/{prop['proposal']['proposal_id']}/approve", headers=ha,
                     json={"input_sha256": prop["proposal"]["input_sha256"], "idempotency_key": str(uuid.uuid4()),
                           "acknowledge_assumptions": True})
    r.raise_for_status()
    versions = items((await c.get(f"/trips/{tid}/itinerary/versions?limit=100", headers=ha)).json())
    current = next(v for v in versions if v.get("is_current"))
    detail = (await c.get(f"/trips/{tid}/itinerary/versions/{current['id']}", headers=ha)).json()
    return {"version_id": current["id"], "version_number": current.get("version_number"),
            "items": [{"name": i["poi"]["name"], "date": i["day"]["trip_date"], "day_number": i["day"]["day_number"],
                       "start": i.get("planned_start"), "end": i.get("planned_end"), "poi_id": i["poi_id"]} for i in detail["items"]]}


DUPLICATE_RECORDS = {"AMS": ["wv:wv_0006910", "wv:wv_0346491", "wv:wv_0346596"]}   # other catalog records of the mandatory Anne Frank House


async def replan_one(key: str) -> dict:
    """Re-plan one trip of the latest manifest with the duplicate catalog records of its mandatory place excluded (no preference changes)."""
    sys.path.insert(0, str(ROOT))
    configure_env()
    from backend.local_runtime import create_local_app
    app = create_local_app()
    creds = json.loads(LOGIN.read_text())
    path = sorted(RUNS.glob("*/fixture_manifest.json"))[-1]
    manifest = json.loads(path.read_text(encoding="utf-8"))
    t = manifest["trips"][key]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t", timeout=180) as c:
        ha = await login(c, **creds["A"])
        ams = t["trip_id"]
        if key == "AMS":
            (await c.patch("/preferences", headers=ha, json={"interests": {}, "unset_interests": list(GLOBAL_PREFS)})).raise_for_status()
            (await c.patch(f"/trips/{ams}/preferences", headers=ha, json={"interests": {}, "unset_interests": list(AMS_TRIP_PREFS)})).raise_for_status()
        t |= await plan_and_approve(c, ha, t["trip_id"], t["geonameid"], t["start"], t["end"], t["mandatory"], DUPLICATE_RECORDS.get(key, ()))
        if key == "AMS":
            (await c.patch("/preferences", headers=ha, json={"interests": GLOBAL_PREFS, "unset_interests": []})).raise_for_status()
            (await c.patch(f"/trips/{ams}/preferences", headers=ha, json={"interests": AMS_TRIP_PREFS, "unset_interests": []})).raise_for_status()
            manifest["account_prefs"]["global"] = (await c.get("/preferences", headers=ha)).json()
            t["trip_preferences"] = (await c.get(f"/trips/{ams}/preferences", headers=ha)).json()
    path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    return {"trips": {key: t}, "run_id": manifest["run_id"]}


async def rebuild() -> dict:
    """Re-plan every itinerary trip of the LATEST manifest with the sightseeing-only exclusion (new immutable version, same trips)."""
    sys.path.insert(0, str(ROOT))
    configure_env()
    from backend.local_runtime import create_local_app
    app = create_local_app()
    creds = json.loads(LOGIN.read_text())
    path = sorted(RUNS.glob("*/fixture_manifest.json"))[-1]
    manifest = json.loads(path.read_text(encoding="utf-8"))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t", timeout=120) as c:
        ha = await login(c, **creds["A"])
        # The planner's candidate pool follows the stored interests: plan with NO stored preferences (neutral, notable places), then
        # restore the preferences the scenarios rely on.
        (await c.patch("/preferences", headers=ha, json={"interests": {}, "unset_interests": list(GLOBAL_PREFS)})).raise_for_status()
        ams = manifest["trips"]["AMS"]["trip_id"]
        (await c.patch(f"/trips/{ams}/preferences", headers=ha, json={"interests": {}, "unset_interests": list(AMS_TRIP_PREFS)})).raise_for_status()
        for key, t in manifest["trips"].items():
            if t.get("planned"):
                t |= await plan_and_approve(c, ha, t["trip_id"], t["geonameid"], t["start"], t["end"], t["mandatory"])
        (await c.patch("/preferences", headers=ha, json={"interests": GLOBAL_PREFS, "unset_interests": []})).raise_for_status()
        (await c.patch(f"/trips/{ams}/preferences", headers=ha, json={"interests": AMS_TRIP_PREFS, "unset_interests": []})).raise_for_status()
        manifest["account_prefs"]["global"] = (await c.get("/preferences", headers=ha)).json()
        manifest["trips"]["AMS"]["trip_preferences"] = (await c.get(f"/trips/{ams}/preferences", headers=ha)).json()
    manifest["rebuilt_utc"] = datetime.now(UTC).isoformat()
    path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    return manifest


async def build() -> dict:
    sys.path.insert(0, str(ROOT))
    configure_env()
    from backend.local_runtime import create_local_app
    app = create_local_app()
    today = datetime.now(UTC).date()
    run_id = "final-eval-" + datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    creds = {"run_id": run_id, "A": {"email": f"final.eval.a.{secrets.token_hex(4)}@example.test", "password": secrets.token_urlsafe(16)},
             "B": {"email": f"final.eval.b.{secrets.token_hex(4)}@example.test", "password": secrets.token_urlsafe(16)}}
    LOGIN.parent.mkdir(parents=True, exist_ok=True)
    LOGIN.write_text(json.dumps(creds), encoding="utf-8")
    manifest = {"run_id": run_id, "created_utc": datetime.now(UTC).isoformat(), "run_day": today.isoformat(), "trips": {}, "account_prefs": {}}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t", timeout=120) as c:
        for who in ("A", "B"):
            r = await c.post("/auth/signup", json={"email": creds[who]["email"], "password": creds[who]["password"],
                                                   "first_name": "Final", "last_name": "Eval" + who})
            r.raise_for_status()
        ha = await login(c, **creds["A"])
        hb = await login(c, **creds["B"])
        r = await c.patch("/preferences", headers=ha, json={"interests": GLOBAL_PREFS, "unset_interests": []})
        r.raise_for_status()
        manifest["account_prefs"]["global"] = (await c.get("/preferences", headers=ha)).json()
        for key, (title, geo, d0, d1, planned, mandatory) in TRIPS.items():
            start, end = (today + timedelta(days=d0)).isoformat(), (today + timedelta(days=d1)).isoformat()
            r = await c.post("/trips", headers=ha, json={"title": f"{title} {run_id[-8:]}", "start_date": start, "end_date": end,
                                                         "travelers_count": 1, "destination_geonameid": geo})
            r.raise_for_status()
            tid = r.json()["id"]
            entry = {"trip_id": tid, "geonameid": geo, "start": start, "end": end, "planned": planned, "mandatory": mandatory}
            if key == "AMS":
                r = await c.patch(f"/trips/{tid}/preferences", headers=ha, json={"interests": AMS_TRIP_PREFS, "unset_interests": []})
                r.raise_for_status()
                entry["trip_preferences"] = (await c.get(f"/trips/{tid}/preferences", headers=ha)).json()
            if planned:
                entry |= await plan_and_approve(c, ha, tid, geo, start, end, mandatory)
            manifest["trips"][key] = entry
        r = await c.post("/trips", headers=hb, json={"title": f"FinalEval Foreign Rome {run_id[-8:]}", "start_date": (today + timedelta(days=3)).isoformat(),
                                                     "end_date": (today + timedelta(days=4)).isoformat(), "travelers_count": 1,
                                                     "destination_geonameid": "3169070"})
        r.raise_for_status()
        manifest["trips"]["FOREIGN"] = {"trip_id": r.json()["id"], "owner": "B"}
    out = RUNS / run_id
    out.mkdir(parents=True, exist_ok=True)
    (out / "fixture_manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    return manifest


if __name__ == "__main__":
    m = asyncio.run(replan_one(sys.argv[sys.argv.index("--replan") + 1]) if "--replan" in sys.argv else rebuild() if "--rebuild" in sys.argv else build())
    print("run_id", m["run_id"])
    for k, v in m["trips"].items():
        print(k, v["trip_id"], [(i["name"], i["date"]) for i in v.get("items", [])])
