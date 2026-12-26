"""Separate one-use owner-terminal entry point for the frozen B.4 cohort."""

import argparse
import getpass
import hashlib
import json
import os
import sys
import warnings
from uuid import UUID, uuid4

import httpx
import pytest

from backend.agents.provider import INPUT_TOKEN_LIMIT
from backend.config import Settings
from backend.supabase import local_supabase_origin

from .cohort_provider_observability import ObservedOpenAIProvider
from .launcher import FIXTURE, RATES, ROOT, TUNING_ENV, FixtureBridge, binding, sha
from .r2_input_count_launcher import scoped_env, write_once
from .runner import append, load_manifest, paris_today, run_cases

CONTROL = ROOT / ".venv" / "stage67b4b-r4-control"
LOCK = ROOT / "evaluation" / "agent_stage67b4" / "r4-cohort-lock.json"
PHRASE = "AUTHORIZE TRAVELMIND B.4B-R4 ONE FULL COHORT"


def cohort_binding():
    result = binding()
    for name in ("readiness-lock.json", "r1-count-diagnostic-readiness.json", "r2-input-count-lock.json"):
        path = LOCK.with_name(name)
        result["sha256"][path.relative_to(ROOT).as_posix()] = sha(path)
    manifest = load_manifest()
    return {"kind": "stage67b4_successor_r4", "confirmation": PHRASE, "fixture": FIXTURE,
            "local_supabase": Settings().supabase_url, "input_count_threshold": INPUT_TOKEN_LIMIT - 64,
            "retries": 0, "acceptance": manifest["acceptance"], "frozen_inputs": result}


def verify_lock():
    data = LOCK.read_bytes()
    if json.loads(data) != cohort_binding():
        raise ValueError("R4 frozen inputs changed.")
    return hashlib.sha256(data).hexdigest()


def authorize(confirmation, lock_hash):
    if confirmation != PHRASE or verify_lock() != lock_hash or (CONTROL / "consumed.json").exists():
        raise ValueError("R4 confirmation refused.")
    CONTROL.mkdir(parents=True, exist_ok=True)
    write_once(CONTROL / "owner-authorization.json",
               {"authorization_id": str(uuid4()), "confirmation": PHRASE, "lock_sha256": lock_hash})


def read_authorization():
    lock_hash = verify_lock()
    value = json.loads((CONTROL / "owner-authorization.json").read_bytes())
    try:
        UUID(value["authorization_id"])
        if value != {"authorization_id": value["authorization_id"], "confirmation": PHRASE, "lock_sha256": lock_hash}:
            raise ValueError("R4 authorization does not match the frozen inputs.")
    except (AttributeError, KeyError, TypeError):
        raise ValueError("R4 authorization is malformed.") from None
    return value


def verify_authorization():
    if (CONTROL / "consumed.json").exists():
        raise ValueError("R4 authorization is consumed.")
    return read_authorization()


def make_dispatch(directory, authorization, credential, transport_factory, *, control=None, read_gate=None,
                  runner_options=None, reasoning="none"):
    control = CONTROL if control is None else control
    read_gate = read_authorization if read_gate is None else read_gate
    identity = {"authorization_id": authorization["authorization_id"], "lock_sha256": authorization["lock_sha256"],
                "output_directory": directory.name}

    def consume():
        if (control / "consumed.json").exists() or read_gate() != authorization:
            raise ValueError("R4 authorization changed during setup.")
        write_once(control / "consumed.json", identity)

    def check_dispatch():
        if (read_gate() != authorization
                or json.loads((control / "consumed.json").read_bytes()) != identity):
            raise ValueError("R4 dispatch identity changed.")

    async def dispatch(settings, paths, owner, reference, snapshot, protected_secrets):
        if local_supabase_origin(settings.supabase_url) != Settings().supabase_url:
            raise ValueError("R4 requires the reviewed local Supabase gateway.")

        def before_attempt():
            check_dispatch()
            if paris_today().isoformat() != reference["days"][0]:
                raise ValueError("Paris calendar changed before provider dispatch.")

        def make_provider(case, budget):
            return ObservedOpenAIProvider(budget, case_id=case["id"], credential=credential,
                                          evidence=directory / "provider-events.jsonl",
                                          before_attempt=before_attempt, transport=transport_factory(case),
                                          reasoning=reasoning)

        return await run_cases(directory, settings, paths, owner, reference, snapshot, make_provider,
                               before_dispatch=consume, before_case=check_dispatch, rates=RATES,
                               protected_secrets=(*protected_secrets, credential), **(runner_options or {}))

    return dispatch


def launch(authorization, credential, *, control=None, dispatcher=None, label="R4"):
    directory = (CONTROL if control is None else control) / f"run-{uuid4()}"
    directory.mkdir()
    print(f"{label} evidence directory {directory}")
    run = (dispatcher or make_dispatch)(directory, authorization, credential,
                        lambda _case: httpx.AsyncHTTPTransport(retries=0, trust_env=False))
    summary, pytest_exit = None, None
    fixture_phase_ok = False

    async def dispatch(*args):
        nonlocal summary
        summary = await run(*args)
        return summary

    class FixtureStatus(FixtureBridge):
        def pytest_runtest_logreport(self, report):
            nonlocal fixture_phase_ok
            if report.when == "teardown":
                fixture_phase_ok = report.passed

    try:
        with scoped_env(TRAVELMIND_RUN_SUPABASE_INTEGRATION="1", PYTEST_DISABLE_PLUGIN_AUTOLOAD="1"):
            pytest_exit = int(pytest.main(["-q", "--tb=no", "--show-capture=no", FIXTURE],
                                          plugins=[FixtureStatus(dispatch)]))
    finally:
        cleanup_verified = summary is not None and fixture_phase_ok
        gate = summary is not None and summary["automated_gate"]
        exit_code = 0 if pytest_exit == 0 and cleanup_verified and gate else 1
        append(directory / "launcher-status.jsonl",
               {"pytest_exit": pytest_exit, "launcher_exit": exit_code, "fixture_cleanup_verified": cleanup_verified,
                "automated_gate": gate, "cohort_completed": summary["completed"] if summary else None})
    return exit_code


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    for mode in ("check", "authorize", "live"):
        modes.add_argument("--" + mode, action="store_true")
    args = parser.parse_args()
    try:
        if args.check:
            print(f"R4 lock verified offline {verify_lock()}")
            return 0
        if not sys.stdin.isatty():
            raise ValueError("R4 requires an interactive owner terminal.")
        if args.authorize:
            locked = verify_lock()
            print(f"Frozen R4 lock {locked}")
            print("Up to 63 counts and 63 generations. Estimated generation maximum USD 0.6048. Count billing unknown.")
            authorize(input(f"Confirm only after separate approval. Type {PHRASE}\n"), locked)
            print("R4 authorization recorded.")
            return 0
        authorization = verify_authorization()
        if any(name in os.environ for name in (*TUNING_ENV, "PYTEST_ADDOPTS", "PYTEST_PLUGINS",
                                                "TRAVELMIND_AGENT_ALLOW_LIVE", "OPENAI_API_KEY")):
            raise ValueError("R4 refuses inherited key, live, pytest or planning overrides.")
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            credential = getpass.getpass("OpenAI API key (masked): ").strip()
        if not credential:
            raise ValueError("R4 requires a credential.")
        return launch(authorization, credential)
    except Exception:
        print("R4 stopped. Check the frozen lock, authorization, terminal settings and any run evidence.",
              file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
