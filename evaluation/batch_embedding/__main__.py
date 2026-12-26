"""Batch embedding preparation and approval-gated execution."""

import argparse
from contextlib import closing
import json
from pathlib import Path
from time import sleep

import httpx

from evaluation.chunking_readiness.embedding_r3.adapters import Blocked
from evaluation.chunking_readiness.embedding_r3.storage import execution_lock
from . import execution as e, planner as p, successor


def execute(args,plan):
    root = p.STORE.resolve()
    if args.command=="init":
        e.resource_gate(root.parent)
        root.mkdir(exist_ok=True)
    p.require(root.is_dir(),"Initialize the pinned external ledger directory first")
    with execution_lock(root/"execution-lock.sqlite"), closing(e.connect(root,plan,initialize=args.command=="init")) as db:
        if args.command in ("init","validate"):
            return e.validate_store(db,root,plan)
        if args.command=="status" and not args.job:
            result = e.validate_store(db,root,plan)
            result["states"] = {status:count for status,count in db.execute("select state,count(*) from jobs group by state")}
            return result
        row = e.load_job(db,args.job)
        if args.command=="submit":
            e.submit(db,root,args.job,plan,args.approval)
        elif args.command=="import":
            return e.import_job(db,root,row)
        elif args.command=="retry":
            return {"prepared_retry":e.retry(db,root,row)}
        elif args.command=="resume":
            if row["state"] in ("upload_pending","submission_pending"):
                p.require(args.remote_id,"Reconcile this ambiguous operation using a verified provider ID")
                with closing(e.Transport()) as transport:
                    e.reconcile(db,row,plan,args.remote_id,transport)
            elif row["state"]=="submitted":
                with closing(e.Transport()) as transport:
                    return e.poll(db,row,plan,transport)
            elif row["state"]=="terminal":
                e.resource_gate(root)
                with closing(e.Transport()) as transport:
                    e.fetch(db,root,row,transport)
            elif row["state"]=="downloaded":
                return e.import_job(db,root,row)
        elif args.command=="status":
            if row["state"]=="submitted":
                with closing(e.Transport()) as transport:
                    return e.poll(db,row,plan,transport)
        elif args.command=="download":
            e.resource_gate(root)
            with closing(e.Transport()) as transport:
                e.fetch(db,root,row,transport)
        row = e.load_job(db,args.job)
        return {k:row[k] for k in ("id","scope","state","file_id","batch_id")}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command",choices=("preflight","prepare","init","submit","status","download",
                                           "import","retry","resume","validate","full-prepare",
                                           "full-progress","full-advance","full-validate"))
    parser.add_argument("--job")
    parser.add_argument("--approval",type=Path)
    parser.add_argument("--remote-id")
    parser.add_argument("--watch", action="store_true", help="Continue approved full work, polling every 60 seconds")
    args = parser.parse_args()
    try:
        if args.command.startswith("full-"):
            if args.watch and (args.command!="full-advance" or args.remote_id):
                parser.error("--watch requires full-advance without --remote-id")
            while True:
                result = successor.command(args)
                if not args.watch or result.get("stage")=="complete":
                    break
                print(json.dumps(result,indent=2),flush=True)
                if result["stage"]=="submitted":
                    sleep(60)
        elif args.command=="preflight":
            inventory, pins = p.verify_inputs()
            result = {"inventory":inventory,"verified_inputs":len(pins),"dispatch_authorized":False}
            if p.PLAN.exists():
                result["jobs"] = len(p.verify_plan()["jobs"])
        elif args.command=="prepare":
            plan = p.prepare()
            result = {"jobs":len(plan["jobs"]),"caps":plan["caps"],"smoke":plan["jobs"][0]}
        else:
            result = execute(args,p.verify_plan())
        print(json.dumps(result,indent=2))
    except httpx.HTTPError:
        parser.exit(2,"Transport failed. Preserve the ledger and reconcile any pending operation.\n")
    except KeyboardInterrupt:
        parser.exit(130,"Stopped locally. Resume from the persisted ledger.\n")
    except (Blocked,ValueError,OSError) as error:
        parser.exit(2,f"{error}\n")


if __name__=="__main__":
    main()
