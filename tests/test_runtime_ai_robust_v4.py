from contextlib import closing
from hashlib import sha256
from types import SimpleNamespace
import sqlite3

import pytest

from evaluation.evidence_validation import routing as route
from evaluation.geographic_hybrid import __main__ as g, geography as geo
from evaluation.runtime_ai import recovery, successor
from evaluation.runtime_ai.provider import MODEL, ProviderError, encoded, strict_json
from evaluation.runtime_ai.reference_v3 import pilot
from evaluation.runtime_ai.robust_v4 import archive, execution as ex, interpretation as v
from evaluation.runtime_ai.robust_v4.__main__ import budget
from test_runtime_ai_offline import Mock
from test_runtime_ai_reference_v3 import entry
from test_wikivoyage_evidence_validation import collection, candidate


def ref(first,last=None):
    return dict(first=f"T{first:03}",last=f"T{first if last is None else last:03}")


def place(span,scope="settlement",**changes):
    return dict(source=span,scope=scope,country=None,region=None,parent_settlement=None) | changes


def parsed(**changes):
    return dict(language="en",canonical_english="When was the museum established?",
        scope_mode="global",places=[],entities=[],neighborhoods=[],constraints=[],exclusions=[],
        intent="Find the establishment date",components=["establishment date"],temporal_intent="durable",
        current_topics=[],translation_uncertainty=None,clarification=None) | changes


class Registry:
    def resolve(self,name,scope,country=None):
        records = {
            ("Bath","settlement"):("100","GB"),("באת","settlement"):("100","GB"),
            ("אזור","district"):("200","GB"),("Орёл","settlement"):("300","RU"),
            ("England","region"):("400","GB"),("Scotland","region"):("401","GB"),
            ("United Kingdom","country"):("GB","GB"),("Canada","country"):("CA","CA"),
        }
        target = records.get((name,scope))
        if name=="Springfield" and scope=="settlement":
            target = {"GB":("900","GB"), "CA":("901","CA")}.get(country)
            if not country:
                return geo.Context("ambiguous","explicit_query",uncertainty="homonym")
        if target and (country is None or country==target[1]):
            return geo.Context(scope,"explicit_query",(geo.Destination(scope,target[0],"explicit_query",target[1]),))
        return geo.Context("unresolved","explicit_query",uncertainty="absent")

    def region_contains(self, region, target):
        return region.identifier=="400" and target.identifier=="100"

    def district_parent(self, district, settlement):
        return (district.identifier,settlement.identifier)==("200","100")


def understand(text,**fields):
    return v.understand(Mock(parsed(**fields)),text,Registry())


def test_source_ranges_keep_original_bytes_and_normalize_only_registry_keys():
    original = "Где\u00a0в Оре\u0308л,\r\nстарый театр?"
    result = understand(original,language="ru",scope_mode="scoped",places=[place(ref(3))],
                        entities=[dict(source=ref(4,5),kind="attraction")])
    assert result.query.original==original and result.original_sha256==sha256(original.encode()).hexdigest()
    assert result.query.destination_ids==(("settlement","300"),)
    assert result.destinations[0].lookup_span=="Орёл"
    bound = result.source_bindings["places"][0]["main"]
    assert original[bound.start:bound.end]==bound.text=="Орёл,"
    assert result.named_entities[0].span=="старый театр?"


def test_hebrew_prefixes_and_neighborhood_parent_are_bound_locally():
    original = "באזור שבבאת בלי מדרגות?"
    result = understand(original,language="he",scope_mode="scoped",
        places=[place(ref(1),"district",parent_settlement=ref(2))],neighborhoods=[ref(1)],exclusions=[ref(3,4)])
    assert result.query.original==original and result.query.destination_ids==(("district","200"),)
    assert result.destinations[0].lookup_span=="אזור" and result.destinations[0].country_code=="GB"
    assert result.source_bindings["places"][0]["parent_settlement"].text=="שבבאת"
    assert result.exclusions==("בלי מדרגות?",)


def test_registry_ambiguity_and_explicit_geographic_roles():
    ambiguous = understand("Springfield",scope_mode="scoped",places=[place(ref(1))])
    assert ambiguous.query.clarification_reason and not ambiguous.query.destination_ids
    qualified = understand("Springfield, Canada",scope_mode="scoped",places=[place(ref(1),country=ref(2))])
    assert qualified.query.destination_ids==(("settlement","901"),)
    region = understand("Bath, England",scope_mode="scoped",places=[place(ref(1),region=ref(2))])
    assert region.query.destination_ids==(("settlement","100"),)
    with pytest.raises(v.Rejection,match="region_qualifier_conflicts"):
        understand("Bath, Scotland",scope_mode="scoped",places=[place(ref(1),region=ref(2))])
    with pytest.raises(v.Rejection,match="country_qualifier_conflicts"):
        understand("Bath, Canada",scope_mode="scoped",places=[place(ref(1),country=ref(2))])
    with pytest.raises(v.Rejection,match="qualifier_role_conflict"):
        understand("Bath, England",scope_mode="scoped",places=[place(ref(1),country=ref(2))])
    with pytest.raises(v.Rejection,match="destination_role_conflict"):
        understand("Bath",scope_mode="scoped",places=[place(ref(1),"country")])


@pytest.mark.parametrize(("query","changes","error"),[
    ("Bath",{"scope_mode":"global","places":[place(ref(1))]},"destination_independence"),
    ("Bath Museum",{"scope_mode":"scoped","places":[place(ref(1))],
                     "entities":[dict(source=ref(1,2),kind="attraction")]},"overlapping"),
    ("Bath Museum",{"scope_mode":"global",
                     "entities":[dict(source=ref(1,2),kind="attraction")]},"destination_independence"),
    ("Bath without stairs",{"scope_mode":"scoped","places":[place(ref(1))]},"unbound_explicit_negation"),
    ("Bath without stairs",{"scope_mode":"scoped","places":[place(ref(1))],
                             "exclusions":[ref(2)]},"unbound_explicit_negation"),
    ("באת בלי מדרגות",{"language":"he","scope_mode":"scoped","places":[place(ref(1))]},
     "unbound_explicit_negation"),
    ("Орёл без лестниц",{"language":"ru","scope_mode":"scoped","places":[place(ref(1))]},
     "unbound_explicit_negation"),
    ("Bath",{"scope_mode":"scoped","places":[place(ref(9))]},"unbound_source"),
    ("Bath England",{"scope_mode":"scoped","places":[place(ref(2,1))]},"unbound_source"),
    ("Bath",{"current_topics":["possibly_current"]},"schema_rejected"),
    ("Bath",{"components":[]},"text_fields"),
])
def test_adversarial_interpretations_reject_unbound_or_unsafe_output(query,changes,error):
    with pytest.raises(v.Rejection,match=error):
        understand(query,**changes)


def test_strict_schema_and_runtime_rule_keep_current_requirement():
    mocked = Mock(parsed(scope_mode="scoped",places=[place(ref(2))]))
    result = v.understand(mocked,"Today Bath",Registry(),required_current=("opening_hours",))
    assert result.query.temporal_intent=="current" and result.query.current_topics==("opening_hours",)
    _,schema,_,data = mocked.calls[0]
    assert schema["$defs"]["Ref"]["properties"]["first"]["enum"]==["T001","T002"]
    assert data["original"]=="Today Bath" and data["units"]==[["T001","Today"],["T002","Bath"]]
    assert "country_code" not in schema["$defs"]["Place"]["properties"]
    for item in schema["$defs"].values():
        assert item["additionalProperties"] is False and set(item["required"])==set(item["properties"])


@pytest.fixture(scope="module")
def historical():
    original,pins,original_rows = recovery.original_inputs()
    older = pilot.predecessor(original_rows)
    queries,vectors = g.development_inputs()
    rows,previous = archive.open_history(original,older,queries,vectors)
    return original,pins,original_rows,older,queries,vectors,rows,previous


def test_all_archived_completed_responses_replay_offline(historical,monkeypatch):
    original,pins,original_rows,older,queries,vectors,rows,previous=historical
    monkeypatch.setattr("evaluation.runtime_ai.provider.HTTPTransport.__call__",
                        lambda *_: pytest.fail("Network transport used"))
    with g.exact.Store() as reader,g.lexical.Retrieval(reader) as adapter:
        engine=g.Hybrid(adapter)
        registry=v.Registry(engine.geography)
        _,restored=successor.admitted(original,pins,original_rows,queries["D01","en"],registry)
        assert restored.interpretation_origin=="locally_recovered_provider_output"
        assert len(pilot.replay_rejected(engine,registry,queries["D01","en"],vectors["D01","en"],restored,older))==2
        d01=archive.audit_d01(rows,previous["D01/en"],engine,queries["D01","en"],vectors["D01","en"],restored)
        assert d01["route"]==route.WEB and len(d01["evidence"])==10
        assert d01["assessment"][0]["claims"][0]["support"]=="complete"
        assert d01["assessment"][0]["claims"][0]["admitted_support"]=="partial"
        d02=archive.failed_interpretation(rows,queries["D02","he"],registry)
        assert len(d02["violations"])==7 and d02["decision"]=="retain_rejection_no_dispatch"
        assert d02["registry_probes"][1]["resolution"]["targets"][0]["identifier"]=="2517117"
    assert archive.open_history(original,older,queries,vectors)==(rows,previous)


def envelope(output):
    return dict(model=MODEL,status="completed",usage=dict(input_tokens=200,output_tokens=50),
        output=[dict(type="message",role="assistant",
                     content=[dict(type="output_text",text=encoded(output))])])


def test_entire_simulated_pilot_completes_with_rejections_and_no_duplicate_dispatch(tmp_path,historical,monkeypatch):
    original,*_,rows,previous=historical
    history=ex.archived_cases(previous)
    plan=budget(original,rows)
    assert plan["maximum_remaining_work"]==dict(requests=48,input_tokens=393216,output_tokens=46800,
                                                nanodollars=505512000,embedding_requests=0)
    assert plan["actual_prior"]["generation_input"]==7219
    limits=original["limits"]
    ex.seed(tmp_path,"test",rows,history,ex.operations(),limits)
    # Synthetic provider responses, kept separate from all real archive data.
    interpretations=iter(({"language":"ru"},
        parsed(),
        parsed(language="he",places=[place(ref(1))]),
        parsed(language="ru"),
        parsed(),
        parsed(language="ru",scope_mode="uncertain")))
    assessments=iter((entry(evidence="E99"),entry(),entry()))
    q={pair:SimpleNamespace(original="A distinct question for "+"/".join(pair)) for pair in ex.v1.SAMPLE}
    sends=[]
    monkeypatch.setattr(ex.pilot,"retrieval",lambda engine,plan,query,vector:
        collection() if plan.query.clarification_reason else collection(candidate("Founded in 1900.")))

    def transport(endpoint,payload):
        sends.append(endpoint)
        if endpoint=="responses/input_tokens":
            return {"input_tokens":200}
        name=payload["text"]["format"]["name"]
        if name=="query_reference_v3":
            return envelope(next(interpretations))
        return envelope(dict(passages=[next(assessments)],joint=None))

    with closing(sqlite3.connect(ex.paths(tmp_path)[0])) as db:
        args=(db,"test",rows,history,limits,lambda:None,None,Registry(),q,dict.fromkeys(q),transport)
        ex.advance(*args)
        finals={case:strict_json(result) for case,result in db.execute("select id,result from cases")}
        assert {case:r["status"] for case,r in finals.items()}=={
            "D01/en":"assessed","D02/he":"interpretation_rejected","D03/ru":"interpretation_rejected",
            "D05/en":"semantic_rejected","D07/he":"interpretation_rejected","D08/ru":"assessed",
            "D09/en":"assessed","D10/ru":"not_assessed"}
        assert finals["D03/ru"]["decision"]["route"]==route.INSUFFICIENT
        assert finals["D05/en"]["decision"]["route"]==route.WEB
        assert finals["D08/ru"]["decision"]["route"]==route.LOCAL
        assert finals["D09/en"]["decision"]["route"]==route.WEB
        assert finals["D10/ru"]["decision"]["route"]==route.CLARIFY
        assert len(sends)==18 and db.execute("select count(*) from attempt").fetchone()==(26,)
        assert not db.execute("select 1 from step where case_id in ('D01/en','D02/he')").fetchall()
        ex.advance(*args)
        assert len(sends)==18


def test_ambiguous_dispatch_and_false_approval_fail_closed(tmp_path,historical):
    original,*_,rows,previous=historical
    history=ex.archived_cases(previous)
    plan,approval=tmp_path/"manifest.json",tmp_path/"approval.json"
    plan.write_text("{}")
    approval.write_text('{"owner_approved":false}')
    with pytest.raises(ProviderError,match="explicit_current_owner_approval_required"):
        ex.authorized("initialize",approval,plan,rows,history,original["limits"],None,None,None,None)
    ex.seed(tmp_path,"test",rows,history,ex.operations(),original["limits"])
    calls=[]

    def timeout(*args):
        calls.append(args)
        raise ProviderError("provider_timeout")

    q={("D03","ru"):SimpleNamespace(original="Example")}
    with closing(sqlite3.connect(ex.paths(tmp_path)[0])) as db:
        args=(db,"test",rows,history,original["limits"],lambda:None,None,Registry(),q,dict.fromkeys(q),timeout)
        with pytest.raises(ProviderError,match="provider_timeout"):
            ex.advance(*args)
        with pytest.raises(ProviderError,match="ambiguous_or_unreconciled"):
            ex.advance(*args)
        assert len(calls)==1 and db.execute("select count(*) from cases").fetchone()==(2,)
        db.execute("update cases set result='{}' where id='D01/en'")
        db.execute("delete from step")
        db.execute("delete from attempt where state='provider_timeout'")
        with pytest.raises(ProviderError,match="inherited_case_changed"):
            ex.verify(db,"test",rows,history,ex.operations(),original["limits"])
