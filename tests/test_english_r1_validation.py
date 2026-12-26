"""Exercise the R1 CLI against pinned evidence and injected offline transports."""

from contextlib import nullcontext, closing
from datetime import datetime
import json
from types import SimpleNamespace

import pytest

from evaluation.evidence_validation import routing as route
from evaluation.runtime_ai.english_r1 import interpretation as r1
from evaluation.runtime_ai.english_r1.validation import __main__ as cli
from evaluation.runtime_ai.english_smoke import journal
from evaluation.runtime_ai.english_answer import providers as p
from evaluation.runtime_ai.provider import EMBEDDING, encoded, strict_json
from test_english_answer_e2 import NOW, Transport, draft, envelope, no_network
from test_english_runtime_e1 import bath, facts, pinned, pins_to_local, prepared
from test_english_smoke_r1 import flat, SCHEDULE
from test_runtime_ai_reference_v3 import entry, claim
from test_runtime_ai_robust_v4 import ref


class Injected(Transport):
    def __call__(self,endpoint,payload):
        if endpoint=="embeddings":
            self.calls.append((endpoint,payload))
            assert payload["dimensions"]==1536 and payload["input"].startswith("Who built Bath's baths")
            return dict(model=EMBEDDING,usage={"prompt_tokens":10},data=[dict(index=0,embedding=[1.0]+[0.0]*1535)])
        if endpoint=="responses" and not payload.get("tools"):
            kind=payload["text"]["format"]["name"]
            data=strict_json(payload["input"])
            q=data.get("original") or data.get("question")
            if kind=="english_flat_mentions_v1":
                self.calls.append((endpoint,payload))
                if q.startswith("What heats"):
                    return envelope(flat(places=[ref(10,12)],entities=[ref(7,8)],components=["what heats the water"]))
                if q.startswith("What time"):
                    return envelope(flat(places=[ref(11)],entities=[ref(8,9)],components=["last admission time","today"],
                                         temporal_intent="current",current_topics=["opening_hours"]))
                return envelope(flat(places=[ref(3,4)],entities=[ref(4)],
                                     components=["who built the baths","name of the Roman settlement"]))
            if kind=="reference_assessment_v1":
                self.calls.append((endpoint,payload))
                if q.startswith("Who built"):
                    return envelope(dict(passages=[
                        facts(claims=[claim(span="E01.S02")]),
                        facts(2,[claim("C02","E02.S03")],geo_span="E02.S01")],
                        joint=dict(evidence_ids=["E01","E02"],compatible=True,reason="Two separate facts.")))
                return envelope(dict(passages=[entry(e["id"],claims=[],missing=["C01"],relevance="irrelevant")
                                               for e in data["evidence"]],joint=None))
            if kind=="english_answer_claims_v1":
                self.calls.append((endpoint,payload))
                if q.startswith("What heats"):
                    return envelope(dict(claims=[draft(("W01",),text="Underground rock heats the water.")]))
                assert q.startswith("What time")
                return envelope(dict(claims=[draft(("W01","W02","W03"),current=True,text="Last admission is 5 pm.")]))
        if "tools" in payload:
            name=payload["tools"][0]["filters"]["allowed_domains"]
            self.urls=(("https://www.bathnes.gov.uk/learn-about-bath-hot-springs",) if "www.bathnes.gov.uk" in name
                       else ("https://www.romanbaths.co.uk/visit?link=sliderButtonRoman",))
        return super().__call__(endpoint,payload)


def configure(tmp_path,monkeypatch):
    manifest,queries,vectors=cli.prepare_manifest()
    file=tmp_path/"manifest.json"
    file.write_text(encoded(manifest),encoding="utf-8")
    (tmp_path/"preservation.json").write_text(encoded(manifest["historical"]),encoding="utf-8")
    approval=tmp_path/"owner.json"
    val=cli.smoke.template(cli.a.digest(file)) | dict(owner_approved=True,
        pricing_verified_on=datetime.now(cli.ZoneInfo("Asia/Jerusalem")).date().isoformat(),
        account_and_request_contract_confirmed=True,public_authorities_reviewed=True,
        public_addresses={host:"8.8.8.8" for host in cli.smoke.HOSTS})
    approval.write_text(encoded(val),encoding="utf-8")
    monkeypatch.setattr(cli,"MANIFEST",file)
    monkeypatch.setattr(cli,"OUT",tmp_path)
    monkeypatch.setattr(cli,"STATE",tmp_path/"journal")
    monkeypatch.setattr(cli,"HERE",tmp_path)
    monkeypatch.setattr(cli,"prepare_manifest",lambda:(manifest,queries,vectors))
    return manifest,approval


def invoke(monkeypatch,command,approval):
    monkeypatch.setattr("sys.argv",["r1-validation",command,"--approval",str(approval)])
    cli.main()


@pytest.mark.parametrize("dated",[True,False])
def test_real_cli_r1_wiring_reporting_and_no_replay(tmp_path,monkeypatch,capsys,pinned,bath,dated):
    manifest,approval=configure(tmp_path,monkeypatch)
    real,adapter,_=pinned
    rows={item["question"]:pins_to_local(pinned,bath,[0,5] if item["id"]=="D-R1" else [0],
        prepared(item["question"],entity="" if item["id"]=="D-R1" else "Roman Baths"))["evidence"]
        for item in manifest["cases"]}
    selected={}
    def channels(q,*args,**kwargs):
        if q.original in rows:
            selected["rows"]=rows[q.original]
        return {},{},0
    engine=SimpleNamespace(adapter=adapter,geography=real.geography,scope=lambda _:None,channels=channels,
                           results=lambda *_:(selected["rows"],{}),counts={})
    monkeypatch.setattr(cli.g.exact,"Store",lambda:nullcontext(adapter.reader))
    monkeypatch.setattr(cli.g.lexical,"Retrieval",lambda _:nullcontext(adapter))
    monkeypatch.setattr(cli.g,"Hybrid",lambda _:engine)
    class Fixed(datetime):
        @classmethod
        def now(cls,tz=None):
            return NOW.astimezone(tz)
    monkeypatch.setattr(cli,"datetime",Fixed)
    t=Injected()
    fetched=[]
    def fetch(url):
        fetched.append(url)
        html=("<main><p>Underground rock heats the water.</p></main>" if "bathnes" in url else
              SCHEDULE if dated else SCHEDULE.replace("December 2026","All year"))
        return "text/html",html.encode()
    monkeypatch.setattr(cli,"live_dependencies",lambda _: (t,fetch))
    invoke(monkeypatch,"initialize",approval)
    invoke(monkeypatch,"run",approval)
    assert fetched==["https://www.bathnes.gov.uk/learn-about-bath-hot-springs","https://www.romanbaths.co.uk/visit"]
    before=cli.a.digest(cli.STATE/"smoke.sqlite")
    capsys.readouterr()
    invoke(monkeypatch,"results",approval)
    output=json.loads(capsys.readouterr().out)
    assert cli.a.digest(cli.STATE/"smoke.sqlite")==before and output["terminal_cases"]==3
    assert output["request_status_counts"]["accounted_provider_requests"]==len(t.calls)
    assert output["request_status_counts"]["source_observations_completed"]==2
    b,c,d=[x["result"] for x in output["cases"]]
    assert b["answer"]["complete"] and b["trace"]["answerability"]["route"]==route.WEB
    assert "comma_qualified_place_separated" in b["trace"]["interpretation"]["source_bindings"]["normalization_receipts"]
    assert c["answer"]["complete"]==dated
    assert c["trace"]["observations"][0]["url_receipt"]["removed_tracking"]=="link=sliderButtonRoman"
    if dated:
        assert [r["exact_excerpt"] for r in c["answer"]["citations"]]==["5 pm","December 2026","Last admission"]
    assert d["trace"]["fault_injection_reached"] and d["answer"]["outcome"]=="abstention"
    assert "possessive_place_and_generic_category_separated" in d["trace"]["interpretation"]["source_bindings"]["normalization_receipts"]
    assert "generation" not in output["cases"][2]["reserved"]
    formats=[x.get("text",{}).get("format",{}).get("name") for ep,x in t.calls if ep=="responses"]
    assert formats.count("english_flat_mentions_v1")==3 and "english_query_reference_v1" not in formats
    prior=len(t.calls)
    invoke(monkeypatch,"run",approval)
    assert len(t.calls)==prior


def test_unapproved_run_does_not_open_transport_or_state(tmp_path,monkeypatch):
    _,approval=configure(tmp_path,monkeypatch)
    approval.write_text(encoded(cli.smoke.template(cli.a.digest(cli.MANIFEST))),encoding="utf-8")
    monkeypatch.setattr(cli,"live_dependencies",lambda _:pytest.fail("transport activated"))
    with pytest.raises(p.Unsafe,match="explicit_same_day"):
        invoke(monkeypatch,"run",approval)
    assert not cli.STATE.exists()


def test_budget_stop_propagates_through_the_real_runtime(tmp_path,monkeypatch):
    manifest,approval=configure(tmp_path,monkeypatch)
    invoke(monkeypatch,"initialize",approval)
    binding=dict(manifest_sha256=cli.a.digest(cli.MANIFEST),approval_sha256=cli.a.digest(approval))
    with closing(journal.checked_open(cli.STATE,binding)) as db:
        def run(item,budget):
            constrained=item | {"limits":item["limits"] | {"requests":0}}
            return cli.run_question(constrained,budget,engine=None,registry=None,catalog=None,
                transport=lambda *_:pytest.fail("budget failure dispatched"),fetch=None)

        with pytest.raises(p.Unsafe,match="budget_exhausted"):
            journal.run_cases(db,manifest,run)
        assert db.execute("select id,result from cases").fetchall()==[("B-R1",None)]
        assert not journal.totals(db)


def test_narrow_case_budget_and_ambiguous_dispatch_use_durable_gate(tmp_path,monkeypatch):
    manifest,approval=configure(tmp_path,monkeypatch)
    invoke(monkeypatch,"initialize",approval)
    binding=dict(manifest_sha256=cli.a.digest(cli.MANIFEST),approval_sha256=cli.a.digest(approval))
    with closing(journal.checked_open(cli.STATE,binding)) as db:
        def uncertain(item,budget):
            budget.limits=item["limits"]
            with pytest.raises(p.BudgetLimit):
                budget.reserve("embedding",embedding=1)

            def dispatch(*_):
                raise TimeoutError()
            p.Responses(budget,budget.transport(dispatch)).send("interpretation","responses/input_tokens",{},8192)

        with pytest.raises(p.Unsafe,match="unreconciled"):
            journal.run_cases(db,manifest,uncertain)
        with pytest.raises(p.Unsafe,match="unfinished"):
            cli.validate(db,manifest)
        assert cli.results(db,manifest)["needs_reconciliation"]
