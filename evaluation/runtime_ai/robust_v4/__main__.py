"""Offline preparation and separately owner-approved continuation of the existing pilot."""

import argparse
from pathlib import Path

from evaluation.evidence_validation import adjudication as a
from evaluation.geographic_hybrid import __main__ as g
from .. import __main__ as v1, recovery, successor
from ..provider import Provider, ProviderError, RATES, check, encoded
from ..reference_v3 import pilot
from . import archive, execution, interpretation

HERE = Path(__file__).resolve().parent
OUT = HERE/"artifacts_v1"
MANIFEST = OUT/"pilot_manifest_v4.json"
VERSION = "travelmind.runtime-ai-pilot/4"


def budget(plan, rows):
    caps = plan["limits"]
    existing = successor.reserved(rows)
    progress = {key:caps[key]-existing[key] for key in successor.COLUMNS}
    stages = [phase for work in execution.operations().values() for phase in work]
    attempts = caps["attempts_per_request"]
    requests = 2*attempts*len(stages)
    max_in = 8192*requests
    max_out = attempts*sum(900 if phase=="interpretation" else 3000 for phase in stages)
    work = dict(requests=requests,input_tokens=max_in,output_tokens=max_out,
                nanodollars=max_in*RATES["responses"][0]+max_out*RATES["responses"][1],embedding_requests=0)
    spare = {key:progress[key]-work[key] for key in progress}
    return dict(cumulative_limits=caps, reservations=existing,remaining_headroom=progress,
                maximum_remaining_work=work,spare_after_worst_case=spare,fits=min(spare.values())>=0,
                actual_prior=pilot.usage(rows) | {"completed_cases":1,"unrecorded_interpretation_rejections":1})


def interpretation_profiles(queries):
    result = {}
    for pair in v1.SAMPLE:
        case = "/".join(pair)
        if case in execution.HISTORICAL:
            continue
        bodies = {}

        def measure(_,endpoint,payload,cap,out=0):
            bodies[endpoint] = pilot.verify_local_payload(payload)
            if endpoint=="responses/input_tokens":
                return {"input_tokens":1}
            raise ProviderError("offline_capture_complete")

        try:
            interpretation.understand(Provider(measure,case),queries[pair].original,None)
        except ProviderError as error:
            if str(error)!="offline_capture_complete":
                raise
        check(len(bodies)==2,"v4_approved_interpretation_capture_incomplete")
        result[case] = bodies
    return result


def assemble(original,pins,inherited,rows,history,engine,registry,restored,queries,vectors):
    older = pilot.replay_rejected(engine,registry,queries["D01","en"],vectors["D01","en"],restored,inherited)
    d01 = archive.audit_d01(rows,history[recovery.CASE],engine,queries["D01","en"],vectors["D01","en"],restored)
    d02 = archive.failed_interpretation(rows,queries["D02","he"],registry)
    accounting = budget(original,rows)
    check(accounting["fits"],"v4_outstanding_work_exceeds_cumulative_limits")
    preservation = dict(v1=pins,v2=pilot.PREVIOUS,v3=archive.PINS,old_v2_rejection_keys=older,
        d01_case_sha256=archive.D01_CASE_PIN,v3_archived_steps=[
            dict(case=case,phase=phase,endpoint=endpoint,request_key=key,response_sha256=digest)
            for (case,phase,endpoint),(key,digest) in archive.STEPS.items()],
        inherited_attempts=[{k:v for k,v in r.items() if k!="result"} |
                            {"response_sha256":recovery.hash_text(r["result"])} for r in rows],
        accepted_evaluation=original["pins"],dispatches_this_stage=0,reservations_this_stage=0)
    files = dict(zip(("preservation.json","budget.json","d01_assessment_audit.json","d02_interpretation_rejection.json",
                      "interpretation_payload_preflight.json"),
                     (preservation,accounting,d01,d02,interpretation_profiles(queries))))
    plan_v3 = a.review.read(pilot.MANIFEST)
    bound = dict(version=VERSION, predecessor=archive.PINS, model=plan_v3["model"],limits=original["limits"],
        prices_nanodollars_per_token=plan_v3["prices_nanodollars_per_token"],
        embedding_model_fingerprint=plan_v3["embedding_model_fingerprint"],
        approved_public_inputs=plan_v3["approved_public_inputs"],query_vectors=plan_v3["query_vectors"],
        operations=execution.operations(),
        terminal_case_hashes={case:recovery.hash_text(raw) for case,raw in history.items()},
        policy=plan_v3["policy"] | dict(interpretation=interpretation.VERSION,
            interpretation_prompt=interpretation.PROMPT_VERSION,unbound_interpretation_route="INSUFFICIENT_RELIABLE_EVIDENCE"),
        implementation={p.name:a.digest(p) for p in sorted(HERE.glob("*.py"))})
    return bound,files


def seal(bound, files, prepare):
    if prepare and not MANIFEST.exists():
        OUT.mkdir(exist_ok=True)
        for name,value in files.items():
            a.freeze(OUT/name,value)
        a.freeze(MANIFEST,bound | {"files":{name:a.digest(OUT/name) for name in files}})
        a.freeze(OUT/"approval_template_v4.json",dict(owner_approved=False,plan_sha256=a.digest(MANIFEST),
                                                      verified_standard_terms=False,price_verified_on=None))
    check(MANIFEST.is_file() and all((OUT/n).is_file() and encoded(a.review.read(OUT/n))==encoded(v)
          for n,v in files.items()),"v4_readiness_artifacts_missing_or_changed")
    check(a.review.read(MANIFEST)==bound | {"files":{name:a.digest(OUT/name) for name in files}},
          "v4_manifest_binding_changed")


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command",choices=("prepare","verify","approval-check","initialize","resume"))
    parser.add_argument("--approval",type=Path)
    args=parser.parse_args()
    original,pins,original_rows=recovery.original_inputs()
    inherited=pilot.predecessor(original_rows)
    check(v1.preservation()==original["pins"],"immutable_evaluation_or_source_evidence_changed")
    g.preflight()
    queries,vectors=g.development_inputs()
    rows,previous=archive.open_history(original,inherited,queries,vectors)
    history=execution.archived_cases(previous)
    with g.exact.Store() as reader,g.lexical.Retrieval(reader) as adapter:
        engine=g.Hybrid(adapter)
        registry=interpretation.Registry(engine.geography)
        _,restored=successor.admitted(original,pins,original_rows,queries["D01","en"],registry)
        bound,files=assemble(original,pins,inherited,rows,history,engine,registry,restored,queries,vectors)
        seal(bound,files,args.command=="prepare")
        if args.command in ("approval-check","initialize","resume"):
            check(args.approval is not None,"explicit_v4_owner_approval_required")
            v1.approval(MANIFEST,args.approval)
        if args.command in ("initialize","resume"):
            execution.authorized(args.command,args.approval,MANIFEST,rows,history,original["limits"],
                                 engine,registry,queries,vectors)
    print("V4 bindings verified. Archived D01 assessed and D02 interpretation rejected.")


if __name__=="__main__":
    try:
        main()
    except ProviderError as error:
        raise SystemExit(str(error)) from None
