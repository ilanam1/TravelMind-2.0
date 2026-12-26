from contextlib import closing
from copy import deepcopy
import sqlite3

import pytest
from pydantic import ValidationError

from evaluation.geographic_hybrid import __main__ as g
from evaluation.geographic_hybrid.geography import Context, Destination
from evaluation.runtime_ai import interpretation_v2 as iv2, recovery, successor
from evaluation.runtime_ai.provider import Journal, ProviderError
from test_runtime_ai_offline import understood


def mention(span, lookup, *, country=None, code=None, region=None):
    return dict(span=span,lookup_span=lookup,display_name="Translated label",scope="settlement",
                country_name_span=country,country_code=code,region_span=region)


class Registry:
    def resolve(self, name, *, scope, origin, country=None):
        ids = {("Bath","settlement"):("2656173","GB"), ("באת","settlement"):("2656173","GB"),
               ("Бат","settlement"):("2656173","GB"), ("England","region"):("10972",None),
               ("אנגליה","region"):("10972",None), ("Англия","region"):("10972",None),
               ("Scotland","region"):("18",None), ("United States","country"):("US","US"),
               ("United Kingdom","country"):("GB","GB")}
        target = ids.get((name,scope))
        if name=="Springfield" and scope=="settlement":
            target = {"US":("500","US"),"GB":("900","GB")}.get(country)
            if target is None:
                return Context("ambiguous",origin,uncertainty="Unqualified homonym")
        if target is None:
            return Context("unresolved",origin,uncertainty="No fixture identity")
        return Context(scope,origin,(Destination(scope,target[0],origin,target[1]),))


@pytest.fixture
def registry():
    adapter = iv2.RegistryBindings(Registry())
    adapter.region_contains = lambda region,target: region.identifier=="10972" and target.identifier=="2656173"
    return adapter


@pytest.mark.parametrize(("lang","place","region","attraction","neighborhood","exclusion"), [
    ("en","Bath","England","Bath Museum","Old Town","without stairs"),
    ("he","באת","אנגליה","מוזיאון באת","העיר העתיקה","בלי מדרגות"),
    ("ru","Бат","Англия","Музей Бат","Старый город","без лестниц"),
])
def test_v2_tracks_attractions_qualified_aliases_neighborhoods_and_exclusions(
        registry,lang,place,region,attraction,neighborhood,exclusion):
    span = f"{place}, {region}"
    question = f"{attraction}? {span}. {neighborhood}. {exclusion}."
    payload = understood(language=lang,mentions=[mention(span,place,code="GB",region=region)],
                         entities=[dict(span=attraction,display_name="Bath Museum",kind="attraction")],
                         neighborhoods=[neighborhood],exclusions=[exclusion])
    parsed = iv2.InterpretationV2.model_validate(payload)
    active = Context("settlement","trusted_trip",(Destination("settlement","900","trusted_trip","GB"),))
    result = iv2.bind(parsed,question,registry,trip=active)
    assert result.query.original == question and result.query.destination_ids == (("settlement","2656173"),)
    assert result.entities == (attraction,) and result.exclusions == (exclusion,)
    assert result.neighborhoods == (neighborhood,) and result.destinations[0].region_span == region
    drop = iv2.InterpretationV2.model_validate(payload | {"exclusions":[]})
    assert iv2.bind(drop,question,registry).query.clarification_reason
    assert result.active_trip == active


def test_only_trusted_country_name_can_disambiguate(registry):
    m = mention("Springfield","Springfield",code="US")
    data = understood(mentions=[m])
    guessed = iv2.bind(iv2.InterpretationV2.model_validate(data),"Springfield?",registry)
    assert guessed.query.clarification_reason and not guessed.context.targets
    phrase = "Springfield, United States"
    explicit = iv2.InterpretationV2.model_validate(data | {
        "mentions":[mention(phrase,"Springfield",country="United States")]})
    assert iv2.bind(explicit,phrase+"?",registry).query.destination_ids == (("settlement","500"),)
    missing_code = iv2.InterpretationV2.model_validate(data | {"mentions":[mention("Bath","Bath")]})
    assert iv2.bind(missing_code,"Bath?",registry).context.targets[0].country == "GB"
    false_hint = iv2.InterpretationV2.model_validate(data | {"mentions":[mention("Bath","Bath",code="ZZ")]})
    assert iv2.bind(false_hint,"Bath?",registry).query.clarification_reason


def test_schema_and_binding_reject_invalid_or_invented_geography(registry):
    with pytest.raises(ValidationError, match="country_code"):
        iv2.InterpretationV2.model_validate(understood(mentions=[mention("Bath","Bath",code="England")]))
    for parsed, original in (
        (mention("Bath","Bath"),"Elsewhere"),
        (mention("Bath Museum","Bath"),"Bath Museum?"),
        (mention("Bath","Bath",region="England"),"Bath?"),
    ):
        entities = [dict(span="Bath Museum",display_name="Bath Museum",kind="attraction")] if "Museum" in original else []
        with pytest.raises(ProviderError,match="unbound_destination"):
            iv2.bind(iv2.InterpretationV2.model_validate(understood(mentions=[parsed],entities=entities)),
                     original,registry)
    wrong = iv2.InterpretationV2.model_validate(understood(mentions=[mention("Bath, Scotland","Bath",region="Scotland")]))
    result=iv2.bind(wrong,"Bath, Scotland?",registry)
    assert result.query.clarification_reason and not result.query.destination_ids


@pytest.fixture(scope="module")
def sealed():
    plan, _, rows = recovery.original_inputs()
    queries,_ = g.development_inputs()
    q = queries["D01","en"].original
    return plan,rows,q


def test_real_read_only_replay_with_accepted_registry(sealed,monkeypatch):
    plan,rows,q = sealed
    monkeypatch.setattr("evaluation.runtime_ai.provider.HTTPTransport.__call__",
                        lambda *args: pytest.fail("Recovery tried network dispatch"))
    before = recovery.a.digest(recovery.LEDGER)
    with g.exact.Store() as reader, g.lexical.Retrieval(reader) as adapter:
        registry = iv2.RegistryBindings(g.Hybrid(adapter).geography)
        proof, restored = recovery.make_recovery(recovery.CASE,q,plan,rows,registry)
        assert recovery.admit_recovery(proof,recovery.CASE,q,plan,rows,registry) == restored
    assert recovery.a.digest(recovery.LEDGER)==before==recovery.LEDGER_PIN
    assert proof["raw_model_outcome"]=="unbound_query_interpretation"
    assert proof["origin"]=="locally_recovered_provider_output"
    assert proof["additional_requests"]==proof["additional_reservations"]==0
    assert restored.entities==("Roman Baths",) and restored.context.targets[0].identifier=="2656173"


def test_recovery_rejects_altered_case_question_request_response_or_payload(sealed,registry):
    plan, rows, q = sealed
    with pytest.raises(ProviderError,match="case_or_question"):
        recovery.replay("D02/he",q,plan,rows)
    with pytest.raises(ProviderError,match="case_or_question"):
        recovery.replay(recovery.CASE,q+" ",plan,rows)
    for field in ("result","key","state"):
        changed=deepcopy(rows)
        changed[0][field]+="x"
        with pytest.raises(ProviderError,match="original_response_or_request"):
            recovery.replay(recovery.CASE,q,plan,changed)
    stored=recovery.replay(recovery.CASE,q,plan,rows)
    with pytest.raises(ProviderError,match="payload_or_reservation"):
        stored.structured("different",{},"different",{"original":q})
    proof,_=recovery.make_recovery(recovery.CASE,q,plan,rows,registry)
    proof["registry"]["settlement"]["identifier"]="fake"
    with pytest.raises(ProviderError,match="recovery_artifact_changed"):
        recovery.admit_recovery(proof,recovery.CASE,q,plan,rows,registry)


def test_successor_inherits_cumulative_budget_and_rejects_reset(sealed,tmp_path):
    plan,rows,_=sealed
    limits=plan["limits"]
    accounting=successor.budget(plan,rows)
    assert accounting["existing"]["nanodollars"]==10633500
    assert accounting["maximum_remaining_work"]==dict(requests=60,input_tokens=491520,output_tokens=60600,
                                                     nanodollars=641340000,embedding_requests=0)
    successor.initialize_state(tmp_path,"successor",rows,limits)
    database,marker=successor.state_paths(tmp_path)
    with closing(sqlite3.connect(database)) as db:
        successor.validate_state(db,"successor",rows,successor.operations(plan),limits)
        # Only two original attempts occupy the child before outstanding work.
        assert db.execute("select count(*),sum(cost) from attempt").fetchone()==(2,10633500)
        db.execute("delete from attempt")
        with pytest.raises(ProviderError,match="inherited_reservations"):
            successor.validate_state(db,"successor",rows,successor.operations(plan),limits)
    database.unlink()
    assert marker.is_file()
    with pytest.raises(ProviderError,match="already_initialized"):
        successor.initialize_state(tmp_path,"successor",rows,limits)


def test_unapproved_successor_stops_before_initialized_state(tmp_path):
    plan=tmp_path/"plan.json"
    plan.write_text("{}")
    approval=tmp_path/"approval.json"
    approval.write_text('{"owner_approved":false}')
    with pytest.raises(ProviderError,match="explicit_current_owner_approval"):
        successor.authorized_execution("initialize",type("Args",(),{"approval":approval})(),
                                       None,None,None,plan,None,None,None,None)


def test_modified_immutable_original_artifact_is_rejected(tmp_path,monkeypatch):
    edited = tmp_path/"altered_plan.json"
    edited.write_bytes(recovery.PLAN.read_bytes()+b"\n")
    monkeypatch.setattr(recovery,"PLAN",edited)
    with pytest.raises(ProviderError,match="original_execution_fingerprint"):
        recovery.original_inputs()


def test_journal_rejects_incompatible_resume_payload(sealed,tmp_path):
    plan,rows,_=sealed
    limits=plan["limits"]
    successor.initialize_state(tmp_path,"successor",rows,limits)
    with closing(sqlite3.connect(successor.state_paths(tmp_path)[0])) as db:
        journal=Journal(db,"successor",limits,lambda ep,payload:{"input_tokens":11})
        adapter=successor.scoped_provider(db,journal,"D01/en","assessment")
        assert adapter.send("D01/en","responses/input_tokens",{"test":1},8192)=={"input_tokens":11}
        with pytest.raises(ProviderError,match="payload_changed"):
            adapter.send("D01/en","responses/input_tokens",{"test":2},8192)
        assert db.execute("select count(*) from attempt").fetchone()==(3,)
