"""Separately approved three-case R1 validation, using the existing smoke journal."""

import argparse
from contextlib import closing
from dataclasses import asdict
from datetime import date, datetime, timezone
from hashlib import sha256
import os
from pathlib import Path
import sqlite3
from time import perf_counter
from zoneinfo import ZoneInfo

from evaluation.geographic_hybrid import __main__ as g
from evaluation.chunking_readiness.embedding_r3.storage import Blocked, execution_lock
from ...english_answer import providers as p
from ...english_answer.observations import Authority, CurrentWindow, PublicHTTPS
from ...english_runtime.catalog import Catalog
from ...english_smoke import __main__ as smoke, journal, runner
from ...provider import HTTPTransport, ProviderError, encoded, strict_json
from ...robust_v4 import interpretation
from ...robust_v4.execution import plan_fields
from .. import extraction, service

HERE=Path(__file__).resolve().parent
OUT=HERE/"artifacts_v1"
STATE=HERE/"live_state"
MANIFEST=OUT/"manifest.json"
a=smoke.a


def prepare_manifest():
    history,questions,vectors=smoke.preservation()
    original=smoke.build_manifest(history,questions,vectors)
    journal.check(original==a.review.read(smoke.MANIFEST),"original_smoke_manifest_changed")
    r1=a.review.read(HERE.parent/"preservation_receipt.json")
    past=r1["historical_execution"]
    prior_root=smoke.HERE
    bound={name:a.digest(path) for name,path in dict(manifest_sha256=smoke.MANIFEST,
        journal_sha256=smoke.STATE/"smoke.sqlite",marker_sha256=smoke.STATE/"initialized.json",
        approval_sha256=prior_root.parents[2]/"owner_english_smoke_approval.json").items()}
    journal.check(past==bound and r1["original_export_sha256"]==
        a.digest(prior_root/"reporting/smoke_results.json") and r1["archived_web_audit_sha256"]==
        a.digest(HERE.parent/"archived_web_audit.json"),"r1_historical_artifact_changed")
    plan_path=HERE.parent/"targeted_validation_plan.json"
    plan=a.review.read(plan_path)
    cases=[]
    total={}
    for prior,spec in zip(original["cases"][1:],plan["cases"],strict=True):
        item=prior | {"id":prior["id"]+"-R1"}
        key=prior["id"]
        limits=smoke.LIMITS | (dict(requests=9,input=196608,embedding=0,nanodollars=188506000)
            if key in {"B","C"} else dict(requests=5,input=33280,output=3900,tools=0,search=0,
                                         observations=0,generation=0,verification=0,nanodollars=42136240))
        urls=smoke.AUTHORITIES.get(key,[])
        journal.check((spec["id"],spec["question"],spec["max_provider_requests"],spec["max_provider_nanodollars"],
                       spec["max_search_calls"],spec["max_source_observations"],spec.get("approved_url_candidates",[]))==
                      (item["id"],item["question"],limits["requests"],limits["nanodollars"],limits["search"],
                       limits["observations"],[r["url"] for r in urls]),"r1_case_plan_changed")
        cases.append(item | dict(limits=limits,authorities=urls))
        for k,v in limits.items():
            total[k]=total.get(k,0)+v
    cap=plan["aggregate_limits"]
    journal.check((len(cases),total["requests"],total["embedding"],total["tools"],total["observations"],
        total["input"],total["output"],total["nanodollars"],original["provider"]["automatic_retries"])==
        tuple(cap[k] for k in ("questions","requests","embedding_requests","hosted_calls","source_observations",
             "input_tokens_reserved","output_tokens_reserved","provider_nanodollars","automatic_retries")),
        "r1_aggregate_plan_changed")
    pins=original["implementation_sha256"] | {
        f"evaluation/runtime_ai/english_r1/{p.relative_to(HERE.parent).as_posix()}":a.digest(p)
        for folder in (HERE.parent,HERE) for p in sorted(folder.glob("*.py"))}
    cap_case={k:max(c["limits"][k] for c in cases) for k in total}
    return dict(version="travelmind.english-r1-live-validation/1",cases=cases,limits_case=cap_case,
        limits_total=total,approved_hostnames=original["approved_hostnames"],provider=original["provider"],
        observations=original["observations"],tracking={u:sorted(v) for u,v in extraction.TRACKING.items()},
        rules=original["rules"] | {"fault":"D-R1 generation unavailability before reservation if reached"},
        historical=history | dict(original_live_smoke=bound,r1_preservation_sha256=a.digest(HERE.parent/"preservation_receipt.json")),
        plan_sha256=a.digest(plan_path),implementation_sha256=pins),questions,vectors


def validate(db,manifest,*,review=False):
    complete=journal.validate(db,manifest,review=review)
    for item in manifest["cases"]:
        journal.check(all(k in item["limits"] and 0<=n<=item["limits"][k]
            for k,n in journal.totals(db,item["id"]).items()),"r1_case_reservations_corrupt")
    return complete


def run_question(item,budget,*,engine,registry,catalog,transport,fetch,cached=None,gate=lambda:None,
                 now=lambda:datetime.now(timezone.utc)):
    budget.limits=item["limits"]
    trace=dict(retrieved_local_evidence=[],observations=[],fault_injection_reached=False,
               discovered_urls=[],operation_timings=[])
    authorities=[Authority(**(r | dict(destination_ids=tuple(map(tuple,r["destination_ids"])),
        entities=tuple(r["entities"]),topics=frozenset(r["topics"])))) for r in item["authorities"]]

    class Responses(p.Responses):
        def send(self,phase,endpoint,*args,**kwargs):
            if item.get("fault_phase")==phase:
                trace["fault_injection_reached"]=True
                raise p.Unavailable("controlled_generation_unavailability")
            start=perf_counter()
            try:
                return super().send(phase,endpoint,*args,**kwargs)
            except p.BudgetLimit as error:
                raise p.Unsafe(str(error)) from None
            finally:
                budget.sync()
                trace["operation_timings"].append(dict(phase=phase,endpoint=endpoint,seconds=perf_counter()-start))

    class Observer(extraction.Observer):
        def observe_selected(self,result,policy,context):
            trace["discovered_urls"]=[asdict(h) for h in result.hits]
            try:
                observed=super().observe_selected(result,policy,context)
                trace["observations"]=[asdict(page) | {
                    "authority":asdict(page.authority) | {"topics":sorted(page.authority.topics)},
                    "excerpts":[asdict(ex) | {"effective":[d.isoformat() for d in ex.effective] if ex.effective else None}
                                for ex in page.excerpts]} for page in observed]
                return observed
            except p.BudgetLimit as error:
                raise p.Unsafe(str(error)) from None
            finally:
                budget.sync()

    class Answer(service.AnswerService):
        def finish(self,result,**kwargs):
            trace.update(interpretation=plan_fields(result.plan) if result.plan else None,
                         answerability=result.decision,semantic_assessment=result.assessments)
            return super().finish(result,**kwargs)

    def send(endpoint,payload):
        gate()
        return transport(endpoint,payload)

    def source(url):
        gate()
        start=perf_counter()
        try:
            return fetch(url)
        finally:
            trace["operation_timings"].append(dict(phase="observation",url=url,seconds=perf_counter()-start))

    responses=Responses(budget,budget.transport(send))
    observer=Observer(budget,authorities,source,now=now) if authorities else None
    answer=Answer(engine=runner.TraceEngine(engine,trace),registry=registry,catalog=catalog,responses=responses,
                  search=p.HostedSearch(responses) if observer else None,observer=observer,vectors=cached)
    zone=item.get("timezone")
    window=CurrentWindow(now().astimezone(ZoneInfo(zone)).date(),zone) if zone else None
    start=perf_counter()
    output=answer.answer(item["question"],required_current=tuple(item.get("required_current",())),window=window)
    rows=budget.db.execute("select phase,endpoint,reply from dispatches where case_id=? order by id",(item["id"],)).fetchall()
    raw=next((strict_json(reply) for phase,ep,reply in rows if phase=="interpretation" and ep=="responses" and reply),None)
    return dict(case_id=item["id"],question=item["question"],technical_status="complete",
        semantic_quality="pending_manual_review",fault_injection_configured=item.get("fault_phase"),
        latency_seconds=perf_counter()-start,trace=trace,answer=output,raw_interpretation_response=raw,
        proposed_claim_audit=runner.proposal_audit(rows,output),usage=runner.accounting(rows),
        reserved_search_attempts=sum(r["reserved"].get("search",0) for r in budget.receipts))


def results(db,manifest):
    completed=validate(db,manifest,review=True)
    rows=db.execute("select id,result,sha from cases order by rowid").fetchall()
    usage=runner.accounting(db.execute("""select phase,endpoint,reply from dispatches
        where case_id in (select id from cases where result is not null)""").fetchall())
    counts=dict(accounted_provider_requests=0,provider_unavailable=0,provider_dispatches_requiring_reconciliation=0,
                source_observations_completed=0,source_observations_unavailable=0)
    for phase,receipt in db.execute("select phase,receipt from dispatches"):
        status=strict_json(receipt)["status"] if receipt else None
        if phase!="observation":
            key={"accounted":"accounted_provider_requests","unavailable_reserved":"provider_unavailable"}.get(
                status,"provider_dispatches_requiring_reconciliation")
        else:
            key={"observed":"source_observations_completed","observation_unavailable":"source_observations_unavailable"}.get(status)
        if key:
            counts[key]+=1
    return dict(terminal_cases=len(completed),reserved=dict(journal.totals(db)),usage=usage,
        usage_scope="terminal case receipts",request_status_counts=counts,needs_reconciliation=len(completed)!=len(rows),
        cases=[dict(receipt_sha256=sha,result=strict_json(raw),reserved=dict(journal.totals(db,id)))
               for id,raw,sha in rows if raw is not None])


def live_dependencies(owner):
    journal.check(bool(os.environ.get("OPENAI_API_KEY")),"r1_process_api_key_missing")
    return HTTPTransport(),PublicHTTPS(owner["public_addresses"])


def execute(db,manifest,questions,vectors,owner,gate):
    if len(validate(db,manifest))==len(manifest["cases"]):
        return
    transport,fetch=live_dependencies(owner)
    with g.exact.Store() as reader,g.lexical.Retrieval(reader) as adapter:
        engine=g.Hybrid(adapter)
        registry=interpretation.Registry(engine.geography)
        catalog=Catalog()

        def invoke(item,budget):
            cache=item.get("cache")
            cached=None
            if cache:
                pair=(cache["intent"],cache["language"])

                def cached(text):
                    journal.check(text==questions[pair].original and sha256(vectors[pair].tobytes()).hexdigest()==
                                  cache["vector_sha256"],"r1_cache_binding_changed")
                    return cache["key"],vectors[pair]
            return run_question(item,budget,engine=engine,registry=registry,catalog=catalog,transport=transport,
                                fetch=fetch,cached=cached,gate=gate)

        journal.run_cases(db,manifest,invoke,gate=gate)
    validate(db,manifest)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command",choices=("prepare","verify","approval-check","initialize","run","results"))
    parser.add_argument("--approval",type=Path)
    args=parser.parse_args()
    manifest,questions,vectors=prepare_manifest()
    if args.command=="prepare":
        OUT.mkdir(exist_ok=True)
        a.freeze(MANIFEST,manifest)
        a.freeze(OUT/"approval_template.json",smoke.template(a.digest(MANIFEST)))
        a.freeze(OUT/"preservation.json",manifest["historical"])
    journal.check(MANIFEST.is_file() and a.review.read(MANIFEST)==manifest and
        a.review.read(OUT/"preservation.json")==manifest["historical"],"sealed_r1_manifest_differs")
    pin=a.digest(MANIFEST)
    if args.command in {"prepare","verify"}:
        print(f"R1 offline bindings verified. Manifest SHA-256 {pin}.")
        return
    historical_date=None
    if args.command=="results":
        journal.check(args.approval and args.approval.is_file(),"original_r1_approval_required")
        pricing_date=a.review.read(args.approval).get("pricing_verified_on")
        journal.check(isinstance(pricing_date,str),"original_r1_pricing_date_required")
        historical_date=date.fromisoformat(pricing_date).isoformat()
    owner=smoke.approve(args.approval,pin,today=historical_date)
    approval_sha=a.digest(args.approval)
    binding=dict(manifest_sha256=pin,approval_sha256=approval_sha)
    if args.command=="approval-check":
        print("R1 approval and public IPv4 pins passed structural checks.")
        return
    if args.command=="results":
        with closing(journal.checked_open(STATE,binding,readonly=True)) as db:
            db.execute("begin")
            print(encoded(results(db,manifest)))
        return

    def gate():
        journal.check(a.digest(args.approval)==approval_sha and smoke.approve(args.approval,pin)==owner,
                      "r1_approval_changed")

    with execution_lock(HERE/"validation.lock.sqlite"):
        if args.command=="initialize":
            journal.initialize(STATE,binding)
            print("R1 journal initialized. No requests dispatched.")
            return
        with closing(journal.checked_open(STATE,binding)) as db:
            execute(db,manifest,questions,vectors,owner,gate)
    print("R1 terminal receipts are available through results. Semantic review is pending.")


if __name__=="__main__":
    try:
        main()
    except (Blocked,ProviderError,sqlite3.Error,ValueError) as error:
        raise SystemExit(str(error)) from None
