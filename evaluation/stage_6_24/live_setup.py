"""Non-billable setup of the Stage 6.24 mixed mandatory/optional fixture on LOCAL Supabase (no OpenAI, no key, in-process app).

The Stage 6.22 fixture marked ALL six places mandatory, so no replacement could ever be proposed. Here only the places listed in
MANDATORY are mandatory; Jardin des Tuileries (outdoor) and the Arc de Triomphe (unknown setting) are optional. Jardin des Plantes is
mandatory AND outdoor (the mandatory-handling check). The planner chooses which optional places fit, so after the proposal this
script prints every scheduled place with its mandatory flag: check that Jardin des Tuileries is scheduled before using the trip.
The 6.22 script is historical evidence and is not modified. Same synthetic LOCAL account file as 6.22 (the script reads it itself).

Creates (or reuses) a synthetic account, a Paris trip on the dates given, and an approved itinerary built by the real
planner from a fixed mix of indoor, outdoor and unknown-setting places. Credentials are written to the git-ignored
data/diagnostics/synthetic_login.txt; tokens are never printed or stored.
Usage: python -X utf8 evaluation/stage_6_24/live_setup.py 2026-12-21 2026-12-22
"""
import asyncio, json, os, secrets, subprocess, sys, uuid
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
START, END = sys.argv[1], sys.argv[2]
EMAIL = "stage622.synthetic@example.test"  # same LOCAL synthetic account as Stage 6.22 (its login file is reused)
LOGIN = ROOT / "data" / "diagnostics" / "synthetic_login.txt"
PARIS = "2988507"
# (poi_id, why): indoor, outdoor, unknown/mixed on purpose
NAMES = {"wv:wv_0350302": "Musée du Louvre (indoor)", "wv:wv_0206826": "Musée d'Orsay (indoor)",
         "wv:wv_0361472": "Jardin des Tuileries (outdoor)", "wv:wv_0206815": "Arc de Triomphe (unknown setting)",
         "wv:wv_0207502": "Jardin des Plantes (outdoor)", "wv:wv_0206824": "Sainte-Chapelle (indoor)"}
MANDATORY = ["wv:wv_0350302", "wv:wv_0207502", "wv:wv_0206824"]  # Louvre, Jardin des Plantes (outdoor), Sainte-Chapelle
CANDIDATES = [poi for poi in NAMES if poi not in MANDATORY]  # optional: the planner decides which of these fit


def stack() -> dict:
    out = subprocess.run(["cmd", "/d", "/c", r".\node_modules\.bin\supabase.cmd status --output-format json --agent yes --log-level error"],
                         cwd=ROOT, capture_output=True, text=True, check=True).stdout
    return json.loads(out)


async def main() -> None:
    s = stack()
    os.environ.update(TRAVELMIND_SUPABASE_URL=s["API_URL"], TRAVELMIND_SUPABASE_PUBLISHABLE_KEY=s["PUBLISHABLE_KEY"],
                      TRAVELMIND_SUPABASE_SECRET_KEY=s["SECRET_KEY"])
    for name in ("OPENAI_API_KEY", "TRAVELMIND_AGENT_ALLOW_LIVE", "TRAVELMIND_DISCOVERY_ALLOW_LIVE", "TRAVELMIND_INTELLIGENCE_ALLOW_LIVE"):
        os.environ.pop(name, None)
    from backend.local_runtime import create_local_app
    app = create_local_app()
    if LOGIN.exists():
        password = LOGIN.read_text(encoding="utf-8").split("password: ")[1].split()[0]
    else:
        password = secrets.token_urlsafe(14)
        LOGIN.parent.mkdir(parents=True, exist_ok=True)
        LOGIN.write_text(f"Synthetic LOCAL account for Stage 6.22 (test only)\nemail: {EMAIL}\npassword: {password}\n", encoding="utf-8")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        r = await c.post("/auth/signup", json={"email": EMAIL, "password": password, "first_name": "Stage", "last_name": "Synthetic"})
        print("signup", r.status_code)
        r = await c.post("/auth/login", json={"email": EMAIL, "password": password})
        r.raise_for_status()
        h = {"Authorization": "Bearer " + r.json()["access_token"]}
        trips = (await c.get("/trips", headers=h)).json()
        trips = trips if isinstance(trips, list) else next((v for v in trips.values() if isinstance(v, list)), [])
        print("existing trips", len(trips))
        trip = next((t for t in trips if t.get("title") == "Stage 6.24 Paris optional-weather test"), None)
        if trip is None:
            r = await c.post("/trips", headers=h, json={"title": "Stage 6.24 Paris optional-weather test", "start_date": START, "end_date": END,
                                                         "travelers_count": 1, "destination_geonameid": PARIS})
            print("trip", r.status_code, r.text[:200] if r.status_code >= 300 else "")
            r.raise_for_status()
            trip = r.json()
        tid = trip["id"]
        print("trip_id", tid)
        days = [{"date": d, "start": "09:00", "end": "19:00", "max_visits": 4} for d in (START, END)]
        body = {"geonameid": PARIS, "days": days, "mode": "new_proposal", "pace": "moderate", "transport": "walking",
                "radius_km": 12, "candidate_limit": 40, "mandatory_poi_ids": MANDATORY, "excluded_poi_ids": [], "excluded_categories": ["accommodation"]}
        r = await c.post(f"/trips/{tid}/planning/proposals", headers=h, json=body)
        print("proposal", r.status_code, r.text[:600] if r.status_code >= 300 else "")
        r.raise_for_status()
        prop = r.json()
        print("keys", list(prop)[:12])
        selected = json.dumps(prop)  # a cheap membership check: which fixture places the planner kept
        for poi, label in NAMES.items():
            print(f"  {label}: {'scheduled' if poi in selected else 'NOT in the proposal'}; {'MANDATORY' if poi in MANDATORY else 'optional'}")
        json.dump(prop, open(ROOT / "data" / "diagnostics" / "last_proposal.json", "w"))
        versions = (await c.get(f"/trips/{tid}/itinerary/versions", headers=h)).json()
        print("existing versions", len(versions if isinstance(versions, list) else next((v for v in versions.values() if isinstance(v, list)), [])))
        if "--approve" in sys.argv:
            r = await c.post(f"/trips/{tid}/planning/proposals/{prop['proposal']['proposal_id']}/approve", headers=h,
                             json={"input_sha256": prop["proposal"]["input_sha256"], "idempotency_key": str(uuid.uuid4()),
                                   "acknowledge_assumptions": True})
            print("approve", r.status_code, r.text[:300] if r.status_code >= 300 else "")

asyncio.run(main())
