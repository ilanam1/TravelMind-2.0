"""Offline replay and exact binding for the one completed v1 interpretation."""

from dataclasses import asdict
from hashlib import sha256
from pathlib import Path
import sqlite3

from evaluation.evidence_validation import adjudication as a
from . import service as v1
from .interpretation_v2 import InterpretationV2, bind
from .provider import Provider, ProviderError, check, encoded, strict_json

ROOT = Path(__file__).resolve().parent
PLAN = ROOT / "artifacts_v1/pilot_manifest.json"
APPROVAL = a.HERE.parent.parent / "owner_runtime_ai_approval.json"
LEDGER = ROOT / "live_state/pilot.sqlite"
PLAN_PIN = "106c9d5037a0e3fbeca4a7d4a4b7770e57ec331432f83b81b4bde0d8df233513"
APPROVAL_PIN = "17f1e3dd9d093446eec11091078c1657d85dc8abd8b50c717575f4f5db405bf2"
LEDGER_PIN = "39c37822ee4c5ee4e2aab5207af098ad19d9d28e81ce8c9dd4538ce128491a6d"
CASE = "D01/en"
POLICY = "travelmind.runtime-ai-checkpoint-recovery/1"
REQUESTS = {
    "responses/input_tokens": ("a18788b23886b5a178b1655553de7b743f0de2c49ee8f8e0a87da2a20861abee",
                              "71944269666453d2b3402cfaad07c22637f8115890f8296b2b2d9dc64ae68c20"),
    "responses": ("9787681ce8a06099ed83b7bd814767876f326439d5cde0dcb2058ab662e0e9f2",
                  "e53475a10dbb78555035d1d13038def617ce730c75fa3cf636afbfa3c866b92d"),
}


def hash_text(text):
    return sha256(text.encode()).hexdigest()


def original_inputs():
    from contextlib import closing
    paths = {"plan": PLAN, "approval": APPROVAL, "ledger": LEDGER}
    pins = {name:a.digest(path) for name, path in paths.items()}
    check(pins == {"plan":PLAN_PIN, "approval":APPROVAL_PIN, "ledger":LEDGER_PIN},
          "original_execution_fingerprint_changed")
    plan = a.review.read(PLAN)
    check(all(a.digest(ROOT / name) == pin for name, pin in plan["implementation"].items()),
          "original_implementation_changed")
    with closing(sqlite3.connect(LEDGER.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        check(db.execute("select pin from run").fetchall() == [(PLAN_PIN,)] and
              db.execute("select count(*) from cases").fetchone() == (0,), "original_pilot_state_changed")
        db.row_factory = sqlite3.Row
        rows = [dict(row) for row in db.execute("select * from attempt order by rowid")]
    receipts(rows)
    return plan, pins, rows


def receipts(rows):
    check(len(rows) == 2 and {r["endpoint"] for r in rows} == REQUESTS.keys(), "original_attempt_set_changed")
    bound = {}
    for r in rows:
        k, digest = REQUESTS[r["endpoint"]]
        check(r["key"] == k and r["state"] == "complete" and r["n"] == 1 and
              isinstance(r["result"], str) and hash_text(r["result"]) == digest,
              "original_response_or_request_binding_changed")
        bound[r["endpoint"]] = {key:value for key,value in r.items() if key != "result"} | {"result_sha256": digest}
    return bound


def replay(case, original, plan, rows):
    approved = plan["approved_public_inputs"][0]
    check(case == CASE and case == f'{approved["intent"]}/{approved["language"]}' and
          hash_text(original) == approved["query_sha256"], "recovery_case_or_question_changed")
    receipts(rows)
    by_key = {row["key"]:row for row in rows}
    def local_send(attempt_case, endpoint, payload, input_cap, output_cap=0):
        key = hash_text(encoded([attempt_case, endpoint, payload]))
        row = by_key.get(key)
        check(row and (row["endpoint"],row["input"],row["output"]) == (endpoint,input_cap,output_cap),
              "recovery_payload_or_reservation_changed")
        return strict_json(row["result"])
    return Provider(local_send,case)


def make_recovery(case, original, plan, rows, registry):
    provider = replay(case, original, plan, rows)
    try:
        v1.understand(provider, original, registry)
    except ProviderError as error:
        check(str(error) == "unbound_query_interpretation", "unexpected_original_execution_result")
    else:
        raise ProviderError("original_rejection_not_reproduced")
    raw = v1.response(provider,v1.Interpretation,v1.QUERY_PROMPT,{"original":original})
    # Exact, single-response repair. The general v2 parser has no place-specific rules.
    check([m.model_dump() for m in raw.mentions] == [
        {"span":"Roman Baths", "name":"Roman Baths", "scope":"settlement", "country":"England"},
        {"span":"Bath, England", "name":"Bath", "scope":"settlement", "country":"England"}],
        "unexpected_original_interpretation")
    derived = InterpretationV2.model_validate(raw.model_dump() | {
        "mentions":[dict(span="Bath, England",lookup_span="Bath",display_name="Bath",scope="settlement",
                         country_name_span=None, country_code="GB", region_span="England")],
        "entities":[dict(span=text,display_name=text,kind="attraction" if text=="Roman Baths" else "other")
                    for text in raw.entities]})
    resolved = bind(derived, original, registry, origin="locally_recovered_provider_output")
    region = registry.resolve("England", "region").targets
    check(resolved.query.destination_ids == (("settlement","2656173"),) and
          resolved.context.targets[0].country == "GB" and not resolved.query.clarification_reason
          and resolved.query.original == original and resolved.intent == raw.intent
          and resolved.components == tuple(raw.components)
          and len(region) == 1 and region[0].identifier == "10972", "recovered_registry_evidence_changed")
    count, generation = (strict_json(next(r["result"] for r in rows if r["endpoint"]==e)) for e in REQUESTS)
    receipt = dict(version=POLICY, original_plan_sha256=PLAN_PIN, original_ledger_sha256=LEDGER_PIN,
        original_approval_sha256=APPROVAL_PIN, case=case, original_question_sha256=hash_text(original),
        provider_receipts=receipts(rows), generation_id=generation["id"], generation_usage=generation["usage"],
        counted_input_tokens=count["input_tokens"], raw_model_outcome="unbound_query_interpretation",
        raw_interpretation=raw.model_dump(), derived_interpretation=derived.model_dump(),
        registry=dict(settlement=asdict(resolved.context.targets[0]), region=asdict(region[0]),
                      relationship="accepted tourism hierarchy"),
        origin=resolved.interpretation_origin, additional_requests=0, additional_reservations=0)
    return receipt, resolved


def admit_recovery(artifact, case, question, plan, rows, registry):
    receipt, recovered = make_recovery(case, question, plan, rows, registry)
    check(artifact == receipt, "recovery_artifact_changed")
    return recovered
