"""Opt-in R1 composition, preserving the sealed E.2 implementation and contracts."""

from datetime import datetime, timedelta
from urllib.parse import urlsplit
from zoneinfo import ZoneInfoNotFoundError

from evaluation.evidence_validation import routing as route
from ..english_answer import service as original
from ..english_answer.providers import Unavailable, Unsafe
from ..english_runtime import runtime
from ..provider import ProviderError
from ..reference_v3 import assessment
from ..service import retrieve
from . import extraction, interpretation


class ProposalProvider:
    """Require citations to each selected timing condition and table label as separate excerpts."""
    def __init__(self,provider,refs):
        self.provider,self.refs=provider,refs

    def structured(self,name,schema,prompt,data,**kwargs):
        evidence=[]
        for row in data["evidence"]:
            ref=self.refs[row["id"]]
            evidence.append(row | {k:ref.metadata[k] for k in (
                "effective_period","required_context_refs","schedule_fact","table","row","column")
                if k in ref.metadata})
        result=self.provider.structured(name,schema,prompt+
            "\nFor a schedule claim cite an actual schedule_fact and all its required_context_refs. "
            "A date range or table heading alone is insufficient. Separate table cells remain separate references.",
            data | {"evidence":evidence},**kwargs)
        if not isinstance(result,dict) or not isinstance(result.get("claims"),list):
            return result
        admitted=[]
        for claim in result["claims"]:
            if not isinstance(claim,dict) or not isinstance(claim.get("evidence_refs"),list) or not all(
                    isinstance(k,str) and k in self.refs for k in claim["evidence_refs"]):
                admitted.append(claim)  # The accepted closed schema and ID checks reject malformed proposals.
                continue
            keys=set(claim["evidence_refs"])
            linked=[self.refs[k] for k in keys]
            if any(r.current for r in linked) and (
                not any(r.metadata.get("schedule_fact") for r in linked) or
                any(set(r.metadata.get("required_context_refs",()))-keys for r in linked)):
                continue
            admitted.append(claim)
        return result | {"claims":admitted}


def observed_refs(captures,plan,context,now):
    refs={}
    timing_values=set()
    conflict=any(c.material_conflict for c in captures)
    window=context.get("current_window")
    requires_last=any(extraction.LAST.search(c["question"]) for c in context["components"].values())
    for c in captures:
        authority=c.authority
        url=c.url_receipt["canonical_url"]
        extraction.original.public_url(url)
        if (url!=authority.url or set(authority.destination_ids)!=set(plan.query.destination_ids) or
            {e.casefold() for e in authority.entities}!={e.casefold() for e in plan.entities}):
            raise Unsafe("english_r1_observation_binding")
        aliases={e.block.index:f"W{len(refs)+i:02}" for i,e in enumerate(c.excerpts,1)}
        for e in c.excerpts:
            b=e.block
            current=bool(window and e.effective and not conflict
                         and timedelta(0)<=now-datetime.fromisoformat(c.fetched_utc)<=timedelta(hours=24)
                         and authority.timezone==window["timezone"] and
                         set(context["current_topics"])<=authority.topics)
            alias=aliases[b.index]
            effective=[d.isoformat() for d in e.effective] if e.effective else None
            metadata=dict(observation_id=c.excerpt_identity(e),source_url=url,publisher=authority.publisher,
                retrieved_at_utc=c.fetched_utc,exact_excerpt=b.text,document_sha256=c.document_sha256,
                verified_excerpt_sha256=extraction.sha256(b.text.encode()).hexdigest(),
                provider_response_id=c.response_id,provider_response_sha256=c.response_sha256,
                geo_entity_binding=dict(destinations=authority.destination_ids,entities=authority.entities),
                authority_basis=authority.basis,url_mapping=c.url_receipt,block_index=b.index,tag=b.tag,
                table=b.table,row=b.row,column=b.col,effective_period=effective,
                effective_date_candidate=window["day"] if current else None,time_zone=authority.timezone,
                schedule_fact=e.fact,required_context_refs=[aliases[i] for i in e.dependencies],
                verification_outcome="observed_pending_claim_review")
            refs[alias]=original.Reference(alias,"external",b.text,metadata,tuple(context["components"]),current)
            if current and e.fact and requires_last:
                label=extraction.LAST.search(b.text)
                timing_values.update(extraction.clock_values(b.text[label.end():] if label else b.text))
    return refs, conflict or len(timing_values)>1


class AnswerService(original.AnswerService):
    """Opt in to the new interpretation and extraction with the existing bounded adapters."""
    def answer(self,question,*,required_current=(),window=None):
        if not runtime.admits_english(question):
            return self.finish(runtime.Result("english_required"))
        try:
            plan=interpretation.understand(self.responses.stage("interpretation"),question,
                self.registry,self.catalog,required_current=required_current)
            if plan.query.clarification_reason or plan.query.temporal_intent=="uncertain":
                local=dict(schema="travelmind.local-retrieval/1",context=plan.context,evidence=[])
            else:
                self.engine.scope(plan.context)
                local=retrieve(self.engine,plan,self.vectors)
            result=runtime.assess(plan,local,self.catalog,self.responses.stage("assessment"))
        except ProviderError as error:
            if isinstance(error,Unsafe) or not (isinstance(error,(interpretation.base.Rejection,Unavailable)) or
                                               str(error) in original.SEMANTIC_ERRORS):
                raise
            return original.render("abstention",limit="I couldn't establish a reliable interpretation or answer.",
                                   usage=self.responses.budget.receipts)
        return self.finish(result,window=window)

    def finish(self,result,*,window=None):
        if result.admission!="english" or result.decision["route"] not in (route.WEB,route.LOCAL):
            return super().finish(result,window=window)
        plan=result.plan
        current=original.current_question(plan) or "current_verification_required" in result.decision["reasons"]
        if result.decision["route"]==route.LOCAL and not current:
            return super().finish(result,window=window)
        components=assessment.components(plan)
        context=original.context_for(plan,components,window if current else None)
        if current:
            context["temporal_intent"]="current"
        refs=original.local_references(result,self.engine.adapter.reader) if result.assessments and not current else {}
        covered=set().union(*(set(r.components) for r in refs.values()))
        unresolved=sorted(components.keys()-covered) or sorted(components)
        targeted=context | {"components":{k:components[k] for k in unresolved}}
        unavailable=False
        attempted=False
        conflict=False
        captured={}
        try:
            if not self.search or not self.observer or (current and not window):
                raise Unavailable("external_verification_not_configured")
            if current:
                window.validate(self.observer.now())
            policy=self.observer.policy(plan)
            if not policy:
                raise Unavailable("no_reviewed_authoritative_source")
            domains=tuple(sorted({urlsplit(u).hostname for u in policy}))
            found=self.search.search(original.targeted(context,unresolved),domains)
            attempted=True
            observations=self.observer.observe_selected(found,policy,targeted)
            captured,conflict=observed_refs(observations,plan,targeted,self.observer.now())
            if not conflict:
                refs.update({k:r for k,r in captured.items() if not current or r.current})
        except ZoneInfoNotFoundError:
            unavailable=True
        except ProviderError as error:
            if isinstance(error,Unsafe) or not (isinstance(error,Unavailable) or str(error) in original.SEMANTIC_ERRORS):
                raise
            unavailable=True
        claims=[]
        if refs and not conflict:
            try:
                claims=original.construct(ProposalProvider(self.responses.stage("generation"),refs),
                    ProposalProvider(self.responses.stage("verification"),refs),context,refs,current)
            except ProviderError as error:
                if isinstance(error,Unsafe) or not (isinstance(error,(original.InvalidProposal,Unavailable)) or
                                                   str(error) in original.SEMANTIC_ERRORS):
                    raise
        if claims:
            have={k for c in claims for k in c["component_ids"]}
            outcome="grounded_answer"
            limit=None if have==components.keys() else "Some requested details could not be verified."
        elif conflict:
            outcome,limit="abstention","I found possible conflicts or exceptions and couldn't verify the answer."
        elif unavailable and not attempted:
            outcome,limit="external_verification_required","I still need an authoritative source to verify this information."
        else:
            outcome,limit="abstention","I couldn't verify enough evidence to answer reliably."
        return original.render(outcome,claims,refs,components,limit=limit,usage=self.responses.budget.receipts) | {
            "external_observations":[dict(reference_id=k,**r.metadata) for k,r in captured.items()],
            "schedule_conflict":conflict}
