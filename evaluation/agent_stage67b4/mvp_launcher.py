"""One-use terminal launcher for the MVP outcome evaluation."""

import hashlib
import json

from . import r4_cohort_launcher as r4, r5b_launcher as r5b
from .launcher import ROOT
from .mvp_scoring import MANIFEST, load_manifest, score, summarize

CONTROL = ROOT / ".venv" / "stage67b4b-mvp-control"
LOCK = MANIFEST.with_name("mvp-readiness-lock.json")
PHRASE = "AUTHORIZE TRAVELMIND MVP ONE SIX-CASE COHORT"


def frozen_inputs():
    return r5b.build_binding(MANIFEST, load_manifest, PHRASE, r5b.MANIFEST, r5b.LOCK)


def verify_lock():
    raw = LOCK.read_bytes()
    if json.loads(raw) != frozen_inputs():
        raise ValueError("MVP evaluation inputs changed.")
    return hashlib.sha256(raw).hexdigest()


def authorize(confirmation, digest):
    r5b.authorize(confirmation, digest, control=CONTROL, phrase=PHRASE, check=verify_lock)


def read_authorization():
    return r5b.read_authorization(control=CONTROL, phrase=PHRASE, check=verify_lock)


def verify_authorization():
    if (CONTROL / "consumed.json").exists():
        raise ValueError("MVP evaluation already consumed.")
    return read_authorization()


def make_dispatch(directory, authorization, credential, transport_factory, *, rehearsal=False):
    return r4.make_dispatch(directory, authorization, credential, transport_factory, control=CONTROL,
                            read_gate=read_authorization, reasoning=load_manifest()["reasoning"],
                            runner_options={"manifest_loader": load_manifest, "scorer": score,
                                            "summarizer": summarize, "rehearsal": rehearsal})


def main():
    return r5b.owner_main("MVP", PHRASE, verify_lock, authorize, verify_authorization,
                          lambda record, credential: r4.launch(record, credential, control=CONTROL,
                                                               dispatcher=make_dispatch, label="MVP"))


if __name__ == "__main__":
    raise SystemExit(main())
