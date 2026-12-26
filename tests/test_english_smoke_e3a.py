"""The owner runner with injected provider/source transports and no network."""

from contextlib import closing
from datetime import datetime, timezone
from types import SimpleNamespace
import json
import socket

import pytest

from evaluation.evidence_validation import routing as route
from evaluation.geographic_hybrid import __main__ as g
from evaluation.runtime_ai.english_answer import observations as obs, providers as p
from evaluation.runtime_ai.english_smoke import __main__ as cli, journal, runner
from evaluation.runtime_ai.provider import encoded
from evaluation.runtime_ai.robust_v4 import interpretation
from test_english_answer_e2 import Transport, draft, envelope, verdict
from test_english_runtime_e1 import bath, facts, pinned, pins_to_local, prepared
from test_runtime_ai_reference_v3 import claim, entry
from test_runtime_ai_robust_v4 import parsed, place, ref

NOW=datetime(2026,12,14,12,0,tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def network_blocked(monkeypatch):
    def blocked(*args,**kwargs):
        pytest.fail("Network attempted by offline smoke test.")
    monkeypatch.setattr(socket,"create_connection",blocked)
    monkeypatch.setattr(socket,"getaddrinfo",blocked)
    monkeypatch.setattr(cli.HTTPTransport,"__call__",blocked)


def data():
    cases=[]
    for id,q,origin,zone in cli.QUESTIONS:
        row=dict(id=id,question=q,origin=origin,timezone=zone)
        if id=="C":
            row.update(required_current=["opening_hours"])
        if id=="D":
            row.update(fault_phase="generation")
        cases.append(row)
    return dict(cases=cases,limits_case=cli.LIMITS,limits_total={k:v*4 for k,v in cli.LIMITS.items()})


def query_response(item):
    by_id={
        "A":(7,(4,5),["who built the baths"]),
        "B":(10,(7,8),["what heats the water"]),
        "C":(11,(8,9),["last admission time"]),
        "D":(3,None,["who built the baths","Roman settlement name"]),
    }
    id=item["id"]
    pos,entity,components=by_id[id]
    named=[dict(source=ref(*entity),kind="attraction")] if entity else []
    where=place(ref(pos),region=ref(11) if id=="B" else None)
    return parsed(scope_mode="scoped",places=[where],entities=named,canonical_english=item["question"],
                  components=components,temporal_intent="current" if id=="C" else "durable")


class Injected(Transport):
    def __init__(self,item,*,mode="ok"):
        self.item,self.mode=item,mode
        id=item["id"]
        claims={"A":draft(),"B":draft(("W01",),text="Hot rocks heat the spring water underground."),
                "C":draft(("W01",),text="Last admission today is 4 pm.",current=True),
                "D":draft()}
        first=claims[id]
        if mode=="invalid_ref":
            first=first | {"evidence_refs":["W99"]}
        super().__init__([first],[verdict("A01",entails_claim=mode!="unsupported",
                                        entity_matches=mode!="wrong_entity",
                                        geography_matches=mode!="wrong_destination")],
            query=query_response(item),urls=tuple(r["url"] for r in cli.AUTHORITIES.get(id,())[:1]),
            search_error=p.Unavailable("injected_provider_unavailable") if mode=="provider_down" else None)

    def __call__(self,ep,payload):
        if ep=="responses" and payload.get("text",{}).get("format",{}).get("name")=="reference_assessment_v1":
            self.calls.append((ep,payload))
            if self.mode=="semantic_rejected":
                return envelope({"passages":[],"joint":None})
            from evaluation.runtime_ai.provider import strict_json
            rows=strict_json(payload["input"])["evidence"]
            if self.item["id"]=="A":
                return envelope(dict(passages=[facts(claims=[claim(span="E01.S02")])],joint=None))
            if self.item["id"]=="D":
                return envelope(dict(passages=[
                    facts(claims=[claim(span="E01.S02")]),
                    facts(2,[claim("C02","E02.S03")],geo_span="E02.S01")],
                    joint=dict(evidence_ids=["E01","E02"],compatible=True,reason="Both components have support.")))
            return envelope(dict(passages=[entry(r["id"],claims=[],missing=["C01"],relevance="irrelevant")
                                           for r in rows],joint=None))
        return super().__call__(ep,payload)


def smoke_case(pinned,bath,item,budget,*,mode="ok"):
    id=item["id"]
    real,adapter,catalog=pinned
    cached_queries,vectors=g.development_inputs()
    provider=Injected(item,mode=mode)
    if id in {"B","C"} and mode=="ok":
        # Exercise actual dense/lexical fusion for the existing exact compatible cached queries.
        pair=tuple(item["origin"].split("/"))
        engine=real

        def vector(text):
            assert text==cached_queries[pair].original
            return cached_queries[pair].vector_key,vectors[pair]
    else:
        # New exposed text has no cached vector. Fixed pinned passage selections are used offline.
        plan=prepared(item["question"],entity="" if id=="D" else "Roman Baths")
        rows=pins_to_local(pinned,bath,[0,5] if id=="D" else [0],plan)["evidence"]
        engine=SimpleNamespace(adapter=adapter,counts={},scope=lambda context:None,
                               channels=lambda *a,**kw:({}, {}, 0),results=lambda channels:(rows,{}))
        vector=lambda _:(None,None)
    authorities=tuple(obs.Authority(**(config | {"destination_ids":tuple(map(tuple,config["destination_ids"])),
        "entities":tuple(config["entities"]),"topics":frozenset(config["topics"])}))
        for config in cli.AUTHORITIES.get(id,()))

    def fetch(url):
        assert url in {x.url for x in authorities}
        if mode=="source_down":
            raise p.Unavailable("injected_source_unavailable")
        text=("Last admission on 2026-12-14 is 4 pm." if id=="C" else
              "The spring water is heated by hot rocks underground.")
        if mode=="no_date":
            text="Last admission is 4 pm."
        return "text/html",f"<p>{text}</p>".encode()

    return runner.run_question(item,budget,engine=engine,registry=interpretation.Registry(real.geography),
        catalog=catalog,authorities=authorities,transport=provider,fetch=fetch,cached=vector,now=lambda:NOW)


def test_full_four_case_simulation_and_no_duplicate_dispatch(tmp_path,pinned,bath):
    root=tmp_path/"run"
    binding={"test":"no_live"}
    manifest=data()
    journal.initialize(root,binding)
    with closing(journal.checked_open(root,binding)) as db:
        journal.run_cases(db,manifest,lambda item,budget:smoke_case(pinned,bath,item,budget))
        results={k:json.loads(r) for k,r in db.execute("select id,result from cases")}
        assert [r["answer"]["outcome"] for r in results.values()]==[
            "grounded_answer","grounded_answer","grounded_answer","abstention"]
        a,b,c,d=results.values()
        assert a["reserved_search_attempts"]==0 and a["answer"]["citations"][0]["kind"]=="local"
        assert b["reserved_search_attempts"]==1 and len(b["trace"]["retrieved_local_evidence"])==10
        assert b["trace"]["answerability"]["route"]==route.WEB
        assert c["answer"]["citations"][0]["effective_date"]=="2026-12-14"
        assert c["answer"]["citations"][0]["time_zone"]=="Europe/London"
        assert d["trace"]["fault_injection_reached"]
        assert d["reserved_search_attempts"]==0 and d["answer"]["citations"]==[]
        assert all(r["semantic_quality"]=="pending_manual_review" for r in results.values())
        assert journal.totals(db)["requests"]<=40 and journal.totals(db)["nanodollars"]<=754064960
        assert db.execute("select count(*) from dispatches where reply is not null").fetchone()[0]>0
        journal.run_cases(db,manifest,lambda *_:pytest.fail("A completed case was replayed"))


@pytest.mark.parametrize(("id","mode","outcome"),[
    ("C","no_date","abstention"),("B","wrong_entity","abstention"),("B","wrong_destination","abstention"),
    ("B","unsupported","abstention"),("B","invalid_ref","abstention"),("A","semantic_rejected","external_verification_required"),
    ("B","provider_down","external_verification_required"),("B","source_down","abstention"),
])
def test_smoke_terminal_accounted_failures(tmp_path,pinned,bath,id,mode,outcome):
    root=tmp_path/"run"
    manifest=data()
    item=next(r for r in manifest["cases"] if r["id"]==id)
    manifest["cases"]=[item]
    journal.initialize(root,{})
    with closing(journal.checked_open(root,{})) as db:
        journal.run_cases(db,manifest,lambda case,budget:smoke_case(pinned,bath,case,budget,mode=mode))
        row=json.loads(db.execute("select result from cases").fetchone()[0])
    assert row["technical_status"]=="complete" and row["answer"]["outcome"]==outcome
    assert row["answer"]["citations"]==[]


def test_false_approval_and_private_ips_fail_closed(tmp_path):
    path=tmp_path/"owner.json"
    path.write_text(encoded(cli.template("pin")),encoding="utf-8")
    with pytest.raises(p.Unsafe,match="explicit_same_day"):
        cli.approve(path,"pin",today="2026-12-14")
    value=cli.template("pin") | dict(owner_approved=True,pricing_verified_on="2026-12-14",
        account_and_request_contract_confirmed=True,public_authorities_reviewed=True,
        public_addresses={host:"127.0.0.1" for host in cli.HOSTS})
    path.write_text(encoded(value),encoding="utf-8")
    with pytest.raises(p.Unsafe,match="ipv4"):
        cli.approve(path,"pin",today="2026-12-14")


def test_run_command_rejects_false_approval_before_state_or_key_access(tmp_path,monkeypatch):
    tmp_manifest=tmp_path/"manifest.json"
    tmp_manifest.write_text(encoded(data()),encoding="utf-8")
    (tmp_path/"preservation.json").write_text("{}",encoding="utf-8")
    approval=tmp_path/"false.json"
    approval.write_text(encoded(cli.template(cli.a.digest(tmp_manifest))),encoding="utf-8")
    monkeypatch.setattr(cli,"MANIFEST",tmp_manifest)
    monkeypatch.setattr(cli,"OUT",tmp_path)
    monkeypatch.setattr(cli,"STATE",tmp_path/"must_not_exist")
    monkeypatch.setattr(cli,"preservation",lambda:({},None,None))
    monkeypatch.setattr(cli,"build_manifest",lambda *_:data())
    monkeypatch.setattr(cli,"os",SimpleNamespace())
    monkeypatch.setattr("sys.argv",["smoke","run","--approval",str(approval)])
    with pytest.raises(p.Unsafe,match="explicit_same_day"):
        cli.main()
    assert not cli.STATE.exists()


def test_budget_ambiguous_dispatch_duplicate_and_missing_state(tmp_path):
    root=tmp_path/"run"
    manifest=data()
    journal.initialize(root,{})
    sends=[]
    with closing(journal.checked_open(root,{})) as db:
        with db:
            db.execute("insert into cases(id) values ('A')")
        b=journal.DurableBudget(db,"A",manifest)
        with pytest.raises(p.BudgetLimit):
            b.reserve("search",nanodollars=754064961)

        def transport(*args):
            sends.append(args)
            return {"input_tokens":10}

        responses=p.Responses(b,b.transport(transport))
        assert responses.send("interpretation","responses/input_tokens",{"same":1},8192)["input_tokens"]==10
        b.sync()
        with pytest.raises(p.Unsafe,match="unreconciled"):
            responses.send("interpretation","responses/input_tokens",{"same":1},8192)
        b.sync()
        assert len(sends)==1 and b.stopped
        with pytest.raises(p.Unsafe,match="unfinished"):
            journal.run_cases(db,manifest,lambda *_:pytest.fail("Ambiguous prior case was replayed"))
    with pytest.raises(p.Unsafe,match="already_exists"):
        journal.initialize(root,{})
    (root/"smoke.sqlite").unlink()
    with pytest.raises(p.Unsafe,match="missing"):
        journal.checked_open(root,{})
    with pytest.raises(p.Unsafe,match="already_exists"):
        journal.initialize(root,{})


def test_interrupted_after_reservation_has_no_automatic_replay(tmp_path):
    root=tmp_path/"run"
    manifest=data()
    journal.initialize(root,{})

    def interrupt(item,budget):
        def uncertain(*_):
            raise TimeoutError("dispatch outcome unknown")
        p.Responses(budget,budget.transport(uncertain)).send(
            "interpretation","responses/input_tokens",{"question":item["question"]},8192)

    with closing(journal.checked_open(root,{})) as db:
        with pytest.raises(p.Unsafe,match="unreconciled"):
            journal.run_cases(db,manifest,interrupt)
        with pytest.raises(p.Unsafe,match="unfinished"):
            journal.run_cases(db,manifest,lambda *_:pytest.fail("Ambiguous dispatch was retried"))
        assert journal.totals(db)["requests"]==1
