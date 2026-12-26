"""Scoped v4 continuation with carried-forward attempts and explicit rejection outcomes."""

from contextlib import closing
from dataclasses import asdict
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory

from evaluation.chunking_readiness.embedding_r3.storage import Blocked, execution_lock
from evaluation.evidence_validation import adjudication as a, routing as route
from .. import __main__ as v1, recovery, successor
from ..provider import HTTPTransport, Journal, MODEL, ProviderError, check, encoded, strict_json
from ..reference_v3 import assessment, execution as v3, pilot
from . import archive, interpretation

HISTORICAL = {recovery.CASE,archive.FAILED}


def operations():
    return {case:[] if case in HISTORICAL else ["interpretation","assessment"]
            for case in ("/".join(pair) for pair in v1.SAMPLE)}


def paths(root):
    return root/"pilot_successor_v4.sqlite",root/"successor_v4_initialized.json"


def lineage(pin):
    return dict(v4_manifest_sha256=pin,**{f"v3_{k}_sha256":v for k,v in archive.PINS.items()})


def fallback(code):
    return dict(schema=route.ROUTE_VERSION,route=route.INSUFFICIENT,
        reasons=["interpretation_rejected"],diagnostic=code,verdicts=[],rejected=[],
        sufficient_evidence_ids=[],joint_evidence_ids=[],semantic_assessor_injected=False,current_topics=[])


def archived_cases(previous):
    result = dict(status="interpretation_rejected",interpretation="rejected",assessment="not_attempted",
        decision=fallback("unbound_query_interpretation_v2"),assessment_receipt=None,
        interpretation_receipt=dict(zip(("request_key","response_sha256"),
                                        archive.STEPS[archive.FAILED,"interpretation","responses"])),
        provenance="archived_v3_rejection_replayed_offline",semantic_route_review="not_applicable")
    return previous | {archive.FAILED:encoded(result)}


def completed(db,case,phase):
    record = db.execute("""select step.key,attempt.result from step join attempt using(key)
        where case_id=? and phase=? and step.endpoint='responses' and attempt.state='complete'""",
        (case,phase)).fetchone()
    if record:
        key,raw = record
        return dict(request_key=key,response_sha256=recovery.hash_text(raw)),strict_json(raw)
    return None


def verify(db,pin,rows,history,allowed,limits):
    check(db.execute("pragma quick_check").fetchall()==[("ok",)] and
          db.execute("select binding from parent_v3").fetchall()==[(encoded(lineage(pin)),)],
          "v4_journal_integrity_or_lineage_changed")
    successor.validate_state(db,pin,rows,allowed,limits)
    counts = {}
    for case,phase,endpoint,key in db.execute("select * from step order by endpoint desc"):
        attempts = db.execute("select n,state,input,output,result from attempt where key=? order by n",(key,)).fetchall()
        for position,(n,state,cap,out,raw) in enumerate(attempts,1):
            check(n==position and state in ("complete","provider_rate_limited"),
                  "v4_ambiguous_or_unreconciled_attempt")
            if endpoint=="responses":
                check(cap==counts.get((case,phase),-8193)+64,"v4_generation_count_binding_differs")
            if state=="provider_rate_limited":
                check(raw is None,"v4_failed_attempt_contains_response")
                continue
            check(position==len(attempts) and isinstance(raw,str),"v4_completed_attempt_inconsistent")
            body = strict_json(raw)
            check(isinstance(body,dict) and encoded(body)==raw,"v4_stored_response_inconsistent")
            if endpoint=="responses/input_tokens":
                count = body.get("input_tokens")
                check(type(count) is int and 0<count<=8128,"v4_stored_provider_input_count_invalid")
                counts[case,phase] = count
            else:
                usage = body.get("usage")
                check(isinstance(usage,dict) and all(type(usage.get(k)) is int and 0<=usage[k]<=limit
                      for k,limit in (("input_tokens",cap),("output_tokens",out))),
                      "v4_stored_usage_outside_reservation")
    cases = dict(db.execute("select id,result from cases"))
    check(all(cases.get(case)==raw for case,raw in history.items()),"v4_inherited_case_changed")
    for case in cases.keys()-history.keys():
        result = strict_json(cases[case])
        parsed,assessed = (completed(db,case,phase) for phase in ("interpretation","assessment"))
        decision = result["decision"]
        status = result["status"]
        check(parsed is not None and result["interpretation_receipt"]==parsed[0]
              and parsed[1].get("model")==MODEL and result["assessment_receipt"]==(assessed[0] if assessed else None)
              and result["semantic_route_review"]=="not_reviewed", "v4_case_receipts_inconsistent")
        if status=="interpretation_rejected":
            check(result["interpretation"]=="rejected" and result["assessment"]=="not_attempted" and assessed is None
                  and decision==fallback(decision["diagnostic"]),"v4_rejected_interpretation_result_inconsistent")
        elif status in ("assessed","semantic_rejected","not_assessed"):
            check(result["interpretation"]=="successful" and (assessed is None)==(status=="not_assessed")
                  and (status=="assessed" or (decision["route"]!=route.LOCAL and not decision["sufficient_evidence_ids"])),
                  "v4_assessment_result_inconsistent")
        else:
            raise ProviderError("unknown_v4_case_status")


def seed(root,pin,rows,history,allowed,limits):
    db_path,marker = paths(root)
    check(not db_path.exists() and not marker.exists(),"v4_already_initialized_or_interrupted")
    with TemporaryDirectory(dir=root) as temp:
        staged = Path(temp)/"seeded.sqlite"
        with closing(sqlite3.connect(staged)) as db:
            Journal(db,pin,limits,None)
            with db:
                db.execute("create table origin(plan text, ledger text)")
                db.execute("insert into origin values (?,?)",(recovery.PLAN_PIN,recovery.LEDGER_PIN))
                db.execute("create table parent_v3(binding text)")
                db.execute("insert into parent_v3 values (?)",(encoded(lineage(pin)),))
                db.execute("""create table step(case_id text, phase text, endpoint text, key text unique,
                           primary key(case_id,phase,endpoint))""")
                db.executemany("insert into attempt values (:key,:n,:endpoint,:state,:input,:output,:cost,:result)",rows)
                db.executemany("insert into cases values (?,?)",history.items())
            verify(db,pin,rows,history,allowed,limits)
        a.freeze(marker,lineage(pin))
        staged.rename(db_path)


def plan_fields(plan):
    return asdict(plan) | {"destinations":[m.model_dump() for m in plan.destinations],
                           "named_entities":[e.model_dump() for e in plan.named_entities]}


def run_case(db,case,providers,engine,registry,query,vector):
    try:
        plan = interpretation.understand(providers("interpretation"),query.original,registry,
                                        required_current=pilot.current_topics(case.split("/")[0]))
        interpretation.require(plan.query.language==case.split("/")[1],"approved_query_language_mismatch")
    except ProviderError as error:
        receipt = completed(db,case,"interpretation")
        if receipt is None or receipt[1].get("model")!=MODEL or not (
                isinstance(error,interpretation.Rejection) or str(error) in v3.OUTPUT_ERRORS):
            raise
        return dict(status="interpretation_rejected",interpretation="rejected",assessment="not_attempted",
                    interpretation_receipt=receipt[0],assessment_receipt=None,decision=fallback(str(error)),
                    semantic_route_review="not_reviewed")
    receipt = completed(db,case,"interpretation")
    check(receipt is not None,"v4_successful_interpretation_without_receipt")
    local = pilot.retrieval(engine,plan,query,vector)
    result = v3.assess_case(db,case,plan,local,assessment.Assessor(providers("assessment"),plan))
    state = {"assessed":"successful","semantic_rejected":"rejected","not_assessed":"not_attempted"}[result["status"]]
    return result | dict(interpretation="successful",assessment=state,interpretation_receipt=receipt[0],
                         plan=plan_fields(plan),semantic_route_review="not_reviewed")


def advance(db,pin,rows,history,limits,approval_gate,engine,registry,queries,vectors,transport):
    allowed = operations()
    verify(db,pin,rows,history,allowed,limits)
    prior = {r["key"] for r in rows}
    for pair in v1.SAMPLE:
        approval_gate()
        case = "/".join(pair)
        if db.execute("select 1 from cases where id=?",(case,)).fetchone():
            continue
        check(case not in HISTORICAL,"historical_case_cannot_be_replayed")
        journal = Journal(db,pin,limits,transport)

        def providers(phase):
            check(phase in allowed[case],"unauthorized_v4_phase")
            return v3.provider_for(db,journal,case,phase,prior,{},approval_gate)

        result = run_case(db,case,providers,engine,registry,queries[pair],vectors[pair])
        with db:
            db.execute("insert into cases values (?,?)",(case,encoded(result)))
        verify(db,pin,rows,history,allowed,limits)
        print(f"{case}: {result['status']}",flush=True)


def authorized(command,approval,file,rows,history,limits,engine,registry,queries,vectors):
    def gate():
        v1.approval(file,approval)

    gate()
    root,pin = successor.STATE,a.digest(file)
    # Hold the predecessor lock too so an older terminal cannot add work during continuation.
    try:
        with execution_lock(root/"successor_v3.lock.sqlite"),execution_lock(root/"successor_v4.lock.sqlite"):
            check(a.digest(v3.paths(root)[0])==archive.PINS["ledger"],"archived_v3_journal_changed_before_dispatch")
            if command=="initialize":
                seed(root,pin,rows,history,operations(),limits)
                return
            db_path,marker = paths(root)
            check(db_path.is_file() and marker.is_file() and a.review.read(marker)==lineage(pin),
                  "v4_initialization_marker_or_journal_missing")
            with closing(sqlite3.connect(db_path.resolve().as_uri()+"?mode=rw",uri=True)) as db:
                advance(db,pin,rows,history,limits,gate,engine,registry,queries,vectors,HTTPTransport())
    except Blocked:
        raise ProviderError("pilot_execution_lock_held") from None
    except sqlite3.Error:
        raise ProviderError("v4_journal_unreadable_or_inconsistent") from None
