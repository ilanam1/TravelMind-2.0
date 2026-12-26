"""Owner-gated, interpretation-only execution of the sealed R2 comparison."""

import argparse
from contextlib import closing, contextmanager
from datetime import date, datetime
from hashlib import sha256
from pathlib import Path
from time import perf_counter
from zoneinfo import ZoneInfo

from pydantic import ValidationError

from evaluation.evidence_validation import adjudication as files
from evaluation.chunking_readiness.embedding_r3.storage import Blocked, execution_lock
from evaluation.geographic_hybrid import __main__ as g
from ...english_smoke import journal
from ...english_answer.providers import digest
from ...english_runtime.catalog import Catalog
from ...provider import HTTPTransport, ProviderError, encoded, strict_json
from ...robust_v4 import interpretation as base
from ...robust_v4.execution import plan_fields
from .. import audit, comparison as spec, interpretation as r2

HERE = Path(__file__).resolve().parent
ART = HERE / "artifacts_v1"
STATE = HERE / "live_state"
PLAN_PIN = "1e9fd55f7202753ccd89e3ea9eca58c57c1694860094aa20d8172914d8cf1bec"
HISTORY_PIN = "6808e435e19a794079425d5d7577981e1be03335062ae222a3b5fa61a02b9675"
CHECKS = ("destination_or_uncertainty","entity","constraints","exclusions",
          "factual_obligations","temporal_intent","mandatory_freshness")
MATERIAL = ("silent_destination_error","lost_material_exclusion","missed_mandatory_freshness")


def manifest():
    plan_path = HERE.parent / "artifacts_v1/comparison_plan.json"
    history = plan_path.with_name("r1_closeout_and_archived_replay.json")
    journal.check(files.digest(plan_path)==PLAN_PIN and files.digest(history)==HISTORY_PIN,
                  "comparison_source_pins_changed")
    plan = spec.plan()
    journal.check(plan==files.review.read(plan_path),"comparison_plan_reconstruction_changed")
    paths = [Path(module.__file__) for module in (spec,r2,base,journal,audit,spec.r1)]
    paths += [Path(__file__), HERE.parent.parent/"provider.py"]
    pins = {p.relative_to(audit.REPO).as_posix():files.digest(p) for p in paths}
    accepted, _, _ = audit.sealed.prepare_manifest()
    pins.update(accepted["implementation_sha256"])
    journal.check(accepted==files.review.read(audit.sealed.MANIFEST),"accepted_r1_manifest_changed")
    closeout = files.review.read(history)["r1"]["integrity"]
    observed = {k:files.digest(p) for k,p in dict(manifest=audit.sealed.MANIFEST,approval=audit.R1_APPROVAL,
        journal=audit.sealed.STATE/"smoke.sqlite",marker=audit.sealed.STATE/"initialized.json").items()}
    journal.check(observed==closeout,"accepted_r1_closeout_changed")
    conditions = plan["conditions"]
    cases = []
    for i,case in enumerate(plan["cases"]):
        for cond in conditions[i%4:]+conditions[:i%4]:
            cases.append(case | dict(id=f'{case["id"]}/{cond["id"]}',question_id=case["id"],condition=cond["id"]))
    limits = plan["limits"]
    return dict(version="travelmind.english-interpretation-comparison-run/1",plan_sha256=PLAN_PIN,
        archived_replay_sha256=HISTORY_PIN,r1_execution_pins=observed,implementation_sha256=pins,
        cases=cases,conditions=conditions,limits_total=dict(requests=limits["provider_requests"],
            input=limits["input_tokens_reserved"],output=limits["output_tokens_reserved"],
            nanodollars=limits["nanodollars"]),
        limits_case=dict(requests=2,input=4096,output=600,nanodollars=19240000),
        limits_per_operation=plan["per_operation_limits"],retries=0,
        review=dict(checks=CHECKS,material_errors=MATERIAL,unnecessary_clarification=True,
                    minimum_full_correct=8,per_condition=9,control_eligible=False))


def template(pin):
    return dict(manifest_sha256=pin,owner_approved=False,pricing_verified_on=None,
                account_eligible=False,standard_rates_and_caps_confirmed=False)


def approve(path,pin,*,read_only=False):
    journal.check(path and path.is_file(),"comparison_approval_required")
    raw = path.read_bytes()
    value = strict_json(raw)
    journal.check(isinstance(value,dict),"comparison_approval_shape_invalid")
    today = datetime.now(ZoneInfo("Asia/Jerusalem")).date().isoformat()
    day = value.get("pricing_verified_on")
    journal.check(isinstance(day,str) and date.fromisoformat(day).isoformat()==day and
                  (read_only or day==today) and value==template(pin) | dict(owner_approved=True,
                    pricing_verified_on=day,account_eligible=True,standard_rates_and_caps_confirmed=True)
                  and all(value[k] is True for k in ("owner_approved","account_eligible","standard_rates_and_caps_confirmed")),
                  "explicit_same_day_comparison_approval_required")
    return sha256(raw).hexdigest()


def parse(reply,model):
    """Read only the single structured message after optional reasoning items."""
    if reply.get("model")!=model:
        return "wrong_model",None
    details = reply.get("incomplete_details")
    if reply.get("status")=="incomplete":
        return ("truncated" if isinstance(details,dict) and details.get("reason")=="max_output_tokens"
                else "incomplete"),None
    if reply.get("status")!="completed":
        return "provider_status_failure",None
    output = reply.get("output")
    if not isinstance(output,list) or not all(isinstance(item,dict) for item in output):
        return "invalid_output_items",None
    messages = [item for item in output if item.get("type")!="reasoning"]
    if not messages:
        return "missing_structured_output",None
    if len(messages)!=1 or messages[0] is not output[-1]:
        return "unexpected_output_items",None
    msg = messages[0]
    content = msg.get("content")
    if msg.get("type")!="message" or msg.get("role")!="assistant" or msg.get("status","completed")!="completed":
        return "invalid_assistant_message",None
    if not isinstance(content,list) or not all(isinstance(part,dict) for part in content):
        return "invalid_assistant_message",None
    if any(part.get("type")=="refusal" for part in content):
        return "refusal",None
    if len(content)!=1 or content[0].get("type")!="output_text" or not isinstance(content[0].get("text"),str):
        return "missing_structured_output",None
    try:
        return "parsed",strict_json(content[0]["text"])
    except ProviderError:
        return "invalid_json",None


def run_trial(item,condition,budget,registry,catalog,transport,gate):
    _,module,model,effort,in_rate,out_rate = next(c for c in spec.CONDITIONS if c[0]==item["condition"])
    question, qid = item["question"],item["question_id"]
    journal.check(sha256(question.encode()).hexdigest()==item["question_sha256"],"question_binding_changed")

    def send(endpoint,payload,price,cap_out):
        phase = "count" if endpoint=="responses/input_tokens" else "interpretation"
        key = "count_payload_sha256" if phase=="count" else "generation_payload_sha256"
        journal.check(digest(payload)==condition[key][qid],"comparison_payload_binding_changed")
        gate()
        row = budget.reserve(phase,requests=1,input=spec.INPUT_CAP,output=cap_out,
                             nanodollars=spec.INPUT_CAP*in_rate+cap_out*price)
        row["payload_sha256"] = digest(payload)
        start = perf_counter()
        try:
            reply = budget.transport(transport)(endpoint,payload)
            journal.check(isinstance(reply,dict),"comparison_invalid_transport_envelope")
            row.update(status="accounted",response_sha256=digest(reply))
            return row,reply
        except Exception:
            row["status"] = "unreconciled"
            raise journal.Unsafe("comparison_dispatch_unreconciled") from None
        finally:
            row["seconds"] = perf_counter()-start
            budget.sync()

    count_request = spec.count_payload(module,model,question)
    count_row,count_reply = send("responses/input_tokens",count_request,0,0)
    count = count_reply.get("input_tokens")
    if type(count) is int and count>=0:
        count_row["observed_input_tokens"] = count
    journal.check(type(count) is not int or count<=spec.INPUT_CAP,"count_usage_outside_reservation")
    if type(count) is not int or not 0<count<=spec.INPUT_CAP-spec.RESERVATION_MARGIN:
        return dict(status="unusable_token_count",wire_valid=False,plan=None)
    gen_row,reply = send("responses",spec.generation_payload(count_request,effort,count),out_rate,spec.OUTPUT_CAP)
    usage = reply.get("usage")
    journal.check(isinstance(usage,dict),"comparison_usage_missing_reconciliation_required")
    inp,out = usage.get("input_tokens"),usage.get("output_tokens")
    journal.check(type(inp) is int and 0<=inp<=spec.INPUT_CAP and type(out) is int and 0<=out<=spec.OUTPUT_CAP,
                  "generation_usage_outside_reservation")
    details = usage.get("output_tokens_details")
    reasoning = details.get("reasoning_tokens") if isinstance(details,dict) else None
    journal.check(reasoning is None or (type(reasoning) is int and 0<=reasoning<=out),"reasoning_usage_invalid")
    cached_details = usage.get("input_tokens_details")
    cached = cached_details.get("cached_tokens") if isinstance(cached_details,dict) else None
    journal.check(cached is None or (type(cached) is int and 0<=cached<=inp),"cached_usage_invalid")
    gen_row.update(input_tokens=inp,output_tokens=out,reasoning_tokens=reasoning,cached_tokens=cached,
        usage_nanodollars=inp*in_rate+out*out_rate-(cached or 0)*(in_rate-in_rate//10))
    status,value = parse(reply,model)
    if status!="parsed":
        return dict(status=status,wire_valid=False,plan=None)
    try:
        parsed = (spec.r1.Flat if module is spec.r1 else r2.SemanticMentions).model_validate(value)
    except ValidationError:
        return dict(status="invalid_schema",wire_valid=False,plan=None)
    # The R1 schema contains a per-question range enum. Pydantic alone does not enforce it.
    try:
        if module is spec.r1:
            source = spec.r1.Source(question)
            for field in ("places","qualifiers","entities","neighborhoods","constraints","exclusions"):
                if any(r.first not in source.index or r.last not in source.index for r in getattr(parsed,field)):
                    return dict(status="invalid_range_enum",wire_valid=False,plan=None)
            plan = module.bind(parsed,source,registry,catalog)
        else:
            plan = module.bind(parsed,question,registry,catalog)
    except base.Rejection as error:
        return dict(status="semantic_binding_rejected",diagnostic=str(error),wire_valid=True,plan=None)
    fields = plan_fields(plan)
    fields.pop("schema")
    fields.pop("interpretation_origin")
    fields["query"].pop("transformation_origin",None)
    return dict(status="bound",wire_valid=True,plan=fields)


@contextmanager
def registry_inputs():
    with g.exact.Store() as reader, g.lexical.Retrieval(reader) as adapter:
        yield base.Registry(g.Hybrid(adapter).geography),Catalog()


def results(db,sealed,pin,*,blind=False):
    done = journal.validate(db,sealed,review=True)
    specs = {item["id"]:item for item in sealed["cases"]}
    rows = db.execute("select id,result from cases order by rowid").fetchall()
    receipts = []
    for key,raw in rows:
        if key not in done:
            continue
        item = specs[key]
        review_id = digest([pin,key])[:20]
        outcome = strict_json(raw)
        if blind:
            plan = outcome["plan"]
            reviewed = None if plan is None else {field:plan[field] for field in
                ("destinations","entities","neighborhoods","exclusions","components")} | {
                    field:plan["query"][field] for field in
                    ("destination_ids","constraints","temporal_intent","current_topics","clarification_reason")}
            receipts.append(dict(review_id=review_id,question_id=item["question_id"],question=item["question"],
                review_targets=item["review_targets"],wire_valid=outcome["wire_valid"],bound_plan=reviewed,
                judgments={k:None for k in (*CHECKS,*MATERIAL,"unnecessary_clarification")}))
            continue
        operations = [strict_json(r[0]) for r in db.execute(
            "select receipt from dispatches where case_id=? order by id",(key,))]
        receipts.append(dict(trial=key,question=item["question"],review_id=review_id,**outcome,operations=operations))
    if blind:
        journal.check(len(done)==36,"comparison_review_requires_complete_execution")
        return dict(manifest_sha256=pin,rows=sorted(receipts,key=lambda r:(r["question_id"],r["review_id"])))
    operations = [op for row in receipts for op in row["operations"]]
    totals = {key:sum(op.get(key) or 0 for op in operations) for key in
        ("observed_input_tokens","input_tokens","output_tokens","reasoning_tokens","usage_nanodollars","seconds")}
    return dict(terminal_trials=len(done),needs_reconciliation=len(rows)!=len(done),usage=totals,
                reserved=dict(journal.totals(db)),trials=receipts)


def decision(report,packet,reviews):
    journal.check(reviews.get("manifest_sha256")==packet["manifest_sha256"] and
                  isinstance(reviews.get("rows"),list),"comparison_review_binding_changed")
    rows = {r["review_id"]:r for r in reviews["rows"]}
    expected = {r["review_id"]:r for r in packet["rows"]}
    journal.check(len(reviews["rows"])==len(rows)==36 and rows.keys()==expected.keys(),
                  "comparison_review_incomplete")
    stats = {name:dict(fully_correct=0,material_errors=0,usage_nanodollars=0,seconds=0)
             for name,*_ in spec.CONDITIONS}
    for result in report["trials"]:
        rid = result["review_id"]
        grades = rows[rid].get("judgments",{})
        fields = {*CHECKS,*MATERIAL,"unnecessary_clarification"}
        journal.check({k:v for k,v in rows[rid].items() if k!="judgments"}==
                      {k:v for k,v in expected[rid].items() if k!="judgments"} and
                      grades.keys()==fields and all(type(v) is bool for v in grades.values()),
                      "comparison_review_invalid_or_changed")
        state = stats[result["trial"].rsplit("/",1)[1]]
        material = any(grades[k] for k in MATERIAL)
        state["material_errors"] += material
        state["fully_correct"] += (result["status"]=="bound" and all(grades[k] for k in CHECKS)
                                   and not material and not grades["unnecessary_clarification"])
        for key in ("seconds","usage_nanodollars"):
            state[key] += sum(op.get(key,0) for op in result["operations"])
    passed = [k for k,v in stats.items() if k!="control" and v["fully_correct"]>=8 and not v["material_errors"]]
    ranked = sorted(passed,key=lambda k:(-stats[k]["fully_correct"],stats[k]["usage_nanodollars"],stats[k]["seconds"],k))
    return dict(conditions=stats,passing_conditions=ranked,recommended=ranked[0] if ranked else None,
                recommendation="request_minimal_integrated_validation" if ranked else "freeze_rag_and_prepare_stage_6_7")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command",choices=("prepare","verify","approval-check","initialize","run","results","review","decision"))
    parser.add_argument("--approval",type=Path)
    parser.add_argument("--review-file",type=Path)
    args = parser.parse_args()
    sealed = manifest()
    path = ART/"manifest.json"
    if args.command=="prepare":
        ART.mkdir(exist_ok=True)
        files.freeze(path,strict_json(encoded(sealed)))
        files.freeze(ART/"approval_template.json",template(files.digest(path)))
        files.freeze(ART/"preservation.json",dict(archived_replay_sha256=HISTORY_PIN,plan_sha256=PLAN_PIN,
            r1_execution_pins=sealed["r1_execution_pins"],live_dispatches=0))
    journal.check(files.review.read(path)==strict_json(encoded(sealed)),"comparison_manifest_changed")
    pin = files.digest(path)
    if args.command in ("prepare","verify"):
        print(pin)
        return
    read_only = args.command in ("results","review","decision")
    approval = approve(args.approval,pin,read_only=read_only)
    binding = dict(manifest_sha256=pin,approval_sha256=approval)
    if args.command=="approval-check":
        print("Comparison approval verified.")
        return
    if read_only:
        with closing(journal.checked_open(STATE,binding,readonly=True)) as db:
            db.execute("begin")
            if args.command=="decision":
                journal.check(args.review_file and args.review_file.is_file(),"completed_comparison_review_required")
                value = decision(results(db,sealed,pin),results(db,sealed,pin,blind=True),
                                 files.review.read(args.review_file))
            else:
                value = results(db,sealed,pin,blind=args.command=="review")
            print(encoded(value))
        return

    def gate():
        journal.check(approve(args.approval,pin)==approval,"comparison_approval_changed")

    with execution_lock(HERE/"comparison.lock.sqlite"):
        gate()
        if args.command=="initialize":
            journal.initialize(STATE,binding)
            print("Comparison journal initialized.")
            return
        with closing(journal.checked_open(STATE,binding)) as db:
            if len(journal.validate(db,sealed))!=len(sealed["cases"]):
                with registry_inputs() as (registry,catalog):
                    transport = HTTPTransport()
                    conditions = {condition["id"]:condition for condition in sealed["conditions"]}
                    journal.run_cases(db,sealed,lambda item,budget:
                        run_trial(item,conditions[item["condition"]],budget,registry,catalog,transport,gate),gate=gate)
        print("Comparison receipts available with results. Semantic review is pending.")


if __name__=="__main__":
    try:
        main()
    except (Blocked,ProviderError,ValueError,OSError) as error:
        raise SystemExit(str(error)) from None
