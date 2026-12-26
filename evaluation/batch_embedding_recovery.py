"""Local-only recovery of the already downloaded smoke-001 Batch."""
import argparse
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import shutil
import sqlite3
from tempfile import TemporaryDirectory

from evaluation.batch_embedding import execution as e, planner as p
from evaluation.chunking_readiness.embedding_r3.storage import execution_lock

BINDING = p.PLAN/"smoke_local_recovery_v1.json"


def bound():
    recovery = p.read(BINDING)
    plan = p.read(p.PLAN/"execution_manifest.json")
    require = p.require
    require(recovery["scope"]=="local_import_only" and recovery["provider_dispatch_authorized"] is False
            and recovery["job"]=="smoke-001" and recovery["norm_tolerance"]==e.SMOKE_RECOVERY_NORM_TOLERANCE
            and recovery["manifest_sha256"]==p.digest(p.PLAN/"execution_manifest.json")
            and recovery["old_importer_sha256"]==plan["code"]["execution.py"]
            and recovery["recovery_code_sha256"]==p.digest(Path(__file__)), "Recovery grant differs")
    require(p.code_pins()==plan["code"] | {"execution.py":recovery["corrected_importer_sha256"]}
            and plan["target"]==str(p.STORE.resolve())
            and plan["source_run_sha256"]==p.digest(p.closeout.FULL/"run.json"),
            "Recovery implementation or source path changed")
    for name, expected in plan["closeout"].items():
        require(p.digest(p.closeout.OUT/name)==expected,f"Changed frozen closeout asset: {name}")
    require(p.digest(p.PLAN/"smoke_approval.json")==recovery["approval_sha256"],"Original approval changed")
    return recovery,plan


def state(db, root, recovery, plan):
    row = e.load_job(db,recovery["job"])
    p.require([r[0] for r in db.execute("select pin from run")]==[sha256(p.canonical(plan)).hexdigest()]
              and json.loads(row["detail"])==plan["jobs"][0]
              and (row["file_id"],row["batch_id"],row["dispatch_approval_sha256"])==
                  (recovery["input_file_id"],recovery["batch_id"],recovery["approval_sha256"]),
              "Original run or submission differs")
    reservations = [tuple(r) for r in db.execute(
        "select job,tokens,requests,nanodollars,approval_sha256 from reservations")]
    p.require(reservations==[(row["id"],98632,4,986320,recovery["approval_sha256"])],
              "Original smoke budget state differs")
    download = root/"downloads"/row["id"]
    e.checked_download(download,dict(row)|{"receipt":recovery["download_receipt_sha256"]})
    p.require(p.digest(download/"output.jsonl")==recovery["output_sha256"],"Provider output changed")
    return row


def summary(db,root,row,plan,recovery):
    if row["state"]=="imported":
        receipt = p.read(root/"vectors"/row["id"]/"receipt.json")
        p.require(receipt["local_recovery_sha256"]==sha256(p.canonical(recovery)).hexdigest(),
                  "Imported job has a different recovery binding")
    return e.validate_store(db,root,plan)


def read_only(root):
    db = sqlite3.connect((root/"execution.sqlite").resolve().as_uri()+"?mode=ro",uri=True)
    db.row_factory = sqlite3.Row
    return db


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command",choices=("verify","import","validate"))
    args = parser.parse_args()
    recovery,plan = bound()
    root = p.STORE
    if args.command=="import":
        with execution_lock(root/"execution-lock.sqlite"), closing(e.connect(root,plan)) as db:
            row = state(db,root,recovery,plan)
            if row["state"]!="imported":
                e.import_job(db,root,row,recovery=recovery)
            result = summary(db,root,e.load_job(db,row["id"]),plan,recovery)
    else:
        with closing(read_only(root)) as db:
            row = state(db,root,recovery,plan)
            if args.command=="validate":
                result = summary(db,root,row,plan,recovery)
            else:
                with TemporaryDirectory(prefix="tm-smoke-recovery-") as tmp:
                    sandbox = Path(tmp)
                    with closing(sqlite3.connect(sandbox/"execution.sqlite")) as copy:
                        db.backup(copy)
                    shutil.copytree(root/"downloads"/row["id"],sandbox/"downloads"/row["id"])
                    with closing(e.connect(sandbox,plan)) as copy:
                        trial = state(copy,sandbox,recovery,plan)
                        imported = e.import_job(copy,sandbox,trial,recovery=recovery)
                        result = summary(copy,sandbox,e.load_job(copy,row["id"]),plan,recovery)
                        assert imported["successful_inputs"]==512 and not imported["failed_requests"]
                        assert imported["usage_confirmed_tokens"]==98632
                        result["temporary_copy_only"] = True
    print(json.dumps(result,indent=2))


if __name__=="__main__":
    main()
