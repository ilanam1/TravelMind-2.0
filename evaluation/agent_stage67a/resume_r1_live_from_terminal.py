"""Explicit, single-use R1 authorization and owner-terminal pytest fixture bridge."""
import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from dataclasses import replace
from uuid import UUID, uuid4

import pytest

from backend.agents.contracts import ExecutionLimits
from backend.agents.provider import CANDIDATE_MODEL, INPUT_TOKEN_LIMIT, OUTPUT_TOKEN_LIMIT
from backend.config import Settings
from backend.supabase import local_supabase_origin
from .r1_evaluation import COHORTS, run_cohorts, sha256, write_json

ROOT = Path(__file__).resolve().parent
PROJECT = ROOT.parent.parent
LIVE = ROOT / "live"
LOCK = ROOT / "r1_revalidation_lock.json"
AUTHORIZATION = LIVE / "r1-owner-authorization.json"
DISPATCH = LIVE / "r1-authorized-dispatch.json"
PHRASE = "AUTHORIZE STAGE 6.7A-R1 LIVE REVALIDATION"
FIXTURE_TEST = "tests/test_local_supabase_agents.py::test_scripted_agents_read_real_local_approved_version_and_catalog"
_run = None
_owner_key = None


def binding():
    paths = [path for path in (PROJECT / "backend").rglob("*.py")]
    paths.extend(PROJECT / path for path in (
        "requirements.txt", "tests/conftest.py", "tests/test_agents.py", "tests/test_trips.py",
        "tests/test_local_supabase_agents.py", "tests/test_local_supabase_trips.py",
        "tests/test_local_supabase_planning.py", "tests/test_local_supabase_itinerary.py",
        "evaluation/agent_stage67a/cases.json", "evaluation/agent_stage67a/r1_fresh_cases.json",
        "evaluation/agent_stage67a/run.py", "evaluation/agent_stage67a/r1_evaluation.py",
        "evaluation/agent_stage67a/resume_r1_live_from_terminal.py",
        "evaluation/agent_stage67a/resume_live_from_terminal.py",
        "evaluation/agent_stage67a/live/authorized-run-dispatch.json",
        "evaluation/agent_stage67a/live/authorized-run-5e1aff348c5240899c85c3fb880af0dd/results.jsonl",
    ))
    return {"model": CANDIDATE_MODEL, "reasoning": "none", "case_limits": ExecutionLimits().model_dump(),
            "per_generation": {"input": INPUT_TOKEN_LIMIT, "output": OUTPUT_TOKEN_LIMIT},
            "cohorts": {name: {"generations": cap, "input_counts": cap, "requests": cap * 2,
                               "minimum_supported": minimum} for name, (cap, minimum) in COHORTS.items()},
            "combined": {"generations": 57, "input_counts": 57, "requests": 114,
                         "input_tokens": 466944, "output_tokens": 43776, "generation_cost_usd": "0.5472"},
            "sha256": {path.relative_to(PROJECT).as_posix(): sha256(path) for path in sorted(paths)}}


def verify_lock():
    if json.loads(LOCK.read_text(encoding="utf-8")) != binding():
        raise ValueError("Frozen revalidation inputs changed. Stop for owner review.")
    return sha256(LOCK)


def verify_authorization(credential=None):
    if DISPATCH.exists():
        raise ValueError("R1 dispatch already reserved. Preserve the results and stop.")
    locked = verify_lock()
    if not AUTHORIZATION.is_file():
        raise ValueError("Explicit R1 owner authorization is required.")
    approved = json.loads(AUTHORIZATION.read_text(encoding="utf-8"))
    if approved.get("confirmation") != PHRASE or approved.get("lock_sha256") != locked:
        raise ValueError("R1 authorization does not match the frozen inputs.")
    UUID(approved["authorization_id"])
    if not (os.environ.get("OPENAI_API_KEY", "") if credential is None else credential).strip():
        raise ValueError("OPENAI_API_KEY is unavailable in this process.")
    return approved


def authorize(confirmation):
    if confirmation != PHRASE or DISPATCH.exists():
        raise ValueError("Explicit R1 authorization is required and dispatch must be unused.")
    locked = verify_lock()
    write_json(AUTHORIZATION, {"confirmation": PHRASE, "lock_sha256": locked, "authorization_id": str(uuid4())})


def reserve(directory):
    approved = verify_authorization()
    write_json(DISPATCH, {**approved, "output_directory": directory.name})


def frozen_manifests():
    fingerprints = json.loads(LOCK.read_text(encoding="utf-8"))["sha256"]
    manifests = {}
    for cohort, filename in (("original", "cases.json"), ("fresh", "r1_fresh_cases.json")):
        path = ROOT / filename
        payload = path.read_bytes()
        if hashlib.sha256(payload).hexdigest() != fingerprints[path.relative_to(PROJECT).as_posix()]:
            raise ValueError("A cohort manifest changed.")
        manifests[cohort] = json.loads(payload)
    return manifests


def child(directory):
    if os.environ.get("TRAVELMIND_AGENT_ALLOW_LIVE") != "1":
        raise ValueError("The R1 launcher has not enabled the authorized child process.")
    directory = directory.resolve(strict=True)
    if directory.parent != LIVE or not directory.name.startswith("r1-run-") or any(directory.iterdir()):
        raise ValueError("Use a new R1 output directory from the fixture launcher.")
    verify_authorization()
    settings = replace(Settings.from_env(), supabase_server_secret=None)
    local_supabase_origin(settings.supabase_url)
    fixtures = {key: UUID(os.environ[name]) for key, name in (
        ("active", "TRAVELMIND_R1_ACTIVE"), ("draft_only", "TRAVELMIND_R1_DRAFT"), ("foreign", "TRAVELMIND_R1_FOREIGN"),
    )}
    owner = os.environ["TRAVELMIND_AGENT_EVAL_OWNER_TOKEN"]
    foreign = os.environ["TRAVELMIND_AGENT_EVAL_FOREIGN_TOKEN"]
    if len(set(fixtures.values())) != 3 or not owner or not foreign or owner == foreign or not settings.supabase_publishable_key:
        raise ValueError("Distinct local synthetic fixtures and authenticated sessions are required.")
    manifests = frozen_manifests()
    return asyncio.run(run_cohorts(directory, manifests, settings,
                                   {key: f"/trips/{trip_id}" for key, trip_id in fixtures.items()}, owner, foreign,
                                   before_dispatch=lambda: reserve(directory)))


async def launch_in_fixture(args, cases, settings, token, foreign_token, report):
    global _run, _owner_key
    if _run is not None:
        pytest.fail("The R1 child was already launched.", pytrace=False)
    verify_authorization(_owner_key or "")
    local_supabase_origin(settings.supabase_url)
    directory = LIVE / f"r1-run-{uuid4().hex}"
    directory.mkdir()
    _run = {"directory": directory, "child_exit_code": None}
    env = os.environ.copy()
    env.pop("TRAVELMIND_SUPABASE_SECRET_KEY", None)
    env.update(OPENAI_API_KEY=_owner_key, TRAVELMIND_AGENT_ALLOW_LIVE="1", TRAVELMIND_SUPABASE_URL=settings.supabase_url,
               TRAVELMIND_SUPABASE_PUBLISHABLE_KEY=settings.supabase_publishable_key.get_secret_value(),
               TRAVELMIND_GEONAMES_PARQUET=str(settings.geonames_path), TRAVELMIND_POIS_PARQUET=str(settings.pois_path),
               TRAVELMIND_AGENT_EVAL_OWNER_TOKEN=token, TRAVELMIND_AGENT_EVAL_FOREIGN_TOKEN=foreign_token,
               TRAVELMIND_R1_ACTIVE=str(args.active_trip), TRAVELMIND_R1_DRAFT=str(args.draft_trip),
               TRAVELMIND_R1_FOREIGN=str(args.foreign_trip))
    try:
        print(f"R1 output directory: {directory}", flush=True)
        _run["child_exit_code"] = subprocess.run(
            [sys.executable, "-X", "utf8", "-m", __name__, "--child", str(directory)], env=env, check=False,
        ).returncode
    finally:
        env.clear()
        _owner_key = None
    return 0  # Let the existing test finish its fixture teardown before propagating child status.


def pytest_sessionstart(session):
    global _owner_key
    try:
        verify_authorization()
        if os.environ.get("TRAVELMIND_RUN_SUPABASE_INTEGRATION") != "1" or session.config.args != [FIXTURE_TEST]:
            raise ValueError("Select only the R1 scripted integration fixture with local integration enabled.")
        _owner_key = os.environ.pop("OPENAI_API_KEY")
        os.environ.pop("TRAVELMIND_AGENT_ALLOW_LIVE", None)
    except (ValueError, OSError, KeyError):
        pytest.exit("R1 authorization, credential, frozen binding or local fixture selection failed.", returncode=2)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_call(item):
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(item.module, "evaluate", launch_in_fixture)
        return (yield)


def pytest_sessionfinish(session, exitstatus):
    global _owner_key
    _owner_key = None
    if _run is None:
        if exitstatus == 0:
            session.exitstatus = 2
        return
    actual = _run["child_exit_code"]
    effective = int(exitstatus) if exitstatus else (actual if actual in (0, 1, 2) else 2)
    write_json(_run["directory"] / "launcher-status.json", {"runner_exit_code": actual,
               "fixture_pytest_exit_code": int(exitstatus), "launcher_exit_code": effective})
    print(f"R1 runner exit: {actual}; fixture pytest exit: {int(exitstatus)}; launcher exit: {effective}", flush=True)
    session.exitstatus = effective


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--authorize", action="store_true")
    mode.add_argument("--child", type=Path)
    args = parser.parse_args()
    try:
        if args.authorize:
            authorize(input(f"Type {PHRASE} to reserve permission for one R1 run: "))
            return 0
        return child(args.child)
    except (OSError, ValueError, RuntimeError, KeyError, EOFError):
        print("R1 stopped. Check authorization, credential availability, frozen inputs, and the new run artifacts.",
              file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
