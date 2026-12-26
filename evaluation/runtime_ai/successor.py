"""Offline successor verification and separately authorized pilot continuation."""

import argparse
from contextlib import closing
from dataclasses import asdict
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory

from evaluation.chunking_readiness.embedding_r3.storage import execution_lock
from evaluation.evidence_validation import adjudication as a, routing as route
from evaluation.geographic_hybrid import __main__ as g
from . import __main__ as v1, interpretation_v2 as interpretation, recovery
from .provider import HTTPTransport, Journal, Provider, ProviderError, RATES, check, encoded
from .service import Assessor, retrieve

OUT = recovery.ROOT / "successor_v2"
STATE = recovery.ROOT / "live_state"
SUCCESSOR = "travelmind.runtime-ai-pilot/2"
COLUMNS = ("requests", "input_tokens", "output_tokens", "nanodollars", "embedding_requests")


def reserved(rows):
    return dict(requests=len(rows), input_tokens=sum(r["input"] for r in rows),
                output_tokens=sum(r["output"] for r in rows), nanodollars=sum(r["cost"] for r in rows),
                embedding_requests=sum(r["endpoint"] == "embeddings" for r in rows))


def operations(plan):
    return {f'{r["intent"]}/{r["language"]}':
            ["assessment"] if f'{r["intent"]}/{r["language"]}' == recovery.CASE
            else ["interpretation", "assessment"] for r in plan["approved_public_inputs"]}


def budget(plan, rows):
    limits = plan["limits"]
    previous = reserved(rows)
    remaining = {k:limits[k] - previous[k] for k in COLUMNS}
    stages = [stage for steps in operations(plan).values() for stage in steps]
    attempts = limits["attempts_per_request"]
    requests = 2 * len(stages) * attempts  # Per stage, one count plus one generation.
    estimated_input = 8192 * requests
    estimated_output = sum(900 if p=="interpretation" else 3000 for p in stages) * attempts
    projected = dict(requests=requests, input_tokens=estimated_input, output_tokens=estimated_output,
                     nanodollars=estimated_input * RATES["responses"][0]
                     + estimated_output * RATES["responses"][1], embedding_requests=0)
    spare = {name:remaining[name]-projected[name] for name in COLUMNS}
    accounted = dict(existing=previous, headroom=remaining, maximum_remaining_work=projected,
                     spare_after_worst_case=spare, cumulative_limits=limits, fits=all(v >= 0 for v in spare.values()))
    return accounted


def setup(plan, pins, rows, query, registry):
    artifacts = OUT
    artifacts.mkdir(exist_ok=True)
    receipt, restored = recovery.make_recovery(recovery.CASE, query.original, plan, rows, registry)
    accounting = budget(plan, rows)
    check(accounting["fits"], "successor_work_exceeds_original_limits")
    a.freeze(artifacts / "recovered_d01_en.json", receipt)
    a.freeze(artifacts / "budget.json", accounting)
    a.freeze(artifacts / "preservation.json", dict(original=pins, retained_requests=recovery.receipts(rows),
              historical_pins=plan["pins"], actual_usage=receipt["generation_usage"],
              counting_input_tokens=receipt["counted_input_tokens"], additional_requests=0,
              additional_reservations=0, historical_completed_cases=0))
    derived = dict(version=SUCCESSOR, original=pins, model=plan["model"],
        embedding_model_fingerprint=plan["embedding_model_fingerprint"],
        approved_public_inputs=plan["approved_public_inputs"], operations=operations(plan),
        limits=plan["limits"], prices_nanodollars_per_token=plan["prices_nanodollars_per_token"],
        query_schema=interpretation.VERSION, query_prompt=interpretation.PROMPT_VERSION,
        recovery_policy=recovery.POLICY,
        files={name:a.digest(artifacts/name) for name in
               ("recovered_d01_en.json","budget.json","preservation.json")},
        implementation={p.name:a.digest(p) for p in sorted(recovery.ROOT.glob("*.py"))})
    file = artifacts / "pilot_manifest_v2.json"
    a.freeze(file, derived)
    a.freeze(artifacts / "approval_template_v2.json", dict(owner_approved=False, plan_sha256=a.digest(file),
        verified_standard_terms=False, price_verified_on=None))
    return restored


def admitted(plan, pins, rows, query, registry):
    file = OUT / "pilot_manifest_v2.json"
    candidate = a.review.read(file)
    check(candidate["version"] == SUCCESSOR and candidate["original"] == pins
          and candidate["model"] == plan["model"]
          and candidate["embedding_model_fingerprint"] == plan["embedding_model_fingerprint"]
          and candidate["limits"] == plan["limits"] and candidate["operations"] == operations(plan)
          and candidate["approved_public_inputs"] == plan["approved_public_inputs"]
          and candidate["prices_nanodollars_per_token"] == plan["prices_nanodollars_per_token"]
          and candidate["query_schema"] == interpretation.VERSION and candidate["query_prompt"] == interpretation.PROMPT_VERSION
          and candidate["recovery_policy"] == recovery.POLICY
          and candidate["implementation"] == {p.name:a.digest(p) for p in sorted(recovery.ROOT.glob("*.py"))},
          "successor_manifest_binding_changed")
    check(candidate["files"].keys() == {"recovered_d01_en.json","budget.json","preservation.json"}
          and all(a.digest(OUT / name) == pin for name, pin in candidate["files"].items())
          and budget(plan, rows) == a.review.read(OUT/"budget.json") and budget(plan, rows)["fits"],
          "successor_artifact_or_budget_changed")
    restored = recovery.admit_recovery(a.review.read(OUT/"recovered_d01_en.json"), recovery.CASE,
                                     query.original, plan, rows, registry)
    return file, restored


def state_paths(root):
    return root / "pilot_successor_v2.sqlite", root / "successor_v2_initialized.json"


def initialize_state(root, pin, rows, limits):
    """Publish a seeded journal once. The independent marker prevents budget reset on resume."""
    db_path, marker = state_paths(root)
    check(not db_path.exists() and not marker.exists(), "successor_already_initialized_or_interrupted")
    with TemporaryDirectory(dir=root) as temp:
        staged = Path(temp) / "seeded.sqlite"
        with closing(sqlite3.connect(staged)) as db:
            Journal(db, pin, limits, None)
            with db:
                db.execute("""create table origin(plan text, ledger text)""")
                db.execute("insert into origin values (?,?)", (recovery.PLAN_PIN, recovery.LEDGER_PIN))
                db.execute("""create table step(case_id text, phase text, endpoint text, key text unique,
                             primary key(case_id,phase,endpoint))""")
                db.executemany("""insert into attempt values
                    (:key,:n,:endpoint,:state,:input,:output,:cost,:result)""", rows)
            validate_state(db, pin, rows, dict(), limits)
        # A crash before publication leaves the marker and stops future execution for diagnosis.
        a.freeze(marker, dict(successor_sha256=pin, source_ledger_sha256=recovery.LEDGER_PIN))
        staged.rename(db_path)


def validate_state(db, pin, rows, allowed_steps, limits):
    check(db.execute("select pin from run").fetchall() == [(pin,)] and
          db.execute("select plan,ledger from origin").fetchall() == [(recovery.PLAN_PIN,recovery.LEDGER_PIN)],
          "successor_journal_lineage_changed")
    names = ("key","n","endpoint","state","input","output","cost","result")
    current = [dict(zip(names,row)) for row in db.execute("select * from attempt")]
    prefix = {r["key"]:r for r in rows}
    inherited = [r for r in current if r["key"] in prefix]
    check(len(inherited) == len(rows) and {r["key"]:r for r in inherited} == prefix,
          "inherited_reservations_changed")
    by_key = {}
    for case, phase, endpoint, key in db.execute("select * from step"):
        check(case in allowed_steps and phase in allowed_steps[case] and key not in prefix
              and endpoint in ("responses", "responses/input_tokens"), "unexpected_successor_dispatch_step")
        by_key[key] = (phase,endpoint)
    for row in current:
        if row["key"] not in prefix:
            phase, endpoint = by_key.get(row["key"], (None,None))
            check(row["endpoint"] == endpoint and
                  1 <= row["n"] <= limits["attempts_per_request"], "unexpected_successor_attempt")
            in_rate, out_rate = RATES[row["endpoint"]]
            expected_output = 0 if endpoint=="responses/input_tokens" else 900 if phase=="interpretation" else 3000
            check(0 < row["input"] <= 8192 and row["output"] == expected_output and
                  (endpoint!="responses/input_tokens" or row["input"]==8192) and
                  row["cost"] == in_rate * row["input"] + out_rate * row["output"], "invalid_successor_reservation")
    check(all(total <= limits[name] for name,total in reserved(current).items()), "cumulative_budget_exhausted")
    check(all(case in allowed_steps for case, in db.execute("select id from cases")), "unexpected_pilot_case")


def scoped_provider(db, journal, case, phase):
    def send(request_case, endpoint, payload, token_cap, out=0):
        check(request_case == case and endpoint in ("responses/input_tokens","responses") and 0 < token_cap <= 8192
              and out == (0 if endpoint == "responses/input_tokens" else 900 if phase=="interpretation" else 3000),
              "successor_dispatch_scope_differs")
        key = recovery.hash_text(encoded([case, endpoint, payload]))
        check(key not in {data[0] for data in recovery.REQUESTS.values()}, "historical_dispatch_key_reused")
        with db:
            db.execute("insert or ignore into step values (?,?,?,?)", (case,phase,endpoint,key))
            check(db.execute("select key from step where case_id=? and phase=? and endpoint=?",
              (case,phase,endpoint)).fetchone() == (key,), "successor_payload_changed_on_resume")
        return journal.send(case,endpoint,payload,token_cap,out)
    return Provider(send,case)


def run_case(engine, registry, provider, assessor_provider, query, vector, current, recovered=None):
    plan = recovered if recovered is not None else interpretation.understand(
        provider,query.original,registry,required_current=current)
    assessor = Assessor(assessor_provider, plan)
    if plan.query.clarification_reason or plan.query.temporal_intent == "uncertain":
        local = dict(schema="travelmind.local-retrieval/1",context=plan.context,evidence=[])
    else:
        engine.scope(plan.context)
        def cached(text):
            check(text == query.original, "cached_query_scope_differs")
            return query.vector_key, vector
        local = retrieve(engine,plan,cached)
    decision = route.assess_local(plan.query,local,assessor)
    payload = asdict(plan)
    payload["destinations"] = [d.model_dump() for d in plan.destinations]
    payload["named_entities"] = [e.model_dump() for e in plan.named_entities]
    return dict(decision=decision, plan=payload, claim_assessment=assessor.details)


def authorized_execution(mode, args, engine, registry, plan, file, restored, queries, vectors, rows):
    # Approval precedes state initialization as well as dispatch.
    v1.approval(file,args.approval)
    with execution_lock(STATE / "successor_v2.lock.sqlite"):
        limits, allowed_steps, pin = plan["limits"], operations(plan), a.digest(file)
        if mode == "initialize":
            initialize_state(STATE,pin,rows,limits)
            return
        db_path, marker = state_paths(STATE)
        check(db_path.is_file() and marker.is_file() and
              a.review.read(marker) == dict(successor_sha256=pin,source_ledger_sha256=recovery.LEDGER_PIN),
              "successor_checkpoint_missing_or_changed")
        with closing(sqlite3.connect(db_path.resolve().as_uri()+"?mode=rw", uri=True)) as db:
            validate_state(db,pin,rows,allowed_steps,limits)
            journal = Journal(db,pin,limits,HTTPTransport())
            for pair in v1.SAMPLE:
                v1.approval(file,args.approval)
                case = "/".join(pair)
                if db.execute("select 1 from cases where id=?", (case,)).fetchone():
                    continue
                is_recovered = case == recovery.CASE
                current = ({"opening_hours"} if pair[0]=="D09" else
                           {"transport_conditions","weather"} if pair[0]=="D10" else ())
                result = run_case(engine,registry,
                    None if is_recovered else scoped_provider(db,journal,case,"interpretation"),
                    scoped_provider(db,journal,case,"assessment"),
                    queries[pair],vectors[pair],current,restored if is_recovered else None)
                with db:
                    db.execute("insert into cases values (?,?)",(case,encoded(result)))
                validate_state(db,pin,rows,allowed_steps,limits)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command",choices=("prepare","verify","approval-check","initialize","resume"))
    parser.add_argument("--approval",type=Path)
    args = parser.parse_args()
    plan, pins, rows = recovery.original_inputs()
    check(v1.preservation() == plan["pins"], "immutable_evaluation_or_source_evidence_changed")
    g.preflight()
    queries,vectors = g.development_inputs()
    recovered_query = queries["D01","en"]
    check([(q["intent"],q["language"]) for q in plan["approved_public_inputs"]] == list(v1.SAMPLE) and
          all(recovery.hash_text(queries[q["intent"],q["language"]].original) == q["query_sha256"]
              for q in plan["approved_public_inputs"]), "approved_benchmark_query_changed")
    with g.exact.Store() as reader, g.lexical.Retrieval(reader) as adapter:
        engine = g.Hybrid(adapter)
        registry = interpretation.RegistryBindings(engine.geography)
        if args.command == "prepare":
            setup(plan,pins,rows,recovered_query,registry)
        file, restored = admitted(plan,pins,rows,recovered_query,registry)
        if args.command in ("approval-check","initialize","resume"):
            check(args.approval is not None,"explicit_successor_owner_approval_required")
            v1.approval(file,args.approval)
        if args.command in ("initialize","resume"):
            authorized_execution(args.command,args,engine,registry,plan,file,restored,queries,vectors,rows)
    print("Successor bindings verified.")


if __name__ == "__main__":
    try:
        main()
    except ProviderError as error:
        raise SystemExit(str(error)) from None
