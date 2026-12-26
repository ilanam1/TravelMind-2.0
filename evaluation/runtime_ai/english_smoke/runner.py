"""Four exposed questions through the actual E.2 path. No default live transport."""

from dataclasses import asdict
from datetime import datetime, timezone
from time import perf_counter
from zoneinfo import ZoneInfo

from ..english_answer import observations, providers, service
from ..provider import RATES, strict_json
from ..robust_v4.execution import plan_fields


def accounting(rows):
    generation_input=generation_output=embedding=counts=search_input=search_output=search_calls=cost=0
    for phase,endpoint,raw in rows:
        if not raw:
            continue
        response=strict_json(raw)
        if endpoint=="responses/input_tokens":
            counts+=response["input_tokens"]
            continue
        usage=response["usage"]
        if endpoint=="embeddings":
            embedding+=usage["prompt_tokens"]
            cost+=usage["prompt_tokens"]*RATES[endpoint][0]
        elif phase=="search":
            search_input+=usage["input_tokens"]
            search_output+=usage["output_tokens"]
            search_calls+=sum(i.get("type")=="web_search_call" for i in response["output"])
        else:
            generation_input+=usage["input_tokens"]
            generation_output+=usage["output_tokens"]
    cost+=(generation_input+search_input)*750+(generation_output+search_output)*4500+search_calls*10_000_000
    return dict(generation_input=generation_input,generation_output=generation_output,count_endpoint_input=counts,
        embedding_input=embedding, search_reported_input_including_content_if_reported=search_input,
        search_output=search_output, hosted_tool_items=search_calls,known_usage_nanodollars=cost,
        billing_pending=["token count endpoint invoice treatment","search content split; not added a second time",
                         "hosted tool invoice reconciliation"])


class TraceEngine:
    def __init__(self,engine,trace):
        self.engine,self.trace=engine,trace

    def __getattr__(self,key):
        return getattr(self.engine,key)

    def results(self,*args,**kwargs):
        rows,metrics=self.engine.results(*args,**kwargs)
        chunks=[]
        for row in rows:
            c=row["chunk"]
            chunks.append(dict(chunk_id=c["chunk_id"],parent_occurrence_id=c["parent_occurrence_id"],
                passage=c["chunk_text"],snapshot_sha256=c["snapshot_sha256"].hex(),
                passage_sha256=c["chunk_text_sha256"].hex(),catalog_id=c["catalog_id"],
                source={key:c["article"][key] for key in
                        ("page_id","revision","title","source_url","section_path","attribution","license")}))
        self.trace["retrieved_local_evidence"]=chunks
        return rows,metrics


def proposal_audit(rows,answer):
    admitted={c["claim_id"] for c in answer["attributed_claims"]}
    artifacts={}
    rejected=[]
    for phase,endpoint,raw in rows:
        if phase not in {"generation","verification"} or endpoint!="responses" or not raw:
            continue
        try:
            provider=strict_json(raw)
            parsed=strict_json(provider["output"][0]["content"][0]["text"])
        except (KeyError,IndexError,TypeError,providers.ProviderError):
            parsed={"malformed":True}
        artifacts[phase]=parsed
        if phase=="generation" and isinstance(parsed,dict) and isinstance(parsed.get("claims"),list):
            rejected=[c for c in parsed["claims"] if not isinstance(c,dict) or c.get("claim_id") not in admitted]
    return dict(provider_output=artifacts,not_admitted_proposals=rejected)


def run_question(item,budget,*,engine,registry,catalog,authorities,transport,fetch,cached=None,
                 now=lambda:datetime.now(timezone.utc),gate=lambda:None):
    """Shared entry point for injected tests and an explicitly approved owner run."""
    trace=dict(retrieved_local_evidence=[],observations=[],fault_injection_reached=False)

    class Responses(providers.Responses):
        def send(self,phase,*args,**kwargs):
            if item.get("fault_phase")==phase:
                trace["fault_injection_reached"]=True
                raise providers.Unavailable("controlled_generation_unavailability")
            try:
                return super().send(phase,*args,**kwargs)
            finally:
                budget.sync()

    class Observer(observations.Observer):
        def observe(self,*args):
            try:
                result=super().observe(*args)
                trace["observations"]=[asdict(r) | {"authority":asdict(r.authority) |
                                       {"topics":sorted(r.authority.topics)}} for r in result]
                return result
            finally:
                budget.sync()

    class Answer(service.AnswerService):
        def finish(self,result,**kwargs):
            trace["interpretation"]=plan_fields(result.plan) if result.plan else None
            trace["answerability"]=result.decision
            trace["semantic_assessment"]=result.assessments
            return super().finish(result,**kwargs)

    def send(endpoint,payload):
        gate()
        return transport(endpoint,payload)

    def source(url):
        gate()
        return fetch(url)

    responses=Responses(budget,budget.transport(send))
    observer=Observer(budget,authorities,source,now=now) if authorities else None
    answer=Answer(engine=TraceEngine(engine,trace),registry=registry,catalog=catalog,responses=responses,
                  search=providers.HostedSearch(responses) if observer else None,observer=observer,vectors=cached)
    window=None
    if item.get("timezone"):
        zone=item["timezone"]
        window=observations.CurrentWindow(now().astimezone(ZoneInfo(zone)).date(),zone)
    started=perf_counter()
    result=answer.answer(item["question"],required_current=tuple(item.get("required_current",())),window=window)
    rows=budget.db.execute("select phase,endpoint,reply from dispatches where case_id=? order by id",(item["id"],)).fetchall()
    return dict(case_id=item["id"],question=item["question"],technical_status="complete",
        semantic_quality="pending_manual_review", fault_injection_configured=item.get("fault_phase"),
        latency_seconds=round(perf_counter()-started,4),trace=trace,answer=result,
        proposed_claim_audit=proposal_audit(rows,result),usage=accounting(rows),
        reserved_search_attempts=sum(r["reserved"].get("search",0) for r in budget.receipts))
