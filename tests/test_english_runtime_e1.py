"""Exposed development fixtures. All new interpretation/assessment responses are injected."""

from dataclasses import replace

import pytest

from evaluation.evidence_validation import routing as route
from evaluation.geographic_hybrid import __main__ as g, geography as geo
from evaluation.geographic_hybrid.retrieval import Hit
from evaluation.runtime_ai import __main__ as original, recovery, successor
from evaluation.runtime_ai.english_runtime import runtime as rt
from evaluation.runtime_ai.english_runtime.catalog import Catalog, Listing, name_key
from evaluation.runtime_ai.reference_v3 import pilot
from evaluation.runtime_ai.robust_v4 import archive, execution as v4, interpretation as base
from evaluation.runtime_ai.robust_v4.__main__ import MANIFEST
from test_runtime_ai_offline import Mock
from test_runtime_ai_reference_v3 import binding, claim, entry
from test_runtime_ai_robust_v4 import Registry, parsed, place, ref

ROOT=recovery.ROOT
CLOSE=ROOT/"final_closeout_v1"


class LocalCatalog:
    def __init__(self,*rows):
        self.rows=rows

    def listings(self,*,names=(),ids=()):
        return tuple(r for r in self.rows if r.identity in ids or name_key(r.name) in {name_key(n) for n in names})


class FixtureRegistry(Registry):
    def resolve(self,name,scope,country=None):
        if name in {"St John's","New Town"} and scope=="settlement":
            return geo.Context(scope,"explicit_query",(geo.Destination(scope,"401","explicit_query","GB"),))
        return super().resolve(name,scope,country)


@pytest.mark.parametrize("question",[
    "Where is Praça do Comércio?", "What can I see in Москва?", "How do I get to מגדל דוד?",
    "Can I visit São Tomé?", "Where is Shinjuku Gyoen?", "Describe the Saint-Étienne museum.",
    "Is 東京駅 open?", "Where’s 東京駅?",
])
def test_english_admission_with_foreign_names(question):
    assert rt.admits_english(question)


@pytest.mark.parametrize("question",["¿Dónde está el museo?", "איפה נמצא המוזיאון?", "Где музей?",
    "Where находится этот прекрасный городской музей для местной истории?",
    "Bonjour tout le monde", "Louvre?", ""])
def test_clear_english_requirement_before_any_injected_work(question):
    answer=rt.evaluate(question,engine=None,registry=None,catalog=None,query_provider=None,
                       assessment_provider=None,vectors=None)
    assert answer.admission=="english_required" and "English" in answer.message


@pytest.mark.parametrize(("question","span","lookup"),[
    ("What is Bath's oldest sight?",ref(3),"Bath"),
    ("What is Bath’s oldest sight?",ref(3),"Bath"),
    ("What is (New Town’s), oldest sight?",ref(3,4),"New Town"),
    ("What is in St John’s?",ref(4,5),"St John's"),
])
def test_english_places_keep_verbatim_spans(question,span,lookup):
    data=parsed(scope_mode="scoped",places=[place(span)])
    plan=rt.understand(Mock(data),question,FixtureRegistry(),LocalCatalog())
    assert plan.query.original==question and plan.destinations[0].lookup_span==lookup
    source=plan.source_bindings["places"][0]["main"]
    assert question[source.start:source.end]==source.text


def test_pinned_explicit_region_and_country_qualifiers_are_still_enforced():
    plan=rt.understand(Mock(parsed(scope_mode="scoped",places=[place(ref(3),region=ref(4))])),
        "What is Bath, England known for?",FixtureRegistry(),LocalCatalog())
    assert plan.query.destination_ids==(("settlement","100"),)
    plan=rt.understand(Mock(parsed(scope_mode="scoped",places=[place(ref(3),country=ref(4))])),
        "What is Springfield, Canada known for?",FixtureRegistry(),LocalCatalog())
    assert plan.query.destination_ids==(("settlement","901"),)
    with pytest.raises(base.Rejection,match="country_qualifier_conflicts"):
        rt.understand(Mock(parsed(scope_mode="scoped",places=[place(ref(3),country=ref(4))])),
            "What is Bath, Canada known for?",FixtureRegistry(),LocalCatalog())


@pytest.mark.parametrize(("address","country","page_row","expected"),[
    ("Main Street, Springfield","GB",("900",),True),
    ("Main Street","GB",("900",),False),
    ("Main Street, Springfield","GB",("901",),False),
    ("Main Street, Springfield","CA",("900",),False),
])
def test_homonym_needs_exact_listing_locality_country_and_linked_page(address,country,page_row,expected):
    class Finder(FixtureRegistry):
        registry=type("Inventory",(),{"db":type("DB",(),{"execute":lambda *a:
            type("Cursor",(),{"fetchone":lambda s:page_row})()})()})()
    listing=Listing("poi:x","x","101","Memorial Museum","Springfield",address,country,
                    "single_polygon_candidate",None)
    question="Where is Springfield’s Memorial Museum?"
    data=parsed(scope_mode="scoped",places=[place(ref(3))],
                entities=[dict(source=ref(4,5),kind="attraction")])
    result=rt.understand(Mock(data),question,Finder(),LocalCatalog(listing))
    assert bool(result.query.destination_ids)==expected
    if expected:
        assert result.query.destination_ids==(("settlement","900"),)
        assert result.source_bindings["catalog_corroboration"][0]["catalog_id"]=="poi:x"
    else:
        value=rt.assess(result,dict(schema="travelmind.local-retrieval/1",context=result.context,evidence=[]),
                        LocalCatalog(listing),None)
        assert value.decision["route"]==route.CLARIFY


def test_only_redundant_components_removed_and_negation_kept():
    source="What is the last admission today, without a reservation?"
    args=parsed(components=["last admission","today","whether a reservation is required"],
                constraints=[ref(6)],exclusions=[ref(7,9)])
    output=rt.understand(Mock(args),source,FixtureRegistry(),LocalCatalog())
    assert output.components==("last admission","whether a reservation is required")
    assert output.query.temporal_intent=="current" and output.exclusions==("without a reservation?",)
    with pytest.raises(base.Rejection,match="unbound_explicit_negation"):
        rt.understand(Mock(args | {"exclusions":[]}),source,FixtureRegistry(),LocalCatalog())


@pytest.fixture(scope="module")
def pinned():
    with g.exact.Store() as reader,g.lexical.Retrieval(reader) as adapter:
        yield g.Hybrid(adapter),adapter,Catalog()


def test_archived_d05_regression_binds_possessive_without_forcing_a_city(pinned):
    engine,_,catalog=pinned
    d05=archive.a.review.read(CLOSE/"case_audit.json")["D05/en"]
    result=rt.bind(base.Interpretation.model_validate(d05["raw_interpretation"]),base.Source(d05["original"]),
                   base.Registry(engine.geography),catalog)
    assert result.source_bindings["places"][0]["main"].text=="Hiroshima's"
    assert result.query.destination_ids==() and result.query.clarification_reason
    assert result.source_bindings["lookup_keys"]==[
        dict(scope="settlement",source_form="Hiroshima's",lookup_key="Hiroshima")]
    assert result.components==("learn about individual victims and survivors",)
    assert not catalog.listings(names=("Peace Memorial Hall",))


@pytest.fixture(scope="module")
def bath():
    return archive.a.review.read(ROOT/"robust_v4/artifacts_v1/d01_assessment_audit.json")["evidence"]


def prepared(question,components=("who built the baths",),*,entity="Roman Baths",current=False):
    query=route.UnderstoodQuery(question,"en",destination_ids=(("settlement","2656173"),),
                                current_topics=("opening_hours",) if current else ())
    context=geo.Context("settlement","explicit_query",(geo.Destination("settlement","2656173","explicit_query","GB"),))
    mention=base.old.DestinationMention(span="Bath",lookup_span="Bath",display_name="Bath",scope="settlement",
                                       country_name_span=None,country_code="GB",region_span=None)
    return base.RuntimePlan(query,context,components,entities=(entity,) if entity else (),destinations=(mention,))


def pins_to_local(pinned,bath,positions,plan):
    engine,adapter,_=pinned
    hits=[]
    for pos in positions:
        row=adapter.db.execute("select * from occurrence where chunk_id=?",(bath[pos]["chunk_id"],)).fetchone()
        assert row is not None
        hits.append(Hit(row,"lexical",len(hits)+1,0.0,"exposed_pinned_fixture","direct_settlement"))
    evidence,_=engine.results({"lexical":hits})
    for selected,row in zip(positions,evidence,strict=True):
        projected=route.project(row,plan.query,{})
        assert (projected.evidence_id,projected.passage,projected.revision)==(
            bath[selected]["evidence_id"],bath[selected]["passage"],bath[selected]["revision"])
    return dict(schema="travelmind.local-retrieval/1",context=plan.context,evidence=evidence)


def facts(n=1,claims=None,*,geo_span=None,entity="compatible",**fields):
    alias=f"E{n:02}"
    return entry(alias,claims=claims,geography=binding("compatible",[geo_span or f"{alias}.S02"]),
                 entity=binding(entity,[]),**fields)


def result(pinned,bath,plan,positions,passages,joint=None):
    return rt.assess(plan,pins_to_local(pinned,bath,positions,plan),pinned[2],
                     Mock(dict(passages=passages,joint=joint)))


def test_A_B_pinned_single_passage_sufficient_and_multiple_components(pinned,bath):
    p=prepared("Who built the Roman Baths in Bath?")
    facts1=claim(span="E01.S02",observation="The Romans built the baths.")
    s=result(pinned,bath,p,[0],[facts(claims=[facts1],entity="uncertain")])
    assert s.decision["route"]==route.LOCAL and s.assessments[0]["entity_basis"]=="exact_catalog_listing_identity"
    assert s.assessments[0]["claims"][0]["citations"][0]["quote"]==bath[0]["passage"][13:152]
    p=replace(p,components=("who built the baths","what supplies the water"))
    labels=[facts1,claim("C02","E01.S03",observation="Mineral hot springs supply the baths.")]
    assert result(pinned,bath,p,[0],[facts(claims=labels)]).decision["route"]==route.LOCAL


def test_C_D_joint_coverage_and_partial_pinned_support(pinned,bath):
    p=prepared("Who built Bath's baths and what was the Roman settlement called?",
               ("who built the baths","Roman settlement name"),entity="")
    first=facts(claims=[claim(span="E01.S02",observation="Built by the Romans.")])
    second=facts(2,[claim("C02","E02.S03",observation="The Roman settlement was Aquae Sulis.")],
                 geo_span="E02.S01")
    joint=dict(evidence_ids=["E01","E02"],compatible=True,reason="Different passages cover the two historical facts.")
    valid=result(pinned,bath,p,[0,5],[first,second],joint)
    assert valid.decision["route"]==route.LOCAL and len(valid.decision["joint_evidence_ids"])==2
    partial=result(pinned,bath,p,[0],[first])
    assert partial.decision["route"]==route.WEB and partial.decision["reasons"]==["insufficient_support"]


def test_E_same_city_different_linked_attraction_and_F_unsupported_mechanism(pinned,bath):
    p=prepared("Who built the Roman Baths in Bath?")
    first=facts(claims=[],missing=["C01"])
    other=facts(2,[claim(span="E02.S02",observation="Claims the nearby attraction proves the requested fact.")],
                geo_span="E02.S01")
    guarded=result(pinned,bath,p,[0,6],[first,other])
    assert guarded.decision["route"]==route.WEB and guarded.assessments[1]["entity_basis"]=="different_catalog_listing"
    assert guarded.decision["verdicts"][1]["geography"]=="incompatible"
    nearby=other | {"entity":binding("compatible",["E02.S01","E02.S02"])}
    uncertain=result(pinned,bath,p,[0,1],[first,nearby])
    assert uncertain.decision["route"]==route.WEB and uncertain.assessments[1]["entity"]=="uncertain"
    p=prepared("What heats the water in the Roman Baths in Bath?",("what heats the water",))
    inference=claim(span="E01.S03",basis="explicit_explanation",observation="The hot springs are the heating mechanism.")
    unsupported=result(pinned,bath,p,[0],[facts(claims=[inference])])
    assert unsupported.decision["route"]==route.WEB and unsupported.assessments[0]["claims"][0]["admitted_support"]=="partial"


def test_G_H_I_missing_current_and_simulated_conflict(pinned,bath):
    p=prepared("Who built the Roman Baths in Bath?")
    assert result(pinned,bath,p,[],[]).decision["reasons"]==["missing_or_invalid_local_evidence"]
    first=facts(claims=[claim(span="E01.S02",observation="Built by the Romans.")])
    current=result(pinned,bath,replace(p,query=replace(p.query,current_topics=("opening_hours",))),[0],[first])
    assert current.decision["route"]==route.WEB and "current_verification_required" in current.decision["reasons"]
    # A deliberately injected conflict signal tests routing. These exact passages receive no historical relabeling.
    conflict=result(pinned,bath,p,[0,5],[first,facts(2,[],conflicting=True)])
    assert conflict.decision["route"]==route.WEB and "conflicting_evidence" in conflict.decision["reasons"]


def test_read_only_hybrid_D09_with_existing_query_vector(pinned):
    engine,_,catalog=pinned
    questions,vectors=g.development_inputs()
    pair=("D09","en")
    d09=archive.a.review.read(CLOSE/"case_audit.json")["D09/en"]
    mock=Mock(d09["raw_interpretation"])

    class NoLastAdmission:
        def structured(self,_,schema,prompt,data,**kwargs):
            assert tuple(data["components"])==("C01",)
            return dict(passages=[entry(item["id"],claims=[],missing=["C01"],relevance="irrelevant")
                                  for item in data["evidence"]],joint=None)

    def cached(text):
        assert text==questions[pair].original
        return questions[pair].vector_key,vectors[pair]

    evaluated=rt.evaluate(questions[pair].original,engine=engine,registry=base.Registry(engine.geography),
        catalog=catalog,query_provider=mock,assessment_provider=NoLastAdmission(),vectors=cached,
        required_current=("opening_hours",))
    assert evaluated.plan.components==("last admission time",)
    assert evaluated.decision["route"]==route.WEB and len(evaluated.decision["verdicts"])==10
    assert "current_verification_required" in evaluated.decision["reasons"]


def test_historical_preservation():
    a=archive.a
    g.preflight()
    frozen=a.review.read(CLOSE/"preservation.json")
    plan,pins,rows=recovery.original_inputs()
    older=pilot.predecessor(rows)
    q,v=g.development_inputs()
    archive.open_history(plan,older,q,v)
    db,marker=v4.paths(successor.STATE)
    approval=recovery.APPROVAL.with_name("owner_runtime_ai_successor_v4_approval.json")
    assert {k:a.digest(p) for k,p in dict(plan=MANIFEST,journal=db,marker=marker,approval=approval).items()}==frozen["v4"]
    assert original.preservation()==frozen["historical_evaluation"]
    assert all(a.digest(ROOT/"artifacts_v1"/n)==h for n,h in frozen["oracle_artifacts"].items())
    assert a.digest(a.INPUTS/"fresh_holdout_protocol.json")==frozen["multilingual_protocol_sha256"]
