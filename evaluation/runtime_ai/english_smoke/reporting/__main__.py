"""Read-only replacement for the sealed smoke results command."""

import argparse
from contextlib import closing
from datetime import date
from pathlib import Path

from ...provider import encoded, strict_json, ProviderError
from .. import __main__ as sealed, journal, runner


def load_results(approval):
    receipt, questions, vectors = sealed.preservation()
    manifest = sealed.build_manifest(receipt, questions, vectors)
    a = sealed.a
    journal.check(a.review.read(sealed.MANIFEST)==manifest and
                  a.review.read(sealed.OUT/"preservation.json")==receipt,"sealed_smoke_manifest_differs")
    pin = a.digest(sealed.MANIFEST)
    approval_sha = a.digest(approval)
    day = date.fromisoformat(a.review.read(approval)["pricing_verified_on"]).isoformat()
    sealed.approve(approval,pin,today=day)
    state = sealed.STATE
    paths = [sealed.MANIFEST,approval,state/"initialized.json",state/"smoke.sqlite"]
    before = [a.digest(p) for p in paths]
    binding = dict(manifest_sha256=pin,approval_sha256=approval_sha)
    journal.check(before[:2]==[pin,approval_sha],"smoke_reporting_binding_changed")
    with closing(journal.checked_open(state,binding,readonly=True)) as db:
        complete = journal.validate(db,manifest,review=True)
        cases = []
        accounted = []
        statuses = []
        for case,raw,hashed in db.execute("select id,result,sha from cases order by rowid"):
            dispatches = []
            case_accounted = []
            for id,phase,caps,ep,payload,reply,registered in db.execute(
                    "select id,phase,caps,endpoint,payload,reply,receipt from dispatches where case_id=? order by id",(case,)):
                record = strict_json(registered) if registered else None
                status = record["status"] if record else "unreconciled"
                statuses.append(status)
                if status=="accounted":
                    case_accounted.append((phase,ep,reply))
                dispatches.append(dict(id=id,phase=phase,reserved=strict_json(caps),endpoint=ep,
                    payload=strict_json(payload) if payload else None,response=strict_json(reply) if reply else None,
                    receipt=record))
            result = strict_json(raw) if raw else None
            usage = runner.accounting(case_accounted)
            accounted.extend(case_accounted)
            expected = next(c for c in manifest["cases"] if c["id"]==case)
            journal.check(result is None or (result["question"],result["case_id"],result["usage"])==
                          (expected["question"],case,usage),"smoke_case_receipt_mismatch")
            cases.append(dict(case_id=case,terminal_receipt_sha256=hashed,result=result,usage=usage,
                              reserved=dict(journal.totals(db,case)),dispatches=dispatches))
        used = dict(journal.totals(db))
    journal.check(before==[a.digest(p) for p in paths],"smoke_artifact_changed_during_reporting")
    return dict(schema="travelmind.smoke-readonly-report/1",
                integrity=binding | dict(marker_sha256=before[2],journal_sha256=before[3]),
                terminal_cases=len(complete),planned_cases=len(manifest["cases"]),reserved=used,
                remaining={k:v-used.get(k,0) for k,v in manifest["limits_total"].items()},
                usage=runner.accounting(accounted),accounted_provider_requests=len(accounted),
                unavailable_reserved=statuses.count("unavailable_reserved"),
                unreconciled_requests=statuses.count("unreconciled")+statuses.count("reserved"),
                needs_reconciliation=len(complete)!=len(cases),cases=cases)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--approval",type=Path,required=True,help="Original approval for binding verification")
    parser.add_argument("--export",type=Path,help="Write a new JSON file without overwriting an existing file")
    args = parser.parse_args()
    try:
        text=encoded(load_results(args.approval))
        if args.export:
            with args.export.open("x",encoding="utf-8") as stream:
                stream.write(text+"\n")
            print(f"Wrote {args.export}")
        else:
            print(text)
    except (ProviderError,ValueError,OSError) as error:
        raise SystemExit(str(error)) from None


if __name__=="__main__":
    main()
