"""Archived replays and injected R2 semantic output. Zero network dispatches."""

from hashlib import sha256
from types import SimpleNamespace

import pytest

from evaluation.geographic_hybrid import geography as geo
from evaluation.runtime_ai.english_answer import providers
from evaluation.runtime_ai.english_r2 import audit, comparison, interpretation as r2, service
from evaluation.runtime_ai.robust_v4 import interpretation as base
from test_english_answer_e2 import Transport, draft, envelope, no_network
from test_english_runtime_e1 import LocalCatalog, bath, facts, pinned, pins_to_local, prepared
from test_english_smoke_r1 import EnglishRegistry
from test_runtime_ai_reference_v3 import claim


def fields(**kwargs):
    return dict(places=[],entities=[],constraints=[],exclusions=[],facts=["requested fact"],
                temporal_intent="durable",current_topics=[]) | kwargs


def bind(question, registry=None, **kwargs):
    return r2.bind(r2.SemanticMentions.model_validate(fields(**kwargs)),question,
                   registry or EnglishRegistry(),LocalCatalog())


def test_read_only_replay_every_archived_interpretation(pinned):
    registry = base.Registry(pinned[0].geography)
    before = audit.a.digest(audit.sealed.STATE/"smoke.sqlite")
    current = audit.r1_closeout(registry,pinned[2])
    assert current["terminal_cases"]==3 and current["reserved"]["nanodollars"]==32263500
    assert current["usage"]["known_usage_nanodollars"]==3432000
    assert current["request_status_counts"]["accounted_provider_requests"]==6
    assert current["integrity"]["journal"]==before==audit.a.digest(audit.sealed.STATE/"smoke.sqlite")
    assert all(c["replay"]["predicate"]=="english_unresolved_or_ambiguous_qualifier" and
               not c["fault_reached"] and c["terminal_outcome"]=="abstention" for c in current["interpretations"])
    assert current["interpretations"][2]["diagnostic_without_qualifiers"]=="destination_independence_conflict"
    prior = audit.prior_interpretations(registry,pinned[2])
    assert prior["v2"]["new_interpretations"]==0 and len(prior["v4"])==6
    assert [c["outcome"] for c in prior["original_smoke"]]==["bound","rejected","bound","rejected"]


@pytest.mark.parametrize(("q","data","count","entity"),[
    (comparison.CASES[0][1],fields(places=["Bath, England"],entities=["Roman Baths"],
       facts=["Roman Baths","Bath, England","heating mechanism"]),1,("Roman Baths",)),
    (comparison.CASES[1][1],fields(places=["Bath"],entities=["Roman Baths"],constraints=["today"],
       facts=["last admission time","Roman Baths","Bath","today"]),1,("Roman Baths",)),
    (comparison.CASES[2][1],fields(places=["Bath's baths"],facts=["who built the baths","settlement name"]),2,()),
])
def test_new_schema_injected_with_real_registry(q,data,count,entity,pinned):
    class Model:
        def structured(self, name, schema, instructions, payload):
            assert name==r2.WIRE and schema["additionalProperties"] is False
            assert set(schema["required"])==set(data) and payload=={"original":q}
            return data
    plan = r2.understand(Model(),q,base.Registry(pinned[0].geography),pinned[2])
    assert plan.query.original==q and plan.original_sha256==sha256(q.encode()).hexdigest()
    assert plan.query.destination_ids==(("settlement","2656173"),)
    assert len(plan.components)==count and plan.entities==entity
    if "today" in q:
        assert plan.query.temporal_intent=="current" and plan.query.current_topics==("opening_hours",)


@pytest.mark.parametrize(("q","places","expected"),[
    ("What museums are in Paris, France?",["Paris","France"],(("settlement","1001"),)),
    ("Which of London’s museums have a garden?",["London's museums"],(("settlement","1002"),)),
    ("Which of New York City's parks are on the river?",["New York City"],(("settlement","1003"),)),
    ("What is in St John’s?",["St John's"],(("settlement","401"),)),
    ("Can you compare Paris and London?",["London","Paris"],(("settlement","1001"),("settlement","1002"))),
    ("What is Springfield, Canada known for?",["Springfield, Canada"],(("settlement","901"),)),
])
def test_qualifiers_plural_and_possessives(q,places,expected):
    plan = bind(q,places=places)
    assert plan.query.destination_ids==expected and not plan.query.clarification_reason
    for source in plan.source_bindings["semantic_place_mentions"]:
        assert q[source.start:source.end]==source.text


def test_unicode_with_exact_source_offsets():
    class Registry(EnglishRegistry):
        def resolve(self,name,scope,country=None):
            if name=="São Paulo" and scope=="settlement":
                return geo.Context(scope,"explicit_query",(geo.Destination(scope,"9001","explicit_query","BR"),))
            return super().resolve(name,scope,country)
    question="What is São  Paulo’s history, and where is Praça do Comércio?"
    plan = bind(question,Registry(),places=["são paulo's","são paulo's"],entities=["Praça do Comércio"],
                facts=["city history","location of the square"])
    assert plan.query.destination_ids==(("settlement","9001"),)
    assert plan.entities==("Praça do Comércio",) and len(plan.components)==2
    span,_ = plan.source_bindings["entities"][0]
    assert span.text==question[span.start:span.end]=="Praça do Comércio"
    assert "mention_presentation_bound_to_original" in plan.source_bindings["normalization_receipts"]
    assert "duplicate_mentions_removed" in plan.source_bindings["normalization_receipts"]


def test_ambiguity_missing_places_and_conflicts():
    p = bind("What is Springfield known for?",places=["Springfield"])
    assert p.query.clarification_reason and not p.query.destination_ids
    p = bind("What architecture is typical in Paris?",places=[])
    assert p.query.clarification_reason and not p.query.destination_ids
    p = bind("What do historic museums have in common worldwide?")
    assert p.context.scope=="global"
    with pytest.raises(base.Rejection,match="country_qualifier_conflicts"):
        bind("What is Bath, Canada known for?",places=["Bath, Canada"])
    with pytest.raises(base.Rejection,match="country_qualifier_conflicts"):
        bind("What is Bath, Canada known for?",places=["Bath"])
    with pytest.raises(base.Rejection,match="unbound_or_repeated"):
        bind("What is Paris known for?",places=["London"])
    with pytest.raises(base.Rejection,match="unbound_or_repeated"):
        bind("Compare the museums of Paris and Paris.",places=["Paris"])


def test_negation_and_material_constraint_binding():
    question = "What museums in Paris, France have a garden, excluding the Louvre?"
    p = bind(question,places=["Paris","France"],constraints=["have a garden"],exclusions=["excluding the Louvre"],
             facts=["museums with gardens","Paris","have a garden"])
    assert p.exclusions==("excluding the Louvre",) and "have a garden" in p.query.constraints
    assert p.components==("museums with gardens",)
    with pytest.raises(base.Rejection,match="unbound_explicit_negation"):
        bind(question,places=["Paris","France"])
    with pytest.raises(base.Rejection,match="unbound_or_repeated"):
        bind(question,places=["Paris","France"],constraints=["open on Mondays"])


def test_comparison_caps_and_exact_payload_format():
    plan = comparison.plan()
    assert plan["limits"]==dict(provider_requests=72,input_tokens_reserved=147456,output_tokens_reserved=21600,
                              nanodollars=329004000,retries=0,embedding_requests=0,search=0,observations=0)
    assert not plan["owner_approved"]
    _,module,model,effort,*_ = comparison.CONDITIONS[-1]
    request = comparison.count_payload(module,model,comparison.CASES[-1][1])
    assert comparison.generation_payload(request,effort,1984)["reasoning"]=={"effort":"low"}
    with pytest.raises(base.ProviderError,match="exceeds_reservation"):
        comparison.generation_payload(request,effort,1985)


def test_opt_in_answer_path_uses_r2_and_preserves_local_grounding(pinned,bath):
    q = "Who built the Roman Baths in Bath?"
    rows = pins_to_local(pinned,bath,[0],prepared(q))["evidence"]
    engine = SimpleNamespace(adapter=pinned[1],counts={},scope=lambda _:None,
        channels=lambda *a,**kw:({}, {}, 0),results=lambda _: (rows,{}))
    class Injected(Transport):
        def __call__(self, endpoint, payload):
            if endpoint=="responses" and payload.get("text",{}).get("format",{}).get("name")==r2.WIRE:
                self.calls.append((endpoint,payload))
                return envelope(fields(places=["Bath"],entities=["Roman Baths"],facts=["who built the baths"]))
            return super().__call__(endpoint,payload)
    t = Injected([draft()],assessment=dict(passages=[facts(claims=[claim(span="E01.S02")])],joint=None))
    svc = service.AnswerService(engine=engine,registry=base.Registry(pinned[0].geography),catalog=pinned[2],
                               responses=providers.Responses(providers.Budget(),t),vectors=lambda _:(None,None))
    answer = svc.answer(q)
    assert answer["complete"] and answer["citations"][0]["kind"]=="local"
    assert not any("tools" in payload for _,payload in t.calls)
