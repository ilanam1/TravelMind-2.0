"""Future owner-terminal entry point. No default dispatch and no shared historical authorization."""
import argparse
import getpass
import hashlib
import importlib.metadata
import json
import os
import sys
import warnings
from pathlib import Path
from subprocess import CalledProcessError, check_output
from uuid import UUID, uuid4

import pytest

from backend.agents.provider import CANDIDATE_MODEL, OpenAIProvider
from backend.config import Settings
from backend.supabase import local_supabase_origin

from .runner import append, load_manifest, run_cases

ROOT = Path(__file__).resolve().parents[2]
LOCK = Path(__file__).with_name("readiness-lock.json")
CONTROL = ROOT / ".venv" / "stage67b4-control"
FIXTURE = "tests/test_local_supabase_b4_evaluation.py::test_b4_fixture_cohort"
PHRASE = "AUTHORIZE TRAVELMIND STAGE 6.7B.4 LIVE"
RATES = {"input": "0.75", "cached_input": "0.075", "output": "4.50"}
TUNING_ENV = ("TRAVELMIND_GEONAMES_PARQUET", "TRAVELMIND_PLANNING_SOLVER_SECONDS",
              "TRAVELMIND_RECOMMENDATION_CANDIDATE_LIMIT")


def sha(path):
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def binding():
    paths = sorted({*ROOT.glob("backend/**/*.py"), *ROOT.glob("supabase/migrations/*.sql"),
                    *ROOT.glob("evaluation/agent_stage67b4/*.py"), *ROOT.glob("evaluation/agent_stage67b3/cases.json"),
                    *ROOT.glob("evaluation/agent_stage67a/run.py"), *ROOT.glob("evaluation/agent_stage67a/r1_evaluation.py"),
                    *ROOT.glob("tests/*.py"), *ROOT.glob("requirements*.txt"),
                    *ROOT.glob("pyproject.toml"), *ROOT.glob("pytest.ini"), *ROOT.glob("supabase/config.toml"),
                    Path(__file__).with_name("cases.json"), Settings().geonames_path})
    manifest = load_manifest()
    return {"branch": check_output(["git", "branch", "--show-current"], cwd=ROOT, text=True).strip(),
            "head": check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
            "model": manifest["model"], "reasoning": manifest["reasoning"], "budget": manifest["budget"],
            "rates_per_million_usd": RATES, "input_count_billing": "unknown",
            "python": sys.version, "installed": dict(sorted(
                (dist.metadata["Name"], dist.version) for dist in importlib.metadata.distributions() if dist.metadata["Name"])),
            "sha256": {p.relative_to(ROOT).as_posix(): sha(p) for p in paths}}


def verify_lock():
    if json.loads(LOCK.read_bytes()) != binding():
        raise ValueError("The B.4 frozen inputs changed. Stop for owner review.")
    return sha(LOCK)


def read_authorization():
    locked = verify_lock()
    auth = CONTROL / "owner-authorization.json"
    if not auth.is_file():
        raise ValueError("Explicit B.4 owner authorization is required.")
    value = json.loads(auth.read_bytes())
    UUID(value["authorization_id"])
    if set(value) != {"authorization_id", "confirmation", "lock_sha256"} or (value["confirmation"], value["lock_sha256"]) != (PHRASE, locked):
        raise ValueError("The B.4 authorization does not bind the frozen inputs.")
    return value


def verify_authorization():
    if (CONTROL / "consumed.json").exists():
        raise ValueError("The B.4 dispatch is already consumed. Stop for owner review.")
    return read_authorization()


def dispatch_identity(directory, authorization):
    return {"authorization_id": authorization["authorization_id"], "lock_sha256": authorization["lock_sha256"],
            "output_directory": directory.name}


def reserve(directory, expected):
    latest = verify_authorization()
    if latest != expected:
        raise ValueError("The B.4 authorization changed during fixture setup.")
    with (CONTROL / "consumed.json").open("x", encoding="utf-8") as handle:
        json.dump(dispatch_identity(directory, latest), handle)
        handle.flush()
        os.fsync(handle.fileno())


class FixtureBridge:
    def __init__(self, callback):
        self.callback = callback

    def pytest_configure(self, config):
        config.b4_owner_dispatch = self.callback


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--check", action="store_true", help="Read-only frozen-input verification")
    modes.add_argument("--authorize", action="store_true", help="Future owner review and explicit confirmation")
    modes.add_argument("--live", action="store_true", help="Future one-use authorized evaluation")
    args = parser.parse_args()
    if not (args.check or args.authorize or args.live):
        parser.error("No dispatch by default. Use --check for offline verification.")
    try:
        if args.check:
            print(f"B.4 lock verified offline: {verify_lock()}")
            return 0
        if not sys.stdin.isatty():
            raise ValueError("Use an interactive owner terminal.")
        if args.authorize:
            lock_digest = verify_lock()
            if (CONTROL / "consumed.json").exists():
                raise ValueError("The B.4 dispatch is already consumed.")
            print(f"Frozen review digest: {lock_digest}")
            print("Up to 63 generations and 63 input-count attempts. Generation estimate up to USD 0.6048; input-count billing unknown.")
            print("Confirm only after separate owner approval and a fresh verification of rates and the frozen report.")
            if input(f"Type {PHRASE}: ") != PHRASE:
                raise ValueError("The explicit B.4 phrase did not match.")
            CONTROL.mkdir(parents=True, exist_ok=True)
            path = CONTROL / "owner-authorization.json"
            with path.open("x", encoding="utf-8") as handle:
                json.dump({"authorization_id": str(uuid4()), "confirmation": PHRASE, "lock_sha256": lock_digest}, handle)
                handle.flush()
                os.fsync(handle.fileno())
            return 0
        authorization = verify_authorization()
        if any(name in os.environ for name in (*TUNING_ENV, "PYTEST_ADDOPTS", "PYTEST_PLUGINS",
                                                "TRAVELMIND_AGENT_ALLOW_LIVE", "OPENAI_API_KEY")):
            raise ValueError("Clear inherited agent, pytest and planning override variables before using masked entry.")
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            credential = getpass.getpass("OpenAI API key (masked): ").strip()
        if not credential:
            raise ValueError("A credential is required in the owner terminal.")

        async def dispatch(settings, paths, owner, reference, snapshot, protected_secrets):
            if local_supabase_origin(settings.supabase_url) != Settings().supabase_url:
                raise ValueError("The fixture is not on the reviewed local Supabase gateway.")
            directory = CONTROL / f"run-{uuid4()}"
            directory.mkdir(exist_ok=False)
            print(f"B.4 evidence directory: {directory}")

            def before_dispatch():
                reserve(directory, authorization)
                os.environ["OPENAI_API_KEY"] = credential
                os.environ["TRAVELMIND_AGENT_ALLOW_LIVE"] = "1"

            def before_case():
                if (read_authorization() != authorization or json.loads((CONTROL / "consumed.json").read_bytes())
                        != dispatch_identity(directory, authorization)):
                    raise ValueError("The B.4 execution identity changed.")

            try:
                summary = await run_cases(directory, settings, paths, owner, reference, snapshot,
                                          lambda _case, budget: OpenAIProvider(CANDIDATE_MODEL, budget, authorize_live=True),
                                          before_dispatch=before_dispatch, before_case=before_case, rates=RATES,
                                          protected_secrets=(*protected_secrets, credential))
                append(directory / "launcher-status.jsonl", {"completed": summary["completed"], "stopped": summary["stopped"]})
                return summary
            except Exception:
                append(directory / "launcher-status.jsonl", {"failure": "fixture_or_execution_failure", "owner_review_required": True})
                raise RuntimeError("B.4 stopped. Preserve the evidence directory.") from None
            finally:
                os.environ.pop("OPENAI_API_KEY", None)
                os.environ.pop("TRAVELMIND_AGENT_ALLOW_LIVE", None)

        flags = ("TRAVELMIND_RUN_SUPABASE_INTEGRATION", "PYTEST_DISABLE_PLUGIN_AUTOLOAD")
        prior = {name: os.environ.get(name) for name in flags}
        os.environ["TRAVELMIND_RUN_SUPABASE_INTEGRATION"] = "1"
        os.environ["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
        try:
            return int(pytest.main(["-q", "-s", "--tb=no", FIXTURE], plugins=[FixtureBridge(dispatch)]))
        finally:
            for name, value in prior.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value
    except (ValueError, OSError, KeyError, EOFError, getpass.GetPassWarning, CalledProcessError):
        print("B.4 gate refused execution. Check the frozen inputs, owner authorization and terminal configuration.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
