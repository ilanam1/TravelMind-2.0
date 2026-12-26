from contextlib import closing
import json

import pytest

from evaluation.runtime_ai.english_smoke import journal, runner
from evaluation.runtime_ai.english_smoke.reporting import __main__ as reporting
from evaluation.runtime_ai.provider import encoded


def test_results_cli_displays_terminal_receipt_read_only(tmp_path,monkeypatch,capsys):
    sealed=reporting.sealed
    manifest=dict(cases=[dict(id="A",question="Who built the Roman Baths?")],limits_case={},limits_total={})
    approval=tmp_path/"approved.json"
    plan=tmp_path/"manifest.json"
    plan.write_text(encoded(manifest),encoding="utf-8")
    (tmp_path/"preservation.json").write_text("{}",encoding="utf-8")
    pin=sealed.a.digest(plan)
    owner=sealed.template(pin) | dict(owner_approved=True,pricing_verified_on="2026-12-14",
        account_and_request_contract_confirmed=True,public_authorities_reviewed=True,
        public_addresses={host:"8.8.8.8" for host in sealed.HOSTS})
    approval.write_text(encoded(owner),encoding="utf-8")
    state=tmp_path/"state"
    binding=dict(manifest_sha256=pin,approval_sha256=sealed.a.digest(approval))
    journal.initialize(state,binding)
    with closing(journal.checked_open(state,binding)) as db:
        journal.run_cases(db,manifest,lambda c,_:dict(case_id=c["id"],question=c["question"],
            technical_status="complete",usage=runner.accounting([])))
    monkeypatch.setattr(sealed,"MANIFEST",plan)
    monkeypatch.setattr(sealed,"OUT",tmp_path)
    monkeypatch.setattr(sealed,"STATE",state)
    monkeypatch.setattr(sealed,"preservation",lambda:({},None,None))
    monkeypatch.setattr(sealed,"build_manifest",lambda *_:manifest)
    monkeypatch.setattr(sealed.HTTPTransport,"__call__",lambda *_:pytest.fail("Reporting dispatched a request"))
    monkeypatch.setattr("sys.argv",["reporting","--approval",str(approval)])
    before={p:sealed.a.digest(p) for p in (plan,approval,state/"smoke.sqlite",state/"initialized.json")}
    reporting.main()
    payload=json.loads(capsys.readouterr().out)
    assert payload["terminal_cases"]==1 and payload["cases"][0]["result"]["technical_status"]=="complete"
    assert {p:sealed.a.digest(p) for p in before}==before
