"""Owner-terminal launcher for one separately authorized B3-01 input-count diagnostic."""

import argparse
import asyncio
from contextlib import contextmanager
import getpass
import hashlib
import json
import os
import sys
import warnings
from uuid import UUID, uuid4

import httpx
import pytest

from backend.agents.contracts import ExecutionFailure, ExecutionLimits
from backend.agents.provider import CANDIDATE_MODEL, INPUT_TOKEN_LIMIT, LiveBudget
from backend.config import Settings
from backend.main import create_app
from backend.supabase import local_supabase_origin
from evaluation.agent_stage67a.r1_evaluation import api_client

from .input_count_diagnostic import InputCountComplete, InputCountDiagnostic
from .launcher import FIXTURE, ROOT, TUNING_ENV, FixtureBridge, binding, sha
from .runner import digest, load_manifest, paris_today

CONTROL = ROOT / ".venv" / "stage67b4b-r2-control"
LOCK = ROOT / "evaluation" / "agent_stage67b4" / "r2-input-count-lock.json"
PHRASE = "AUTHORIZE TRAVELMIND B.4B-R2 ONE INPUT COUNT"
CONTRACT = {
    "case_id": "B3-01", "method": "POST", "endpoint": "/v1/responses/input_tokens",
    "model": CANDIDATE_MODEL, "reasoning": "none", "deadline_seconds": ExecutionLimits().timeout_seconds,
    "max_input_count_attempts": 1, "max_generation_attempts": 0, "max_retries": 0,
    "generation_input_reservation": 0, "generation_output_reservation": 0,
    "max_accepted_input_tokens": INPUT_TOKEN_LIMIT - 64, "input_count_billing": "unknown",
    "owner_confirmation": PHRASE, "fixture": FIXTURE, "local_supabase": Settings().supabase_url,
}


def diagnostic_binding():
    baseline = binding()
    frozen = {name: baseline[name] for name in ("branch", "head", "python", "installed", "sha256")}
    for name in ("readiness-lock.json", "r1-count-diagnostic-readiness.json"):
        path = LOCK.with_name(name)
        frozen["sha256"][path.relative_to(ROOT).as_posix()] = sha(path)
    return {"contract": CONTRACT, "fixture_and_runtime": frozen}


def verify_lock():
    # Hash and validate the same bytes used to authorize this input set.
    data = LOCK.read_bytes()
    if json.loads(data) != diagnostic_binding():
        raise ValueError("Diagnostic inputs changed.")
    return hashlib.sha256(data).hexdigest()


def write_once(path, data):
    with path.open("x", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=True)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())


def authorize(confirmation, locked):
    if confirmation != PHRASE or verify_lock() != locked or (CONTROL / "consumed.json").exists():
        raise ValueError("Diagnostic authorization refused.")
    CONTROL.mkdir(parents=True, exist_ok=True)
    write_once(CONTROL / "owner-authorization.json", {
        "authorization_id": str(uuid4()), "confirmation": PHRASE, "lock_sha256": locked,
    })


def verify_authorization():
    if (CONTROL / "consumed.json").exists():
        raise ValueError("Diagnostic dispatch already consumed.")
    locked = verify_lock()
    record = json.loads((CONTROL / "owner-authorization.json").read_bytes())
    if (set(record) != {"authorization_id", "confirmation", "lock_sha256"}
            or record["confirmation"] != PHRASE or record["lock_sha256"] != locked):
        raise ValueError("Diagnostic authorization does not match the lock.")
    UUID(record["authorization_id"])
    return record


def consume(directory, authorization):
    if verify_authorization() != authorization:
        raise ValueError("Diagnostic authorization changed.")
    write_once(CONTROL / "consumed.json", {
        "authorization_id": authorization["authorization_id"],
        "lock_sha256": authorization["lock_sha256"], "output_directory": directory.name,
    })


class CountBudget(LiveBudget):
    def __init__(self, directory, before_dispatch):
        super().__init__(max_api_requests=1)
        self.path = directory / "attempt.json"
        self.before_dispatch = before_dispatch
        self.local_failure = None

    def reserve(self, *, generation):
        if generation or self.stopped or self.api_requests:
            self.local_failure = "request_limit"
            raise ExecutionFailure("provider_budget")
        try:
            self.before_dispatch()
        except Exception:
            self.local_failure = "authorization_or_consumption"
            self.stopped = True
            raise ExecutionFailure("provider_budget") from None
        try:
            write_once(self.path, {"attempt": 1, "case_id": CONTRACT["case_id"], "stage": "input_count",
                                   "endpoint": CONTRACT["endpoint"], "state": "reserved_before_transport",
                                   "generation_attempts": 0, "generation_token_reservations": 0})
        except OSError:
            self.local_failure = "durable_reservation"
            self.stopped = True
            raise ExecutionFailure("provider_budget") from None
        super().reserve(generation=False)


@contextmanager
def scoped_env(**values):
    prior = {name: os.environ.get(name) for name in values}
    os.environ.update(values)
    try:
        yield
    finally:
        for name, value in prior.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


async def run_probe(directory, settings, paths, owner, reference, snapshot, *,
                    credential, transport, before_dispatch):
    if local_supabase_origin(settings.supabase_url) != CONTRACT["local_supabase"]:
        raise ValueError("Diagnostic requires the frozen local Supabase gateway.")
    case = load_manifest()["cases"][0]
    if (case["id"], case["fixture"]) != (CONTRACT["case_id"], "active"):
        raise ValueError("The selected diagnostic case changed.")
    before = await snapshot()
    if paris_today().isoformat() != reference["days"][0]:
        raise ValueError("Paris calendar changed during fixture setup.")
    write_once(directory / "fixture-before.json", {"fixture": "active", "digest": digest(before),
                                                   "days": reference["days"]})
    budget = CountBudget(directory, before_dispatch)
    provider = InputCountDiagnostic(budget, transport, authorize_live=True)
    app = create_app(settings, agent_provider=provider, agent_limits=ExecutionLimits())
    app_status = None
    terminal = "application_returned"
    try:
        with scoped_env(OPENAI_API_KEY=credential, TRAVELMIND_AGENT_ALLOW_LIVE="1"):
            async with asyncio.timeout(CONTRACT["deadline_seconds"]), api_client(app, owner) as client:
                response = await client.post(paths["active"] + "/agents/chat", json={"message": case["message"]})
                app_status = response.status_code
    except InputCountComplete:
        terminal = "counted"
    except TimeoutError:
        terminal = "deadline"
    except Exception:
        terminal = "local_execution_failure"
    event = provider.diagnostic
    outcome = terminal
    if event and terminal in ("counted", "application_returned"):
        outcome = event.get("category", "interrupted")
    result = {
        "case_id": case["id"], "outcome": outcome,
        "application_http_status": app_status, "provider": event,
        "upstream_response_confirmed": bool(event and event["http_status"] is not None),
        "attempts": budget.api_requests, "generation_attempts": budget.generation_requests,
        "generation_input_reservation": 0, "generation_output_reservation": 0,
        "local_accounting_failure": budget.local_failure, "input_count_billing": "unknown",
    }
    # Persist provider evidence before checking fixture state or running teardown.
    write_once(directory / "diagnostic.json", result)
    try:
        after = await snapshot()
        unchanged = before == after
        after_digest = digest(after)
    except Exception:
        unchanged, after_digest = None, None
    calendar_unchanged = paris_today().isoformat() == reference["days"][0]
    write_once(directory / "fixture-after.json", {"unchanged": unchanged, "digest": after_digest,
                                                  "calendar_unchanged": calendar_unchanged})
    return terminal == "counted" and budget.api_requests == 1 and unchanged is True and calendar_unchanged


def launch(authorization, credential):
    directory = CONTROL / f"run-{uuid4()}"
    directory.mkdir(exist_ok=False)
    print(f"Diagnostic evidence directory {directory}")
    completed, success, pytest_exit = False, False, None

    async def dispatch(settings, paths, owner, reference, snapshot, _protected_secrets):
        nonlocal completed, success
        success = await run_probe(directory, settings, paths, owner, reference, snapshot,
                                  credential=credential, transport=httpx.AsyncHTTPTransport(retries=0, trust_env=False),
                                  before_dispatch=lambda: consume(directory, authorization))
        completed = True
        # The reused fixture owns teardown. These fields satisfy its completion log.
        zero = {"passed": 0}
        return {"automated_gate": True, "completed": 1, "attempts": "see attempt.json",
                "scores": {"cohort": {"supported": zero, "control": zero}}}

    try:
        with scoped_env(TRAVELMIND_RUN_SUPABASE_INTEGRATION="1", PYTEST_DISABLE_PLUGIN_AUTOLOAD="1"):
            pytest_exit = int(pytest.main(["-q", "--tb=no", "--show-capture=no", FIXTURE],
                                          plugins=[FixtureBridge(dispatch)]))
    finally:
        exit_code = 0 if completed and success and pytest_exit == 0 else 1
        write_once(directory / "launcher-status.json", {
            "fixture_workflow_completed": completed, "fixture_cleanup_verified": completed and pytest_exit == 0,
            "pytest_exit": pytest_exit, "launcher_exit": exit_code,
        })
    return exit_code


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--check", action="store_true")
    modes.add_argument("--authorize", action="store_true")
    modes.add_argument("--live", action="store_true")
    args = parser.parse_args()
    try:
        if args.check:
            print(f"Diagnostic lock verified offline {verify_lock()}")
            return 0
        if not sys.stdin.isatty():
            raise ValueError("Interactive owner terminal required.")
        if args.authorize:
            locked = verify_lock()
            print(f"One input count, zero generations. Billing unknown. Frozen lock {locked}")
            authorize(input(f"Confirm only after separate approval. Type {PHRASE}\n"), locked)
            print("Diagnostic authorization recorded.")
            return 0
        authorization = verify_authorization()
        if any(name in os.environ for name in (*TUNING_ENV, "PYTEST_ADDOPTS", "PYTEST_PLUGINS",
                                                "TRAVELMIND_AGENT_ALLOW_LIVE", "OPENAI_API_KEY")):
            raise ValueError("Inherited override is present.")
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            credential = getpass.getpass("OpenAI API key (masked): ").strip()
        if not credential:
            raise ValueError("An API credential is required.")
        return launch(authorization, credential)
    except Exception:
        # Errors can carry transport or fixture secrets. Print only a fixed refusal.
        print("Diagnostic stopped. Check the lock, authorization, terminal and local fixture evidence.",
              file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
