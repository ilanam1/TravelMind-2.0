"""Bound remaining Batch work to the completed smoke and original execution ledger."""

from collections import Counter
from contextlib import closing
from datetime import date
from hashlib import sha256
import json
from pathlib import Path

from evaluation import batch_embedding_recovery as smoke
from evaluation.chunking_readiness.embedding_r3.storage import execution_lock
from . import execution as e, planner as p

OUT = p.HERE/"full_readiness_v2"
MANIFEST = "successor_manifest.json"
RESOURCES = dict(minimum_available_ram_bytes=1024**3,minimum_free_disk_bytes=20*1024**3)
BUSY = ("upload_pending","uploaded","submission_pending","submitted","terminal","downloaded")
AMBIGUOUS = ("upload_pending","submission_pending")
require = p.require


def fingerprint(value):
    return sha256(p.canonical(value)).hexdigest()


def original():
    binding = p.read(smoke.BINDING)
    plan = p.read(p.PLAN/"execution_manifest.json")
    require(binding["manifest_sha256"]==p.digest(p.PLAN/"execution_manifest.json")
            and binding["approval_sha256"]==p.digest(p.PLAN/"smoke_approval.json")
            and plan["target"]==str(p.STORE.resolve())
            and plan["source_run_sha256"]==p.digest(p.closeout.FULL/"run.json")
            and plan["model_fingerprint"]==p.MODEL_PIN and plan["dimensions"]==p.DIM
            and plan["role"]=="document" and plan["chunk_policy"]=="structure-384-0--literal_header"
            and plan["limits"]==p.LIMITS and plan["rate_nanodollars_per_token"]==p.RATE
            and plan["caps"]==dict(tokens=106793554,nanodollars=1067935540,jobs=32,requests=10328),
            "Original plan, source, or smoke approval differs")
    return plan,binding


def verified_smoke(db,root,plan,binding):
    require([r[0] for r in db.execute("select pin from run")]==[fingerprint(plan)],"Original ledger identity differs")
    row = e.load_job(db,binding["job"])
    require(row["state"]=="imported" and json.loads(row["detail"])==plan["jobs"][0]
            and (row["file_id"],row["batch_id"],row["dispatch_approval_sha256"])==
                (binding["input_file_id"],binding["batch_id"],binding["approval_sha256"]), "Smoke submission differs")
    reservation = db.execute("""select job,tokens,requests,nanodollars,approval_sha256
                              from reservations where job=?""",[row["id"]]).fetchone()
    require(reservation is not None and tuple(reservation)==
            (row["id"],98632,4,986320,binding["approval_sha256"]), "Original smoke reservation differs")
    e.checked_download(root/"downloads"/row["id"],dict(row)|{"receipt":binding["download_receipt_sha256"]})
    target = root/"vectors"/row["id"]
    receipt = p.read(target/"receipt.json")
    require(p.digest(target/"receipt.json")==row["receipt"]
            and receipt["local_recovery_sha256"]==fingerprint(binding)
            and receipt["download_sha256"]==binding["download_receipt_sha256"]
            and receipt["successful_inputs"]==512 and receipt["usage_confirmed_tokens"]==98632
            and not receipt["failed_requests"],"Smoke import receipt differs")
    store = e.verify_shards(target,receipt)
    expected = e.validated_requests(p.PLAN/"jobs"/row["id"],plan["jobs"][0])
    saved = {r[0]:(r[1],r[2]) for r in db.execute(
        "select input_key,shard,vector_row from vectors where job=?",[row["id"]])}
    require(saved==store.index and saved.keys()=={i["key"] for request in expected.values() for i in request},
            "Smoke shard input mapping differs")
    files = {path.relative_to(root).as_posix():p.digest(path)
             for name in ("vectors","downloads") for path in sorted((root/name/row["id"]).rglob("*"))
             if path.is_file()}
    events = [tuple(row) for row in db.execute("select state,at from events where job=? order by rowid",[binding["job"]])]
    return dict(job=binding["job"],batch_id=row["batch_id"],input_file_id=row["file_id"],
                approval_sha256=binding["approval_sha256"],original_ledger_pin=fingerprint(plan),
                store=str(root.resolve()),files=files,inputs=512,tokens=98632,reservation=list(reservation),
                events_sha256=fingerprint(events))


def approval_template(manifest, digest):
    return dict(owner_approved=False,scope="remaining_full_v2",successor_sha256=digest,
                original_manifest_sha256=manifest["original_manifest_sha256"],
                work_caps=manifest["work_caps"],limits=manifest["limits"],
                batch_rate_nanodollars_per_token=p.RATE,price_verified_on=None,
                account_queued_tokens=None,account_checks_confirmed=False)


def prepare():
    if (OUT/MANIFEST).exists():
        return load()
    plan,binding = original()
    proof = p.read(p.PLAN/"offline_integrity.json")
    inventory,closeout = p.verify_inputs()
    require(closeout==plan["closeout"] and proof["manifest_sha256"]==binding["manifest_sha256"]
            and proof["distinct_planned_missing_inputs"]==inventory["missing_inputs"],"Accepted offline inventory differs")
    before = p.digest(p.STORE/"execution.sqlite")
    with closing(smoke.read_only(p.STORE)) as db:
        original_smoke = verified_smoke(db,p.STORE,plan,binding)
        require(db.execute("select count(*) from reservations").fetchone()[0]==1 and
                db.execute("select count(*) from vectors").fetchone()[0]==512 and
                all(tuple(r)==(spec["job"],"prepared") for r,spec in zip(db.execute(
                    "select id,state from jobs where scope='full' order by id"),plan["jobs"][1:],strict=True)),
                "Unexpected work already dispatched or imported")
    jobs = plan["jobs"][1:]
    require(all(j["scope"]=="full" for j in jobs),"Successor jobs include non-full scope")
    for job in jobs:
        e.validated_requests(p.PLAN/"jobs"/job["job"],job)
    work = {key:sum(j[key] for j in jobs) for key in ("requests","inputs","tokens","bytes")}
    require((len(jobs),work["requests"],work["inputs"],work["tokens"])==(15,5160,660413,53298145),
            "Remaining paid work differs")
    require(p.digest(p.STORE/"execution.sqlite")==before,"Ledger changed during offline reconciliation")
    OUT.mkdir(exist_ok=True)
    preservation = dict(external_ledger_sha256_at_freeze=before, smoke=original_smoke,
                        original_approval_unchanged=True,accepted_evaluation_files=proof["historical_evaluation_files_preserved"],
                        protected=proof["protected"],provider_calls=0)
    p.pin(OUT/"preservation.json",preservation)
    manifest = dict(schema="travelmind.full-batch-successor/2",original_manifest_sha256=binding["manifest_sha256"],
                    smoke_recovery_sha256=p.digest(smoke.BINDING),implementation=p.code_pins(),
                    model=plan["model"],model_fingerprint=p.MODEL_PIN,dimensions=p.DIM,tokenizer=plan["tokenizer"],
                    chunk_policy=plan["chunk_policy"],role=plan["role"],source_run_sha256=plan["source_run_sha256"],
                    closeout=closeout,limits=plan["limits"],resource_floors=RESOURCES,vector_policy=e.DOCUMENT_NORM_POLICY,
                    remaining_jobs=jobs,remaining_work=work,cumulative_caps=plan["caps"],work_caps=p.caps(jobs),
                    arithmetic_headroom={k:plan["caps"][k]-v for k,v in
                        dict(tokens=98632,nanodollars=986320,jobs=1,requests=4).items()},
                    preservation_sha256=p.digest(OUT/"preservation.json"),dispatch_authorized=False)
    p.pin(OUT/MANIFEST,manifest)
    p.pin(OUT/"full_approval_template.json",approval_template(manifest,p.digest(OUT/MANIFEST)))
    return load()


def load():
    plan,binding = original()
    manifest = p.read(OUT/MANIFEST)
    require(manifest["schema"]=="travelmind.full-batch-successor/2"
            and manifest["dispatch_authorized"] is False
            and manifest["implementation"]==p.code_pins()
            and manifest["original_manifest_sha256"]==binding["manifest_sha256"]
            and manifest["smoke_recovery_sha256"]==p.digest(smoke.BINDING)
            and manifest["remaining_jobs"]==plan["jobs"][1:] and manifest["work_caps"]==p.caps(plan["jobs"][1:])
            and manifest["cumulative_caps"]==plan["caps"] and manifest["limits"]==p.LIMITS
            and manifest["model_fingerprint"]==p.MODEL_PIN and manifest["model"]==plan["model"]
            and manifest["dimensions"]==p.DIM and manifest["role"]==plan["role"]
            and manifest["tokenizer"]==plan["tokenizer"] and manifest["chunk_policy"]==plan["chunk_policy"]
            and manifest["source_run_sha256"]==plan["source_run_sha256"] and manifest["closeout"]==plan["closeout"]
            and manifest["resource_floors"]==RESOURCES and manifest["vector_policy"]==e.DOCUMENT_NORM_POLICY
            and manifest["preservation_sha256"]==p.digest(OUT/"preservation.json"),
            "Successor implementation or frozen binding differs")
    for name,expected in manifest["closeout"].items():
        require(p.digest(p.closeout.OUT/name)==expected,f"Changed closeout asset: {name}")
    return plan,binding,manifest,p.digest(OUT/MANIFEST)


def authorize(path,manifest,digest,*,tokens=None):
    require(path is not None,"Explicit successor full approval is required")
    signed = p.read(path)
    expected = approval_template(manifest,digest)
    variable = {"owner_approved","price_verified_on","account_queued_tokens","account_checks_confirmed"}
    require(signed.keys()==expected.keys() and all(signed[k]==v for k,v in expected.items() if k not in variable)
            and signed["owner_approved"] is True and signed["account_checks_confirmed"] is True
            and type(signed["account_queued_tokens"]) is int and signed["account_queued_tokens"]>0,
            "Successor approval binding or account confirmation differs")
    if tokens is not None:
        require(signed["price_verified_on"]==date.today().isoformat() and signed["account_queued_tokens"]>=tokens,
                "Verify today's Batch rate and usable account queued-token capacity before submission")
    return signed | {"caps":signed["work_caps"]}


def next_job(db,root,plan):
    active = db.execute("select * from jobs where state in (?,?,?,?,?,?)",BUSY).fetchall()
    require(len(active)<=1,"Multiple active jobs; reconcile the ledger before continuing")
    if active:
        require(active[0]["scope"]=="full","Unexpected active smoke job")
        return active[0]
    for spec in plan["jobs"][1:]:
        row = e.load_job(db,spec["job"])
        if row["state"]=="prepared":
            return row
        require(row["state"]=="imported","Unrecognized full job state")
        missing = spec["inputs"]-imported_count(db,row["id"])
        if not missing:
            continue
        replay = db.execute("select * from jobs where root_job=? and id!=?",[row["id"],row["id"]]).fetchall()
        require(len(replay)<=1,"Unexpected duplicate retry jobs")
        if not replay:
            return e.load_job(db,e.retry(db,root,row))
        require(replay[0]["state"]=="prepared","The bounded retry did not complete this job; manual reconciliation required")
        return replay[0]
    return None


def imported_count(db,root_job):
    return db.execute("select count(*) from vectors v join jobs j on j.id=v.job where j.root_job=?",
                      [root_job]).fetchone()[0]


def check_dispatch_inputs(db,root,row,plan):
    originals = {job["job"]:job for job in plan["jobs"][1:]}
    require(row["scope"]=="full" and row["root_job"] in originals,"Job is outside full scope")
    original = originals[row["root_job"]]
    spec = json.loads(row["detail"])
    require(spec["job"]==row["id"] and spec["scope"]=="full","Ledger job identity differs")
    mapped = e.validated_requests(e.folder_for(root,row),spec)
    actual = {i["key"]:(i["sha256"],i["tokens"]) for req in mapped.values() for i in req}
    if row["id"]==row["root_job"]:
        require(spec==original,"Original full payload differs")
    else:
        parent = e.load_job(db,row["root_job"])
        receipt_path = root/"vectors"/parent["id"]/"receipt.json"
        require(row["id"]==parent["id"]+"-retry-001" and parent["state"]=="imported"
                and p.digest(receipt_path)==parent["receipt"] and json.loads(parent["detail"])==original,
                "Retry is not bound to a reconciled original")
        failed = set(p.read(receipt_path)["failed_requests"])
        expected = e.validated_requests(e.folder_for(root,parent),original)
        require(failed and failed<=expected.keys() and spec["requests"]<=len(failed)
                and actual=={i["key"]:(i["sha256"],i["tokens"]) for cid in failed for i in expected[cid]},
                "Retry input assignments differ")
    # Keep SQL parameter usage bounded and fail before a transport can open.
    keys = list(actual)
    for offset in range(0,len(keys),256):
        batch_keys = keys[offset:offset+256]
        placeholders = ",".join("?" for _ in batch_keys)
        require(not db.execute(f"select 1 from vectors where input_key in ({placeholders}) limit 1",batch_keys).fetchone(),
                "Dispatch would repeat an already imported input")


def advance(db,root,plan,manifest,digest,approval_path,*,remote_id=None,transport_factory=e.Transport):
    authorize(approval_path,manifest,digest)
    failures = root/"validation_failures"
    require(not failures.exists() or not any(failures.glob("*.json")),"An import failed validation; inspect the preserved failure receipt")
    e.resource_gate(root)
    row = next_job(db,root,plan)
    if row is None:
        return {"stage":"complete"}
    job,stage = row["id"],row["state"]
    remote_plan = plan | {"successor_sha256":digest}
    check_dispatch_inputs(db,root,row,plan)
    require(remote_id is None or stage in AMBIGUOUS,"Remote ID is only valid for an ambiguous operation")
    if stage in AMBIGUOUS:
        require(remote_id,"Ambiguous remote state. Reconcile the confirmed provider ID before continuing.")
        with closing(transport_factory()) as transport:
            e.reconcile(db,row,remote_plan,remote_id,transport)
    elif stage in ("prepared","uploaded"):
        # Recheck published shards before committing additional paid work.
        progress(db,root,plan,manifest,digest)
        e.validate_store(db,root,plan)
        e.submit(db,root,job,plan,approval_path,transport_factory,
                 approval_loader=lambda path,_,__,spec:authorize(path,manifest,digest,tokens=spec["tokens"]),
                 remote_plan=remote_plan)
    elif stage=="submitted":
        with closing(transport_factory()) as transport:
            status = e.poll(db,row,remote_plan,transport)
        return dict(job=job,stage=e.load_job(db,job)["state"],remote_status=status["status"])
    elif stage=="terminal":
        with closing(transport_factory()) as transport:
            e.fetch(db,root,row,transport)
    elif stage=="downloaded":
        result = e.import_job(db,root,row,successor_sha256=digest)
        return dict(job=job,stage="imported",successful_inputs=result["successful_inputs"],
                    failed_requests=len(result["failed_requests"]))
    return dict(job=job,stage=e.load_job(db,job)["state"])


def progress(db,root,plan,manifest,digest,*,validate=False):
    jobs = list(db.execute("select * from jobs"))
    reservations = {k:v for k,v in zip(("jobs","requests","tokens","nanodollars"),db.execute(
        "select count(*),coalesce(sum(requests),0),coalesce(sum(tokens),0),coalesce(sum(nanodollars),0) from reservations"
    ).fetchone(),strict=True)}
    imported = db.execute("select count(*) from vectors").fetchone()[0]
    usage = 0
    for row in jobs:
        if row["state"]=="imported":
            path = root/"vectors"/row["id"]/"receipt.json"
            require(p.digest(path)==row["receipt"],"Imported receipt checksum differs")
            receipt = p.read(path)
            if row["scope"]=="full":
                require(receipt.get("successor_sha256")==digest,"Imported job belongs to another successor")
            usage += receipt["usage_confirmed_tokens"]
    remaining = {k:manifest["work_caps"][k]-(reservations[k]-pre) for k,pre in
                 dict(jobs=1,requests=4,tokens=98632,nanodollars=986320).items()}
    require(all(v>=0 for v in remaining.values()),"Ledger exceeds successor work budget")
    output = dict(completed_original_jobs=sum(imported_count(db,j["job"])==j["inputs"] for j in plan["jobs"]),
                  original_jobs=len(plan["jobs"]),job_states=dict(Counter(r["state"] for r in jobs)),
                  active=[dict(job=r["id"],stage=r["state"],batch_id=r["batch_id"],
                               remote_status=json.loads(r["remote"])["status"] if r["remote"] else None)
                          for r in jobs if r["state"] in BUSY],
                  imported_new_vectors=imported,reused_pilot_vectors=787,available_unique_vectors=imported+787,
                  missing_new_vectors=sum(j["inputs"] for j in plan["jobs"])-imported,
                  reported_usage_tokens=usage,reported_usage_nanodollars=usage*p.RATE,
                  cumulative_reservations=reservations,remaining_work_ceiling=remaining,
                  validation_failures=sorted(f.name for f in (root/"validation_failures").glob("*.json")),
                  execution_file_bytes=sum(f.stat().st_size for f in root.rglob("*") if f.is_file()))
    if validate:
        output["verified_vector_store"]=e.validate_store(db,root,plan)
        require(not output["missing_new_vectors"] and not output["active"] and not output["validation_failures"]
                and output["completed_original_jobs"]==len(plan["jobs"]),
                "Full vector completion is pending; current progress is available via full-progress")
    return output


def command(args):
    plan,binding,manifest,digest = prepare() if args.command=="full-prepare" else load()
    root = p.STORE.resolve()
    if args.command in ("full-progress","full-prepare","full-validate"):
        with closing(smoke.read_only(root)) as db:
            db.execute("BEGIN")
            require(verified_smoke(db,root,plan,binding)==p.read(OUT/"preservation.json")["smoke"],"Preserved smoke differs")
            result = progress(db,root,plan,manifest,digest,validate=args.command=="full-validate")
            if args.approval:
                authorize(args.approval,manifest,digest)
            result["remaining_owner_approved_ceiling"] = result["remaining_work_ceiling"] if args.approval else None
            return result
    authorize(args.approval,manifest,digest)
    with execution_lock(root/"execution-lock.sqlite"), closing(e.connect(root,plan)) as db:
        require(verified_smoke(db,root,plan,binding)==p.read(OUT/"preservation.json")["smoke"],"Preserved smoke differs")
        result = advance(db,root,plan,manifest,digest,args.approval,remote_id=args.remote_id)
        status = progress(db,root,plan,manifest,digest)
        status["remaining_owner_approved_ceiling"] = status["remaining_work_ceiling"]
        return result | {"progress":status}
