"""Offline diagnostics and approval-gated, public-only development pilot."""

import argparse
from contextlib import closing
from datetime import datetime
from pathlib import Path
import sqlite3
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from evaluation.evidence_validation import adjudication as a
from evaluation.geographic_hybrid import __main__ as g
from evaluation.chunking_readiness.embedding_r3 import blind_context_v2 as blind
from . import diagnostics
from .provider import HTTPTransport, Journal, MODEL, Provider, ProviderError, check
from .service import orchestrate

OUT = diagnostics.OUT
HERE = OUT.parent
SAMPLE = (("D01","en"),("D02","he"),("D03","ru"),("D05","en"),("D07","he"),("D08","ru"),
          ("D09","en"),("D10","ru"))
LIMITS = dict(requests=64,input_tokens=524288,output_tokens=62400,nanodollars=674016000,
              embedding_requests=0,attempts_per_request=2)
SOURCE_SHA = "31ba92c02918eea934e99ec9b69f3835a730c6a328144d45ea46678b33c7fe1c"


def preservation():
    a.packet()
    old = a.OUT
    human = a.review.read(old/"human_reconciliation.json")
    result = human["results"]
    check(human["source_sha256"]==a.digest(old/"human_review_60_completed.csv")==SOURCE_SHA
          and human["validation_contract"]=="travelmind.human-review-validation/2"
          and len(human["judgments"])==60 and human["sample"]["intents"]==12
          and human["sample"]["independent_human_rationale_count"]==1
          and (result["paired"],result["exact"],result["quadratic_weighted_kappa"])==(60,45,0.5794392523364487)
          and [result["dimensions"][d]["exact"] for d in ("geography","freshness","supports_complete_answer")]==[55,11,60]
          and len(result["significant_disagreements"])==23
          and result["dimensions"]["supports_complete_answer"]["confusion_human_rows_ai_columns"]=={"no":{"no":60}},
          "accepted_human_closeout_differs")
    final = a.review.read(blind.OUT/"final_evaluation/integrity_receipt.json")
    check(a.digest(blind.base.LEDGER)==final["ledger_sha256"] and
          all(a.digest(blind.STATE/name)==sha for name,sha in final["frozen_execution"].items()),
          "accepted_blind_seal_differs")
    names = ("ai_judgments_300.jsonl","ai_lock.json","human_reconciliation.json","human_review_60_completed.csv",
             "human_review_60.csv","integrity.json","fresh_holdout_preservation.json")
    key = a.review.read(old/"ai_lock.json")
    check(a.digest(old/"ai_judgments_300.jsonl")==key["sha256"],"development_ai_lock_differs")
    return dict(d1_files={n:a.digest(old/n) for n in names},source_sha256=SOURCE_SHA,
        stage_4c=a.digest(a.INPUTS/"preservation.json"),bench_ledger=final["ledger_sha256"],
        historical_labels={p.name:a.digest(p) for p in (a.review.REVIEW/"ai_completed.jsonl",
                           g.prior.OUT/"additional_ai_judgments.jsonl", a.review.REVIEW/"human_completed.csv")},
        exact_receipt=a.digest(g.exact.OUT/"completion.json"),lexical_receipt=a.digest(g.index.OUT/"completion.json"),
        holdout_protocol=a.digest(a.INPUTS/"fresh_holdout_protocol.json"))


def manifest(pins, queries):
    from hashlib import sha256
    return dict(version="travelmind.runtime-ai-pilot/1",model=MODEL,embedding_model_fingerprint=g.exact.MODEL,
        approved_public_inputs=[dict(intent=i,language=l,query_sha256=sha256(queries[i,l].original.encode()).hexdigest())
                                for i,l in SAMPLE],limits=LIMITS,pins=pins,
        prices_nanodollars_per_token=dict(text_input=750,text_output=4500,embedding_input=20),
        implementation={p.name:a.digest(p) for p in sorted(HERE.glob("*.py"))})


def approval(plan, path):
    expected = dict(owner_approved=True, plan_sha256=a.digest(plan), verified_standard_terms=True)
    approved = a.review.read(path)
    try:
        today = datetime.now(ZoneInfo("Asia/Jerusalem")).date()
    except ZoneInfoNotFoundError:
        raise ProviderError("configure_iana_time_zone_data_before_dispatch") from None
    check(approved==expected | {"price_verified_on":today.isoformat()}, "explicit_current_owner_approval_required")


def live(engine, queries, vectors, plan, approval_path):
    approval(plan,approval_path)
    directory = HERE/"live_state"
    directory.mkdir(exist_ok=True)
    with closing(sqlite3.connect(directory/"pilot.sqlite",timeout=15)) as db:
        journal = Journal(db,a.digest(plan),LIMITS,HTTPTransport())
        for pair in SAMPLE:
            intent, lang = pair
            case = f"{intent}/{lang}"
            if db.execute("select 1 from cases where id=?",(case,)).fetchone():
                continue
            query = queries[pair]
            def cached(text):
                check(text==query.original,"cached_query_scope_differs")
                return query.vector_key,vectors[pair]
            result = orchestrate(Provider(journal.send,case),engine,query.original,cached,
                                 required_current={"opening_hours"} if intent=="D09" else
                                 {"transport_conditions","weather"} if intent=="D10" else ())
            if result["decision"].get("diagnostic"):
                raise ProviderError(result["decision"]["diagnostic"])
            from .provider import encoded
            with db:
                db.execute("insert or ignore into cases values (?,?)",
                           (case,encoded(dict(decision=result["decision"],claim_assessment=result["claim_assessment"],
                                plan=result["plan"]))))


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command",choices=("dry-run","verify","diagnose","approval-check","resume"))
    parser.add_argument("--approval",type=Path)
    args=parser.parse_args()
    OUT.mkdir(exist_ok=True)
    pins=preservation()
    g.preflight()
    queries,vectors=g.development_inputs()
    plan=OUT/"pilot_manifest.json"
    current=manifest(pins,queries)
    if args.command in ("approval-check","resume"):
        check(args.approval is not None and plan.exists() and a.review.read(plan)==current,
              "approved_pilot_plan_missing_or_changed")
        approval(plan,args.approval)
    elif args.command=="dry-run":
        a.freeze(plan,current)
        a.freeze(OUT/"approval_template.json",dict(owner_approved=False,plan_sha256=a.digest(plan),
                            verified_standard_terms=False,price_verified_on=None))
        print("Offline pilot plan prepared. Dispatch authorization is false.")
        return
    with g.exact.Store() as reader, g.lexical.Retrieval(reader) as adapter:
        if args.command in ("diagnose","resume"):
            engine=g.Hybrid(adapter)
            if args.command=="diagnose":
                diagnostics.run(engine,queries,vectors)
            else:
                live(engine,queries,vectors,plan,args.approval)
        check(preservation()==pins,"accepted_artifacts_changed")
        if args.command!="resume":
            a.save_json(OUT/"preservation.json",pins | {"provider_requests_this_command":0})
    print("Sealed inputs verified.")


if __name__=="__main__":
    try:
        main()
    except ProviderError as error:
        raise SystemExit(str(error)) from None
