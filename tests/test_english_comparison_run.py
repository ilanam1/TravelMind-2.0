from contextlib import closing, nullcontext
from datetime import datetime
from types import SimpleNamespace

import pytest

from evaluation.runtime_ai.english_r2.comparison_run import __main__ as cli
from test_english_answer_e2 import no_network
from test_english_semantic_r2 import fields
from test_english_smoke_r1 import EnglishRegistry, LocalCatalog


@pytest.fixture
def setup(tmp_path,monkeypatch):
    sealed = cli.manifest()
    monkeypatch.setattr(cli,"manifest",lambda:sealed)
    monkeypatch.setattr(cli,"HERE",tmp_path)
    monkeypatch.setattr(cli,"ART",tmp_path/"artifacts")
    monkeypatch.setattr(cli,"STATE",tmp_path/"state")

    def invoke(command,*args):
        monkeypatch.setattr("sys.argv",["comparison",command,*map(str,args)])
        cli.main()

    invoke("prepare")
    path = cli.ART/"approval_template.json"
    approval = tmp_path/"approval.json"
    value = cli.files.review.read(path) | dict(owner_approved=True,account_eligible=True,
        standard_rates_and_caps_confirmed=True,pricing_verified_on=datetime.now(cli.ZoneInfo("Asia/Jerusalem")).date().isoformat())
    cli.files.freeze(approval,value)
    return SimpleNamespace(invoke=invoke,approval=approval,template=path,manifest=sealed)


def envelope(model,value=None,*,low=False):
    reasoning = [{"type":"reasoning","summary":[]}] if low else []
    return dict(model=model,status="completed",usage=dict(input_tokens=100,output_tokens=50,
        output_tokens_details={"reasoning_tokens":20 if low else 0}),output=reasoning+[
        dict(type="message",role="assistant",status="completed",
             content=[dict(type="output_text",text=cli.encoded(value))])])


def test_actual_cli_all_trials_reporting_blinding_and_decision(setup,monkeypatch,capsys,tmp_path):
    seen = []
    by_digest = {}
    for condition in setup.manifest["conditions"]:
        for qid,key in condition["generation_payload_sha256"].items():
            by_digest[key] = (condition,qid)

    def send(endpoint,payload):
        seen.append((endpoint,payload))
        if endpoint=="responses/input_tokens":
            assert "reasoning" not in payload
            return {"input_tokens":100}
        cond,qid = by_digest[cli.digest(payload)]
        assert payload["model"]==cond["model"] and payload["reasoning"]["effort"]==cond["reasoning_effort"]
        assert payload["max_output_tokens"]==600 and "tools" not in payload
        assert payload["text"]["format"]["name"]==("english_flat_mentions_v1" if cond["id"]=="control" else cli.r2.WIRE)
        if (cond["id"],qid)==("B","region"):
            return envelope(payload["model"]) | dict(status="incomplete",incomplete_details={"reason":"max_output_tokens"})
        value = fields(exclusions=["excluding the Louvre"] if qid=="paris" else [])
        return envelope(payload["model"],value,low=cond["reasoning_effort"]=="low")

    monkeypatch.setattr(cli,"HTTPTransport",lambda:send)
    monkeypatch.setattr(cli,"registry_inputs",lambda:nullcontext((EnglishRegistry(),LocalCatalog())))
    history = cli.files.digest(cli.audit.sealed.STATE/"smoke.sqlite")
    setup.invoke("approval-check","--approval",setup.approval)
    setup.invoke("initialize","--approval",setup.approval)
    setup.invoke("run","--approval",setup.approval)
    setup.invoke("run","--approval",setup.approval)
    assert len(seen)==72
    assert [by_digest[cli.digest(p)][0]["id"] for endpoint,p in seen if endpoint=="responses"]==[
        item["condition"] for item in setup.manifest["cases"]]
    capsys.readouterr()
    db_pin = cli.files.digest(cli.STATE/"smoke.sqlite")
    setup.invoke("results","--approval",setup.approval)
    report = cli.strict_json(capsys.readouterr().out)
    assert report["terminal_trials"]==36 and report["reserved"]==setup.manifest["limits_total"]
    assert report["usage"]["observed_input_tokens"]==3600 and report["usage"]["reasoning_tokens"]==340
    assert any(row["status"]=="truncated" for row in report["trials"])
    setup.invoke("review","--approval",setup.approval)
    packet = cli.strict_json(capsys.readouterr().out)
    assert len(packet["rows"])==36 and all("condition" not in r and "operations" not in r for r in packet["rows"])
    for row in packet["rows"]:
        row["judgments"] = {key: key in cli.CHECKS for key in row["judgments"]}
    path = tmp_path/"graded.json"
    cli.files.freeze(path,packet)
    setup.invoke("decision","--approval",setup.approval,"--review-file",path)
    outcome = cli.strict_json(capsys.readouterr().out)
    assert outcome["conditions"]["B"]["fully_correct"]==8
    assert outcome["passing_conditions"]==["A","C","B"]
    for row in packet["rows"]:
        row["judgments"]["lost_material_exclusion"] = True
    path = tmp_path/"failed.json"
    cli.files.freeze(path,packet)
    setup.invoke("decision","--approval",setup.approval,"--review-file",path)
    assert cli.strict_json(capsys.readouterr().out)["recommendation"]=="freeze_rag_and_prepare_stage_6_7"
    assert cli.files.digest(cli.STATE/"smoke.sqlite")==db_pin
    assert cli.files.digest(cli.audit.sealed.STATE/"smoke.sqlite")==history


def test_unauthorized_and_ambiguous_cli_stop(setup,monkeypatch,capsys):
    attempt = []
    def send(*args):
        attempt.append(args)
        raise TimeoutError
    monkeypatch.setattr(cli,"HTTPTransport",lambda:send)
    monkeypatch.setattr(cli,"registry_inputs",lambda:nullcontext((None,None)))
    with pytest.raises(cli.journal.Unsafe,match="approval_required"):
        setup.invoke("initialize","--approval",setup.template)
    assert not cli.STATE.exists() and not attempt
    setup.invoke("initialize","--approval",setup.approval)
    with pytest.raises(cli.journal.Unsafe,match="unreconciled"):
        setup.invoke("run","--approval",setup.approval)
    with pytest.raises(cli.journal.Unsafe,match="reconciliation"):
        setup.invoke("run","--approval",setup.approval)
    assert len(attempt)==1
    capsys.readouterr()
    setup.invoke("results","--approval",setup.approval)
    assert cli.strict_json(capsys.readouterr().out)["needs_reconciliation"]


def test_payload_and_budget_fail_before_provider(setup,monkeypatch):
    setup.invoke("initialize","--approval",setup.approval)
    binding = dict(manifest_sha256=cli.files.digest(cli.ART/"manifest.json"),
                   approval_sha256=cli.files.digest(setup.approval))
    never = lambda *_:pytest.fail("transport dispatched")
    with closing(cli.journal.checked_open(cli.STATE,binding)) as db:
        item = setup.manifest["cases"][0]
        condition = setup.manifest["conditions"][0]
        with monkeypatch.context() as patch:
            patch.setattr(cli.spec,"count_payload",lambda *_:{"unexpected":True})
            with pytest.raises(cli.journal.Unsafe,match="payload_binding"):
                cli.run_trial(item,condition,cli.journal.DurableBudget(db,item["id"],setup.manifest),
                              None,None,never,lambda:None)
        restricted = setup.manifest | {"limits_total":{"requests":0}}
        with pytest.raises(cli.ProviderError,match="budget_exhausted"):
            cli.run_trial(item,condition,cli.journal.DurableBudget(db,item["id"],restricted),None,None,never,lambda:None)


@pytest.mark.parametrize(("change","status"),[
    ({"output":[]},"missing_structured_output"),
    ({"output":[{"type":"reasoning"}]},"missing_structured_output"),
    ({"output":[{"type":"message"},{"type":"message"}]},"unexpected_output_items"),
    ({"status":"incomplete"},"incomplete"),
    ({"output":[{"type":"message","role":"assistant","content":[{"type":"refusal"}]}]},"refusal"),
    ({"output":[{"type":"message","role":"assistant","content":[{"type":"output_text","text":"{"}]}]},"invalid_json"),
])
def test_response_classifications(change,status):
    assert cli.parse(envelope(cli.spec.MODEL,fields()) | change,cli.spec.MODEL)==(status,None)
