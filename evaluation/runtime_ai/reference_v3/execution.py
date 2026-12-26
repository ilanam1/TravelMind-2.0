"""Approval-gated continuation using a distinctly seeded v3 journal."""

from contextlib import closing
from dataclasses import asdict
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory

from evaluation.chunking_readiness.embedding_r3.storage import execution_lock
from evaluation.evidence_validation import adjudication as a, routing as route
from .. import __main__ as v1, interpretation_v2, recovery, successor as v2
from ..provider import HTTPTransport, Journal, MODEL, Provider, ProviderError, check, encoded, strict_json
from . import assessment, pilot

STATES = {"assessed","not_assessed","semantic_rejected"}
OUTPUT_ERRORS = {"structured_response_incomplete_or_wrong_model","unexpected_structured_output",
                 "provider_refusal_or_invalid_output","duplicate_json_key","nonfinite_json_constant",
                 "malformed_json"}


def paths(root):
    return root/"pilot_successor_v3.sqlite",root/"successor_v3_initialized.json"


def lineage(pin):
    return dict(v3_manifest_sha256=pin,v2_manifest_sha256=pilot.PREVIOUS["plan"],
                v2_ledger_sha256=pilot.PREVIOUS["ledger"],v1_ledger_sha256=recovery.LEDGER_PIN)


def verify_journal(db, pin, rows, operations, limits):
    check(db.execute("pragma quick_check").fetchall()==[("ok",)],"v3_journal_integrity_failure")
    check(db.execute("select binding from parent_v2").fetchall()==[(encoded(lineage(pin)),)],
          "v3_journal_parent_changed")
    v2.validate_state(db,pin,rows,operations,limits)
    counts = {}
    steps = db.execute("select case_id,phase,endpoint,key from step order by endpoint desc")
    for case,phase,endpoint,key in steps:
        attempts = db.execute("select n,state,input,output,result from attempt where key=? order by n",(key,)).fetchall()
        for index,(n,state,cap,out,raw) in enumerate(attempts,1):
            check(n==index and n<=pilot.attempt_cap(case),"v3_retry_limit_exceeded")
            check(state in ("complete","provider_rate_limited"),"v3_ambiguous_or_unreconciled_attempt")
            if endpoint=="responses":
                check(cap==counts.get((case,phase),-8193)+64,"v3_generation_count_binding_differs")
            if state=="complete":
                check(index==len(attempts) and isinstance(raw,str),"v3_completed_attempt_inconsistent")
                body = strict_json(raw)
                check(isinstance(body,dict) and encoded(body)==raw,"v3_stored_response_inconsistent")
                if endpoint=="responses/input_tokens":
                    count = body.get("input_tokens")
                    check(type(count) is int and 0<count<=8128,"v3_stored_provider_input_count_invalid")
                    counts[case,phase] = count
                else:
                    usage = body.get("usage")
                    check(isinstance(usage,dict) and all(type(usage.get(k)) is int and 0<=usage[k]<=limit
                          for k,limit in (("input_tokens",cap),("output_tokens",out))),
                          "v3_stored_usage_outside_reservation")
            else:
                check(raw is None,"v3_failed_attempt_contains_response")
    for case,raw in db.execute("select id,result from cases"):
        result = strict_json(raw)
        state = result.get("status")
        check(state in STATES and ("decision" in result),"v3_case_receipt_invalid")
        stored = completed_assessment(db,case)
        if state=="not_assessed":
            check(stored is None and result["decision"]["route"]!=route.LOCAL,
                  "unexpected_not_assessed_receipt")
        else:
            check(stored is not None and result.get("assessment_receipt")==stored[0],
                  "v3_case_assessment_receipt_changed")
        if state=="semantic_rejected":
            check(result["decision"]["route"]==route.WEB and not result["decision"]["sufficient_evidence_ids"]
                  and result["decision"]["diagnostic"],"v3_rejection_receipt_invalid")


def seed(root, pin, rows, limits):
    db_path, marker = paths(root)
    check(not db_path.exists() and not marker.exists(),"v3_already_initialized_or_interrupted")
    with TemporaryDirectory(dir=root) as tmp:
        staged = Path(tmp)/"seeded.sqlite"
        with closing(sqlite3.connect(staged)) as db:
            Journal(db,pin,limits,None)
            with db:
                db.execute("create table origin(plan text, ledger text)")
                db.execute("insert into origin values (?,?)",(recovery.PLAN_PIN,recovery.LEDGER_PIN))
                db.execute("create table parent_v2(binding text)")
                db.execute("insert into parent_v2 values (?)",(encoded(lineage(pin)),))
                db.execute("""create table step(case_id text, phase text, endpoint text, key text unique,
                           primary key(case_id,phase,endpoint))""")
                db.executemany("""insert into attempt values
                               (:key,:n,:endpoint,:state,:input,:output,:cost,:result)""",rows)
            verify_journal(db,pin,rows,{},limits)
        a.freeze(marker,lineage(pin))
        staged.rename(db_path)


def completed_assessment(db,case):
    record = db.execute("""select step.key,attempt.result from step join attempt using(key)
                          where case_id=? and phase='assessment' and step.endpoint='responses'
                          and attempt.state='complete'""",(case,)).fetchone()
    if record:
        key,raw = record
        return (dict(request_key=key,response_sha256=recovery.hash_text(raw)),strict_json(raw))
    return None


def provider_for(db, journal, case, phase, historical_keys, d01, gate=None):
    def send(request_case, endpoint, payload, cap, out=0):
        if gate:
            gate()
        check(endpoint in ("responses","responses/input_tokens") and request_case==case
              and 0<cap<=8192 and out==(0 if endpoint=="responses/input_tokens"
                                        else 900 if phase=="interpretation" else 3000),
              "v3_dispatch_scope_differs")
        if phase=="assessment":
            measured = pilot.verify_local_payload(payload)
            if case==recovery.CASE:
                check(measured==d01[endpoint],"d01_repaired_payload_differs_from_approved")
        key = recovery.hash_text(encoded([case,endpoint,payload]))
        check(key not in historical_keys,"historical_dispatch_key_reused")
        with db:
            db.execute("insert or ignore into step values (?,?,?,?)",(case,phase,endpoint,key))
            check(db.execute("select key from step where case_id=? and phase=? and endpoint=?",
                             (case,phase,endpoint)).fetchone()==(key,),"v3_payload_changed_on_resume")
        return journal.send(case,endpoint,payload,cap,out)

    return Provider(send,case)


def assess_case(db, case, plan, local, assessor):
    # Source integrity errors invalidate the execution state and must precede dispatch.
    pilot.evidence(local,plan.query)
    try:
        decision = route.assess_local(plan.query,local,assessor)
    except ProviderError as error:
        stored = completed_assessment(db,case)
        if not stored or stored[1].get("model")!=MODEL or not (
                isinstance(error,assessment.SemanticRejection) or str(error) in OUTPUT_ERRORS):
            raise
        # Assess without semantic scores so we keep real provenance and mandatory current topics.
        decision = route.assess_local(plan.query,local)
        decision.update(route=route.WEB, diagnostic=str(error), sufficient_evidence_ids=[],joint_evidence_ids=[])
        decision["reasons"] = list(dict.fromkeys(["semantic_assessment_rejected",*decision["reasons"]]))
        status, details = "semantic_rejected", []
    else:
        stored = completed_assessment(db,case)
        status, details = ("assessed" if stored else "not_assessed"),assessor.details
    return dict(status=status,decision=decision,claim_assessment=details,
                assessment_receipt=stored[0] if stored else None)


def continue_cases(db, pin, rows, manifest, file, approval, engine, registry, restored,
                   queries, vectors, d01, transport):
    limits, operations = manifest["limits"],manifest["operations"]
    verify_journal(db,pin,rows,operations,limits)
    prior = {row["key"] for row in rows}
    for pair in v1.SAMPLE:
        v1.approval(file,approval)
        case = "/".join(pair)
        if db.execute("select 1 from cases where id=?",(case,)).fetchone():
            continue
        journal = Journal(db,pin,limits | {"attempts_per_request":pilot.attempt_cap(case)},transport)
        query = queries[pair]
        def gate():
            v1.approval(file,approval)
        plan = restored if case==recovery.CASE else interpretation_v2.understand(
            provider_for(db,journal,case,"interpretation",prior,d01,gate),query.original,
            registry,required_current=pilot.current_topics(pair[0]))
        local = pilot.retrieval(engine,plan,query,vectors[pair])
        assessor = assessment.Assessor(provider_for(db,journal,case,"assessment",prior,d01,gate),plan)
        result = assess_case(db,case,plan,local,assessor)
        result["interpretation_origin"] = plan.interpretation_origin
        result["plan"] = asdict(plan) | {"destinations":[m.model_dump() for m in plan.destinations],
                                        "named_entities":[e.model_dump() for e in plan.named_entities]}
        with db:
            db.execute("insert into cases values (?,?)",(case,encoded(result)))
        verify_journal(db,pin,rows,operations,limits)
        print(f"{case}: {result['status']}",flush=True)


def authorized(mode, approval, file, rows, engine, registry, restored, queries, vectors, d01):
    v1.approval(file,approval)
    pin, manifest = a.digest(file),a.review.read(file)
    root = v2.STATE
    with execution_lock(root/"successor_v3.lock.sqlite"):
        if mode=="initialize":
            seed(root,pin,rows,manifest["limits"])
            return
        db_path, marker = paths(root)
        check(db_path.is_file() and marker.is_file() and a.review.read(marker)==lineage(pin),
              "v3_initialization_marker_or_journal_missing")
        try:
            with closing(sqlite3.connect(db_path.resolve().as_uri()+"?mode=rw",uri=True)) as db:
                continue_cases(db,pin,rows,manifest,file,approval,engine,registry,restored,
                               queries,vectors,d01,HTTPTransport())
        except sqlite3.Error:
            raise ProviderError("v3_journal_unreadable_or_inconsistent") from None
