"""Run the approved evaluation once inside the existing synthetic fixture lifetime."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
from uuid import uuid4

import pytest


ROOT = Path(__file__).resolve().parent
LIVE = ROOT / "live"
DISPATCH = LIVE / "authorized-run-dispatch.json"
live_exit = None


def pytest_sessionstart(session):
    if not os.environ.get("OPENAI_API_KEY", "").strip():
        pytest.exit("OPENAI_API_KEY is unavailable in this process.", returncode=2)
    if DISPATCH.exists():
        pytest.exit("The authorized dispatch was already reserved. Review its artifacts before taking further action.",
                    returncode=2)


async def run_approved(args, cases, settings, token, foreign_token, report):
    global live_exit
    directory = LIVE / f"authorized-run-{uuid4().hex}"
    directory.mkdir()
    spec = importlib.util.spec_from_file_location(
        "stage67a_preflight_capture", LIVE / "2026-12-15-owner-preflight" / "preflight_capture.py",
    )
    preflight = importlib.util.module_from_spec(spec)
    previous_bytecode_setting = sys.dont_write_bytecode
    try:
        sys.dont_write_bytecode = True
        spec.loader.exec_module(preflight)
    finally:
        sys.dont_write_bytecode = previous_bytecode_setting
    preflight.OUTPUT = directory / "fixture-preflight.json"
    if await preflight.checked_cli(args, cases, settings, token, foreign_token, report) != 0:
        pytest.fail(f"Zero-cost fixture preflight failed. Review {directory}.", pytrace=False)

    key = os.environ.get("OPENAI_API_KEY", "")
    if not key.strip():
        pytest.fail("OPENAI_API_KEY became unavailable before dispatch.", pytrace=False)
    output = directory / "results.jsonl"
    command = [sys.executable, "-X", "utf8", "-m", "evaluation.agent_stage67a.run", "--authorize-live",
               "--active-trip", str(args.active_trip), "--draft-trip", str(args.draft_trip),
               "--foreign-trip", str(args.foreign_trip), "--model", "gpt-5.4-mini-2026-03-17",
               "--reasoning", "none", "--max-api-requests", "78", "--output", str(output)]
    child_env = os.environ.copy()
    child_env.pop("TRAVELMIND_SUPABASE_SECRET_KEY", None)
    child_env.update(OPENAI_API_KEY=key, TRAVELMIND_AGENT_ALLOW_LIVE="1",
                     TRAVELMIND_SUPABASE_URL=settings.supabase_url,
                     TRAVELMIND_SUPABASE_PUBLISHABLE_KEY=settings.supabase_publishable_key.get_secret_value(),
                     TRAVELMIND_GEONAMES_PARQUET=str(settings.geonames_path),
                     TRAVELMIND_POIS_PARQUET=str(settings.pois_path),
                     TRAVELMIND_AGENT_EVAL_OWNER_TOKEN=token, TRAVELMIND_AGENT_EVAL_FOREIGN_TOKEN=foreign_token)
    try:
        with DISPATCH.open("x", encoding="utf-8") as marker:
            json.dump({"result_path": str(output.relative_to(ROOT)), "model": "gpt-5.4-mini-2026-03-17",
                       "reasoning": "none", "max_api_requests": 78}, marker, indent=2)
        print(f"Authorized live results path: {output}", flush=True)
        live_exit = subprocess.run(command, env=child_env, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, check=False).returncode
    finally:
        child_env.clear()
    (directory / "launcher-status.json").write_text(json.dumps({"runner_exit_code": live_exit}), encoding="utf-8")
    return 0


def pytest_runtest_setup(item):
    if item.name == "test_scripted_agents_read_real_local_approved_version_and_catalog":
        item.module.evaluate = run_approved


def pytest_sessionfinish(session, exitstatus):
    if exitstatus == 0 and live_exit:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
