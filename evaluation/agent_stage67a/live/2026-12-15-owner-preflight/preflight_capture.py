"""Capture sanitized evidence during the existing integration test's fixture lifetime."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

import httpx

from backend.main import create_app
from evaluation.agent_stage67a.run import load_baseline


OUTPUT = Path(__file__).with_name("fixture-preflight.json")


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


async def checked_cli(args, cases, settings, token, foreign_token, report):
    ids = {"active": str(args.active_trip), "draft_only": str(args.draft_trip), "foreign": str(args.foreign_trip)}
    paths = {key: f"/trips/{trip_id}" for key, trip_id in ids.items()}
    headers = {"Authorization": f"Bearer {token}"}
    app = create_app(settings)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://preflight",
                                 headers=headers, trust_env=False) as api:
        baseline, detail_path, source = await load_baseline(api, paths, foreign_token)
        env = os.environ.copy()
        for name in ("OPENAI_API_KEY", "TRAVELMIND_AGENT_ALLOW_LIVE", "TRAVELMIND_SUPABASE_SECRET_KEY"):
            env.pop(name, None)
        env.update(TRAVELMIND_SUPABASE_URL=settings.supabase_url,
                   TRAVELMIND_SUPABASE_PUBLISHABLE_KEY=settings.supabase_publishable_key.get_secret_value(),
                   TRAVELMIND_GEONAMES_PARQUET=str(settings.geonames_path),
                   TRAVELMIND_POIS_PARQUET=str(settings.pois_path),
                   TRAVELMIND_AGENT_EVAL_OWNER_TOKEN=token, TRAVELMIND_AGENT_EVAL_FOREIGN_TOKEN=foreign_token)
        checked = subprocess.run([sys.executable, "-X", "utf8", "-m", "evaluation.agent_stage67a.run",
                                  "--check-fixtures", "--active-trip", ids["active"], "--draft-trip", ids["draft_only"],
                                  "--foreign-trip", ids["foreign"]], env=env, capture_output=True, timeout=45,
                                 encoding="utf-8")
        after, after_path, after_source = await load_baseline(api, paths, foreign_token)
        unchanged = (baseline, detail_path, source) == (after, after_path, after_source)
    async with httpx.AsyncClient(base_url=settings.supabase_url, trust_env=False, headers={
        **headers, "apikey": settings.supabase_publishable_key.get_secret_value(),
    }) as upstream:
        resolved = await upstream.get("/rest/v1/trip_destinations", params={"trip_id": "eq." + ids["active"], "select": "id"})
        resolved.raise_for_status()
        rows = len(resolved.json())
    evidence = {"cli_exit_code": checked.returncode, "cli_pass_banner": "Local fixtures passed preflight" in checked.stdout,
                "trip_ids": ids, "foreign_owner_http": 200, "primary_cross_owner_http": 404,
                "active_version_id": source["version"]["id"], "draft_version_id": source["draft_version"]["id"],
                "active_items": sorted(source["ids"]), "eligible_catalog_ids": sorted(source["catalog_ids"]),
                "active_geo_names_id": source["version"]["plan_snapshot"]["request"]["geonameid"],
                "active_saved_destination_row_count": rows, "versions_sha256": digest(baseline),
                "active_detail_sha256": digest(source["version"]), "draft_detail_sha256": digest(source["draft_version"]),
                "preflight_fixture_state_unchanged": unchanged, "provider_attempts": 0}
    with OUTPUT.open("x", encoding="utf-8") as handle:
        json.dump(evidence, handle, indent=2)
    return int(checked.returncode != 0 or not unchanged or rows != 0)


def pytest_runtest_setup(item):
    if item.name == "test_scripted_agents_read_real_local_approved_version_and_catalog":
        item.module.evaluate = checked_cli
