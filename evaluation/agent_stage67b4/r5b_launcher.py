"""One-use owner-terminal launcher for the six-case R5B development cohort."""

import argparse
import getpass
import hashlib
import json
import os
import sys
import warnings
from types import SimpleNamespace
from uuid import UUID, uuid4

from backend.agents.tools import TripTools
from backend.config import Settings

from . import r4_cohort_launcher as r4
from .launcher import FIXTURE, RATES, ROOT, TUNING_ENV, binding, sha
from .r2_input_count_launcher import write_once
from .r5b_scoring import MANIFEST, load_manifest, score, summarize

CONTROL = ROOT / ".venv" / "stage67b4b-r5b-control"
LOCK = MANIFEST.with_name("r5b-readiness-lock.json")
PHRASE = "AUTHORIZE TRAVELMIND R5B ONE SIX-CASE COHORT"


def build_binding(manifest_path, read_manifest, phrase, *related):
    current = binding()
    inputs = {key: current[key] for key in ("branch", "head", "python", "installed", "sha256")}
    for path in (manifest_path, *related):
        inputs["sha256"][path.relative_to(ROOT).as_posix()] = sha(path)
    tools = TripTools(None, None, SimpleNamespace(preview=None, preview_changes=None)).definitions()
    if [tool["name"] for tool in tools] != ["get_current_itinerary", "search_trip_pois", "preview_trip_changes"]:
        raise ValueError("Unexpected model-facing registry.")
    manifest = read_manifest()
    return {"inputs": inputs, "tools": tools, "contract": {k: manifest[k] for k in
            ("model", "reasoning", "budget", "count_threshold", "retries", "acceptance", "routing_policy")},
            "rates_per_million": RATES, "count_billing": "unknown", "fixture": FIXTURE,
            "local_supabase": Settings().supabase_url, "confirmation": phrase}


def frozen_inputs():
    return build_binding(MANIFEST, load_manifest, PHRASE, MANIFEST.with_name("r5a-development-proposal.json"))


def verify_lock():
    data = LOCK.read_bytes()
    if json.loads(data) != frozen_inputs():
        raise ValueError("R5B frozen inputs changed.")
    return hashlib.sha256(data).hexdigest()


def authorize(confirmation, digest, *, control=None, phrase=None, check=None):
    control = CONTROL if control is None else control
    phrase = PHRASE if phrase is None else phrase
    if confirmation != phrase or (check or verify_lock)() != digest or (control / "consumed.json").exists():
        raise ValueError("R5B confirmation refused.")
    control.mkdir(parents=True, exist_ok=True)
    write_once(control / "owner-authorization.json",
               {"authorization_id": str(uuid4()), "confirmation": phrase, "lock_sha256": digest})


def read_authorization(*, control=None, phrase=None, check=None):
    control = CONTROL if control is None else control
    digest = (check or verify_lock)()
    record = json.loads((control / "owner-authorization.json").read_bytes())
    if not isinstance(record, dict) or not isinstance(record.get("authorization_id"), str):
        raise ValueError("Invalid R5B authorization identity.")
    UUID(record["authorization_id"])
    if record != {"authorization_id": record["authorization_id"], "confirmation": phrase or PHRASE, "lock_sha256": digest}:
        raise ValueError("Invalid R5B authorization binding.")
    return record


def verify_authorization():
    if (CONTROL / "consumed.json").exists():
        raise ValueError("R5B dispatch already consumed.")
    return read_authorization()


def make_dispatch(directory, authorization, credential, transport_factory, *, rehearsal=False):
    return r4.make_dispatch(directory, authorization, credential, transport_factory, control=CONTROL,
                            read_gate=read_authorization, runner_options={"manifest_loader": load_manifest,
                            "scorer": score, "summarizer": summarize, "rehearsal": rehearsal})


def owner_main(label, phrase, check, authorize_owner, verify_owner, launch_owner):
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    for mode in ("check", "authorize", "live"):
        modes.add_argument("--" + mode, action="store_true")
    args = parser.parse_args()
    try:
        if args.check:
            print(f"{label} lock verified offline {check()}")
            return 0
        if not sys.stdin.isatty():
            raise ValueError("Use an interactive owner terminal.")
        if args.authorize:
            digest = check()
            print(f"{label} lock {digest}. Up to 18 counts and 18 generations. Count billing unknown.")
            authorize_owner(input(f"Confirm only after separate approval and rate verification. Type {phrase}\n"), digest)
            return 0
        record = verify_owner()
        if any(name in os.environ for name in (*TUNING_ENV, "OPENAI_API_KEY", "TRAVELMIND_AGENT_ALLOW_LIVE",
                                                "PYTEST_ADDOPTS", "PYTEST_PLUGINS")):
            raise ValueError("Inherited environment overrides are present.")
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            credential = getpass.getpass("OpenAI API key (masked): ").strip()
        if not credential:
            raise ValueError("Credential required.")
        return launch_owner(record, credential)
    except Exception:
        print(f"{label} stopped. Check the frozen lock, authorization, terminal settings and any evidence.", file=sys.stderr)
        return 2


def main():
    return owner_main("R5B", PHRASE, verify_lock, authorize, verify_authorization,
                      lambda record, credential: r4.launch(record, credential, control=CONTROL,
                                                           dispatcher=make_dispatch, label="R5B"))


if __name__ == "__main__":
    raise SystemExit(main())
