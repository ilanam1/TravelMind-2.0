"""Durable Batch state, isolated transport and bounded response import."""

import base64
from contextlib import closing
from datetime import date
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import sqlite3
from tempfile import TemporaryDirectory
from uuid import uuid4

import httpx
import numpy as np

from evaluation.chunking_readiness.embedding_r3.storage import VectorStore
from evaluation.corpus_pilot.source import save_json
from . import planner as p

TERMINAL = {"completed","expired","cancelled","failed"}
ACTIVE = {"validating","in_progress","finalizing","cancelling"}
MAX_LINE = 8 * 1024**2
SHARD_ROWS = 4096
DEFAULT_NORM_TOLERANCE = 2e-5
SMOKE_RECOVERY_NORM_TOLERANCE = 1e-3
DOCUMENT_NORM_POLICY = dict(version="travelmind.document-vector/1", raw_tolerance=1e-3,
                            stored_tolerance=2e-6, encoding="base64", dtype="<f4", dimensions=p.DIM)
require = p.require


def rows(path):
    with path.open("rb") as stream:
        while line := stream.readline(MAX_LINE+1):
            require(len(line)<=MAX_LINE and bool(line.strip()), "Invalid or oversized JSONL line")
            yield json.loads(line)


def connect(root, plan, *, initialize=False):
    if not (root/"execution.sqlite").is_file():
        require(initialize and all(path.name=="execution-lock.sqlite" or path.name=="execution-lock.sqlite-journal"
                                   for path in root.iterdir()), "Existing execution ledger is required; refusing reset")
    db = sqlite3.connect(root/"execution.sqlite")
    db.row_factory = sqlite3.Row
    try:
        db.executescript("""pragma synchronous=full;
        create table if not exists run(pin text primary key);
        create table if not exists jobs(id text primary key, scope text, detail text, state text,
           root_job text, file_id text, batch_id text unique, remote text, receipt text, dispatch_approval_sha256 text);
        create table if not exists reservations(job text primary key, tokens integer, requests integer,
           nanodollars integer, approval_sha256 text);
        create table if not exists events(job text, state text, at text default current_timestamp);
        create table if not exists vectors(input_key text primary key, job text, shard text, vector_row integer);
        """)
        pin = sha256(p.canonical(plan)).hexdigest()
        with db:
            found = db.execute("select pin from run").fetchall()
            require(not found or [r["pin"] for r in found]==[pin], "Ledger bound to another plan")
            if not found:
                require(initialize, "Execution ledger has no run binding")
                db.execute("insert into run values (?)",[pin])
                for spec in plan["jobs"]:
                    add_job(db,spec,spec["job"])
        return db
    except Exception:
        db.close()
        raise


def add_job(db, spec, root_job):
    db.execute("insert into jobs(id,scope,detail,state,root_job) values(?,?,?,'prepared',?)",
               [spec["job"],spec["scope"],p.canonical(spec).decode(),root_job])
    db.execute("insert into events(job,state) values (?,'prepared')",[spec["job"]])


def change(db, job, expected, stage, **fields):
    require(set(fields)<={"file_id","batch_id","remote","receipt","dispatch_approval_sha256"}, "Invalid state update")
    sql = "update jobs set state=?" + "".join(f",{k}=?" for k in fields) + " where id=? and state=?"
    with db:
        require(db.execute(sql,[stage,*fields.values(),job,expected]).rowcount==1, "Invalid ledger transition")
        db.execute("insert into events(job,state) values (?,?)",[job,stage])


def load_job(db, job):
    row = db.execute("select * from jobs where id=?",[job]).fetchone()
    require(row is not None, "Unknown job ID")
    return row


def folder_for(root, row):
    return (p.PLAN/"jobs" if row["id"]==row["root_job"] else root/"retries")/row["id"]


def load_approval(path, plan, row, spec):
    require(path is not None, "Explicit owner approval is required")
    approval = p.read(path)
    template = p.approval(p.PLAN,plan,row["scope"])
    require(set(approval)==set(template)
            and all(approval[k]==v for k,v in template.items()
                    if k not in {"owner_approved","price_verified_on","account_queued_tokens","account_checks_confirmed"})
            and approval["owner_approved"] is True and approval["account_checks_confirmed"] is True
            and approval["price_verified_on"]==date.today().isoformat()
            and type(approval["account_queued_tokens"]) is int
            and approval["account_queued_tokens"]>=spec["tokens"], "Approval, price or account limits do not permit this job")
    return approval


def resource_gate(root):
    require(p.closeout.run.pilot.windows_memory()>=1024**3 and shutil.disk_usage(root).free>=20*1024**3,
            "Dispatch requires 1 GiB available RAM and 20 GiB free disk")


def reserve(db, row, spec, plan, approval, approval_sha256):
    require(row["state"]=="prepared", "Job is not eligible for a new reservation")
    require(not db.execute("""select 1 from jobs where state in
        ('upload_pending','uploaded','submission_pending','submitted','terminal','downloaded') limit 1""").fetchone(),
        "Resolve and import the active or ambiguous job first")
    if row["scope"]=="full":
        # Retried smoke results count toward the same smoke objective.
        count = db.execute("""select count(*) from vectors v join jobs j on j.id=v.job where j.scope='smoke'""").fetchone()[0]
        require(count==plan["jobs"][0]["inputs"], "Import the complete smoke cohort before full dispatch")
    for scope,cap in ((None,plan["caps"]), (row["scope"],approval["caps"])):
        totals = db.execute("""select coalesce(sum(tokens),0),coalesce(sum(requests),0),coalesce(sum(nanodollars),0),count(*)
            from reservations r join jobs j on r.job=j.id where ? is null or j.scope=?""",[scope,scope]).fetchone()
        demand = (spec["tokens"],spec["requests"],spec["tokens"]*p.RATE,1)
        require(all(old+new<=cap[field] for old,new,field in zip(totals,demand,
                ("tokens","requests","nanodollars","jobs"),strict=True)), "Cumulative reservation exceeds budget")
    with db:
        db.execute("insert into reservations values (?,?,?,?,?)",[row["id"],*demand[:3],approval_sha256])
        db.execute("update jobs set state='upload_pending' where id=?",[row["id"]])
        db.execute("insert into events(job,state) values (?,'upload_pending')",[row["id"]])


class Transport:
    def __init__(self):
        key = os.getenv("OPENAI_API_KEY")
        require(key, "OPENAI_API_KEY is absent from the process environment")
        self.client = httpx.Client(base_url="https://api.openai.com/v1",headers={"Authorization":f"Bearer {key}"},
                                  transport=httpx.HTTPTransport(retries=0),timeout=120,follow_redirects=False)

    def close(self):
        self.client.close()

    def call(self, method, path, **kwargs):
        response = self.client.request(method,path,**kwargs)
        require(response.is_success, f"Provider operation returned HTTP {response.status_code}; inspect or reconcile")
        return response.json()

    def upload(self, path, remote_name):
        with path.open("rb") as handle:
            return self.call("POST","/files",data={"purpose":"batch"},
                             files={"file":(remote_name,handle,"application/jsonl")})

    def create(self, file_id, metadata):
        return self.call("POST","/batches",json=dict(input_file_id=file_id,endpoint=p.ENDPOINT,
                                                    completion_window="24h",metadata=metadata))

    def get_file(self, identity):
        return self.call("GET",f"/files/{identity}")

    def status(self, identity):
        return self.call("GET",f"/batches/{identity}")

    def download(self, identity, handle):
        with self.client.stream("GET",f"/files/{identity}/content") as response:
            require(response.is_success, f"Provider download returned HTTP {response.status_code}")
            for block in response.iter_bytes(chunk_size=1024**2):
                handle.write(block)


def remote_metadata(plan, spec):
    return {"travelmind_plan":sha256(p.canonical(plan)).hexdigest(),"travelmind_job":spec["job"],
            "payload_sha256":spec["payload_sha256"]}


def remote_name(plan,spec):
    return f"travelmind-{remote_metadata(plan,spec)['travelmind_plan'][:12]}-{spec['job']}-{spec['payload_sha256']}.jsonl"


def file_identity(value, plan, spec):
    require(value["filename"]==remote_name(plan,spec) and value["purpose"]=="batch"
            and value["bytes"]==spec["bytes"], "Provider file does not match prepared upload")
    return provider_id(value["id"],"file-")


def provider_id(value,prefix):
    require(isinstance(value,str) and value.startswith(prefix) and value.isascii()
            and all(c.isalnum() or c in "_-" for c in value), "Unexpected provider identifier")
    return value


def remote_identity(value, plan, spec, row):
    require(value["input_file_id"]==row["file_id"] and value["endpoint"]==p.ENDPOINT
            and value.get("metadata")==remote_metadata(plan,spec) and value["completion_window"]=="24h",
            "Remote batch identity does not match ledger")
    return provider_id(value["id"],"batch_")


def submit(db, root, job, plan, approval_path, transport_factory=Transport, *,
           approval_loader=load_approval, remote_plan=None):
    row = load_job(db,job)
    spec = json.loads(row["detail"])
    approval = approval_loader(approval_path,plan,row,spec)
    resource_gate(root)
    folder = folder_for(root,row)
    p.verify_job(folder,spec)
    remote_plan = plan if remote_plan is None else remote_plan
    require(row["state"] in ("prepared","uploaded"), "Do not retry an ambiguous upload or submission; reconcile first")
    with closing(transport_factory()) as transport:
        if row["state"]=="prepared":
            reserve(db,row,spec,plan,approval,p.digest(approval_path))
            file_id = file_identity(transport.upload(folder/"input.jsonl",remote_name(remote_plan,spec)),remote_plan,spec)
            change(db,job,"upload_pending","uploaded",file_id=file_id)
            row = load_job(db,job)
        else:
            require(db.execute("select 1 from reservations where job=?",[job]).fetchone(),
                    "Uploaded job lacks a durable reservation")
        change(db,job,"uploaded","submission_pending",dispatch_approval_sha256=p.digest(approval_path))
        remote = transport.create(row["file_id"],remote_metadata(remote_plan,spec))
        change(db,job,"submission_pending","submitted",batch_id=remote_identity(remote,remote_plan,spec,row))


def reconcile(db, row, plan, identity, transport):
    spec = json.loads(row["detail"])
    job = row["id"]
    if row["state"]=="upload_pending":
        identity = provider_id(identity,"file-")
        result = file_identity(transport.get_file(identity),plan,spec)
        require(identity==result, "Reconciled file ID mismatch")
        checksum = sha256()

        class Sink:
            write = staticmethod(checksum.update)

        transport.download(identity,Sink())
        require(checksum.hexdigest()==spec["payload_sha256"], "Reconciled provider file bytes differ")
        change(db,job,"upload_pending","uploaded",file_id=result)
    elif row["state"]=="submission_pending":
        identity = provider_id(identity,"batch_")
        result = remote_identity(transport.status(identity),plan,spec,row)
        require(identity==result, "Reconciled Batch ID mismatch")
        change(db,job,"submission_pending","submitted",batch_id=result)
    else:
        raise ValueError("No ambiguous operation to reconcile")


def poll(db, row, plan, transport):
    require(row["state"]=="submitted", "Status requires a persisted Batch ID")
    spec = json.loads(row["detail"])
    value = transport.status(row["batch_id"])
    require(remote_identity(value,plan,spec,row)==row["batch_id"] and value["status"] in TERMINAL|ACTIVE,
            "Unknown provider status or Batch ID")
    result = {k:value.get(k) for k in ("status","request_counts","output_file_id","error_file_id")}
    for key in ("output_file_id","error_file_id"):
        if result[key]:
            provider_id(result[key],"file-")
    target = "terminal" if result["status"] in TERMINAL else "submitted"
    change(db,row["id"],"submitted",target,remote=p.canonical(result).decode())
    return result


def fetch(db, root, row, transport):
    require(row["state"]=="terminal", "Download requires terminal provider state")
    remote = json.loads(row["remote"])
    target = root/"downloads"/row["id"]
    target.parent.mkdir(exist_ok=True)
    with TemporaryDirectory(dir=target.parent,prefix=".download-") as tmp:
        stage = Path(tmp)/"files"
        stage.mkdir()
        files = {}
        for kind in ("output","error"):
            if identity := remote[f"{kind}_file_id"]:
                path = stage/f"{kind}.jsonl"
                with path.open("wb") as handle:
                    transport.download(identity,handle)
                    handle.flush()
                    os.fsync(handle.fileno())
                files[path.name] = dict(id=identity,sha256=p.digest(path),bytes=path.stat().st_size)
        receipt = dict(remote=remote,files=files)
        save_json(stage/"receipt.json",receipt)
        if target.exists():
            require(p.read(target/"receipt.json")==receipt, "Downloaded bytes changed")
        else:
            os.rename(stage,target)
    change(db,row["id"],"terminal","downloaded",receipt=p.digest(target/"receipt.json"))


def validated_requests(folder,spec):
    p.verify_job(folder,spec)
    expected = {}
    keys = set()
    tokens = 0
    with (folder/"input.jsonl").open("rb") as handle:
        for ordinal,mapping in enumerate(rows(folder/"requests.jsonl")):
            line = handle.readline(MAX_LINE+1)
            payload = json.loads(line)
            ident = mapping["custom_id"]
            inputs = mapping["inputs"]
            payload_rows = []
            for text,item in zip(payload["body"]["input"],inputs,strict=True):
                require(item["key"] not in keys and 0<item["tokens"]<=384
                        and item["sha256"]==sha256(text.encode()).hexdigest()
                        and p.input_key(p.MODEL_PIN,"document",text)==item["key"], "Input mapping differs")
                keys.add(item["key"])
                tokens += item["tokens"]
                payload_rows.append((item["key"],text,item["tokens"],item["sha256"]))
            generated = p.request(payload_rows,spec["job"],ordinal)
            require(generated==(line,mapping) and ident not in expected and
                    0<len(inputs)<=128 and sum(x["tokens"] for x in inputs)<=25_000, "Request plan differs")
            expected[ident] = inputs
        require(not handle.read(1), "Unmapped request payload")
    require((len(expected),len(keys),tokens)==(spec["requests"],spec["inputs"],spec["tokens"]),
            "Request counts differ from receipt")
    return expected


class NormStatistics:
    def __init__(self):
        self.raw = dict(count=0,minimum=None,maximum=None,max_deviation=None)
        self.stored = self.raw.copy()
        self.last_input_key = None
        self.nonfinite = 0

    @staticmethod
    def observe(stats, norm):
        stats["count"] += 1
        stats["minimum"] = min(stats["minimum"],norm) if stats["minimum"] is not None else norm
        stats["maximum"] = max(stats["maximum"],norm) if stats["maximum"] is not None else norm
        stats["max_deviation"] = max(abs(stats["minimum"]-1),abs(stats["maximum"]-1))

    def receipt(self):
        return dict(raw=self.raw,stored=self.stored,nonfinite=self.nonfinite,last_input_key=self.last_input_key)


def embedding(value, *, norm_tolerance=DEFAULT_NORM_TOLERANCE, statistics=None):
    if statistics is not None:
        require(isinstance(value,str),"Document embedding requires Base64")
        norm_tolerance = DOCUMENT_NORM_POLICY["raw_tolerance"]
    if isinstance(value,str):
        raw = base64.b64decode(value,validate=True)
        require(len(raw)==p.DIM*4,"Invalid base64 vector byte length")
        vector = np.frombuffer(raw,dtype="<f4")
    else:
        require(isinstance(value,list) and len(value)==p.DIM and
                all(type(x) in (int,float) for x in value),"Invalid float vector")
        vector = np.asarray(value,dtype="<f4")
    require(norm_tolerance in (DEFAULT_NORM_TOLERANCE, SMOKE_RECOVERY_NORM_TOLERANCE),
            "Unrecognized input norm tolerance")
    finite = bool(np.isfinite(vector).all())
    if statistics is not None and not finite:
        statistics.nonfinite += 1
    require(finite,"Invalid vector values or norm")
    norm = float(np.linalg.norm(vector.astype(np.float64)))
    if statistics is not None:
        statistics.observe(statistics.raw,norm)
    require(norm>0 and abs(norm-1)<=norm_tolerance,
            "Invalid vector values or norm")
    # Match the validated pilot storage normalization.
    normalized = vector/np.float32(norm)
    if statistics is not None:
        require(normalized.dtype==np.dtype("<f4") and np.isfinite(normalized).all(),"Invalid normalized vector values")
        stored_norm = float(np.linalg.norm(normalized.astype(np.float64)))
        statistics.observe(statistics.stored,stored_norm)
        require(abs(stored_norm-1)<=DOCUMENT_NORM_POLICY["stored_tolerance"], "Invalid post-normalization vector norm")
    return normalized


def decoded(body, entries, *, norm_tolerance=DEFAULT_NORM_TOLERANCE, statistics=None):
    require(body["model"]==p.MODEL and len(body["data"])==len(entries),"Provider model or assignment count differs")
    vectors = {}
    for assignment in body["data"]:
        i = assignment["index"]
        require(type(i) is int and 0<=i<len(entries) and i not in vectors,"Invalid or duplicate vector index")
        if statistics is not None:
            statistics.last_input_key = entries[i]["key"]
        vectors[i] = embedding(assignment["embedding"],norm_tolerance=norm_tolerance,statistics=statistics)
    value = body.get("usage",{}).get("prompt_tokens")
    require(type(value) is int and value==sum(x["tokens"] for x in entries),
            "Provider token usage missing or mismatched; reconcile before retry")
    return [(entries[i]["key"],vectors[i]) for i in range(len(entries))],value


def read_results(download,expected,store,remote, *, norm_tolerance=DEFAULT_NORM_TOLERANCE, statistics=None):
    seen, successful = set(),set()
    buffer, tokens = [],0
    for name in ("output.jsonl","error.jsonl"):
        path = download/name
        if not path.exists():
            continue
        for line in rows(path):
            ident = line["custom_id"]
            require(ident in expected and ident not in seen,"Unknown or duplicate response custom_id")
            seen.add(ident)
            reply = line.get("response")
            if reply and reply["status_code"]==200 and not line.get("error"):
                require(name=="output.jsonl","Successful response in error file")
                vectors,usage = decoded(reply["body"],expected[ident],norm_tolerance=norm_tolerance,statistics=statistics)
                successful.add(ident)
                tokens += usage
                buffer.extend(vectors)
                if len(buffer)>=SHARD_ROWS:
                    publish(store,buffer[:SHARD_ROWS])
                    del buffer[:SHARD_ROWS]
            else:
                require(bool(line.get("error")) or (reply and 400<=reply["status_code"]<=599),
                        "Unrecognized provider request outcome")
    if buffer:
        publish(store,buffer)
    counts = remote.get("request_counts")
    require(counts and counts["total"]==len(expected) and counts["completed"]==len(successful)
            and counts["failed"]<=len(expected)-len(successful),
            "Terminal request counts cannot reconcile; hold reservation and do not retry")
    if remote["status"]=="completed":
        require(len(seen)==len(expected) and counts["failed"]==len(expected)-len(successful),
                "Missing response assignments on completed Batch")
    return dict(usage_confirmed_tokens=tokens,usage_confirmed_nanodollars=tokens*p.RATE,
                succeeded_requests=len(successful),failed_requests=sorted(set(expected)-successful),
                successful_inputs=len(store.index),provider_status=remote["status"])


def publish(store,entries):
    keys,vector = zip(*entries,strict=True)
    store.publish(list(keys),np.asarray(vector,dtype="<f4"),0)


def import_job(db, root, row, *, recovery=None, successor_sha256=None):
    require(row["state"]=="downloaded","Import requires a checksummed download")
    download = root/"downloads"/row["id"]
    receipt = checked_download(download,row)
    spec = json.loads(row["detail"])
    given = validated_requests(folder_for(root,row),spec)
    norm_tolerance = DEFAULT_NORM_TOLERANCE
    if recovery is not None:
        require((row["id"],row["batch_id"],row["receipt"],spec["requests_sha256"]) ==
                tuple(recovery[k] for k in ("job","batch_id","download_receipt_sha256","requests_sha256")),
                "Smoke recovery binding differs")
        norm_tolerance = SMOKE_RECOVERY_NORM_TOLERANCE
    statistics = None
    if successor_sha256 is not None:
        require(recovery is None and row["scope"]=="full","General import binding requires full scope")
        statistics = NormStatistics()
    target = root/"vectors"/row["id"]
    target.parent.mkdir(exist_ok=True)
    with TemporaryDirectory(dir=target.parent,prefix=".import-") as tmp:
        stage = Path(tmp)/"vectors"
        store = VectorStore(stage,p.MODEL_PIN,p.DIM)
        try:
            result = read_results(download,given,store,receipt["remote"],norm_tolerance=norm_tolerance,
                                  statistics=statistics)
        except (ValueError, KeyError, TypeError, OverflowError) as error:
            if statistics is not None:
                failures = root/"validation_failures"
                failures.mkdir(exist_ok=True)
                p.pin(failures/f"{row['id']}.json",dict(job=row["id"],download_sha256=row["receipt"],
                      successor_sha256=successor_sha256, reason=str(error), norm_statistics=statistics.receipt()))
            raise
        complete = dict(result,download_sha256=row["receipt"],job=row["id"],model_fingerprint=p.MODEL_PIN,
                        request_mapping_sha256=spec["requests_sha256"],shard_rows_max=SHARD_ROWS,
                        dtype="<f4",dimensions=p.DIM,shards=store.shards)
        if recovery is not None:
            complete["local_recovery_sha256"] = sha256(p.canonical(recovery)).hexdigest()
        if statistics is not None:
            complete.update(successor_sha256=successor_sha256,vector_policy=DOCUMENT_NORM_POLICY,
                            norm_statistics=statistics.receipt())
        save_json(stage/"receipt.json",complete)
        if target.exists():
            verify_shards(target,complete)
        else:
            os.rename(stage,target)
        store = verify_shards(target,complete)
        with db:
            db.executemany("insert into vectors values (?,?,?,?)",
                           ((key,row["id"],shard,i) for key,(shard,i) in store.index.items()))
            db.execute("update jobs set state='imported',receipt=? where id=?",
                       [p.digest(target/"receipt.json"),row["id"]])
            db.execute("insert into events(job,state) values (?,'imported')",[row["id"]])
    return result


def verify_shards(target,complete):
    require(p.read(target/"receipt.json")==complete and complete["model_fingerprint"]==p.MODEL_PIN
            and complete["dimensions"]==p.DIM and complete["dtype"]=="<f4","Published job receipt differs")
    store = VectorStore(target,p.MODEL_PIN,p.DIM)
    require(store.shards==complete["shards"] and all(len(s["keys"])<=SHARD_ROWS for s in store.shards.values())
            and len(store.index)==complete["successful_inputs"],"Published vector inventory differs")
    if "vector_policy" in complete:
        require(complete["vector_policy"]==DOCUMENT_NORM_POLICY and
                complete["norm_statistics"]["stored"]["count"]==len(store.index),"Stored vector policy differs")
        for _, block in store.blocks():
            norms = np.linalg.norm(block.astype(np.float64),axis=1)
            require(bool(np.all(np.abs(norms-1)<=DOCUMENT_NORM_POLICY["stored_tolerance"])),
                    "Published post-normalization vector norm differs")
    return store


def checked_download(download,row):
    require(p.digest(download/"receipt.json")==row["receipt"],"Download receipt differs")
    receipt = p.read(download/"receipt.json")
    require(receipt["remote"]==json.loads(row["remote"]) and
            set(receipt["files"])=={f"{k}.jsonl" for k in ("output","error") if receipt["remote"][f"{k}_file_id"]}
            and set(x.name for x in download.iterdir())==set(receipt["files"])|{"receipt.json"},
            "Downloaded files differ from provider receipt")
    for name,value in receipt["files"].items():
        require(p.digest(download/name)==value["sha256"] and (download/name).stat().st_size==value["bytes"],
                "Downloaded response checksum differs")
    return receipt


def retry(db,root,row):
    require(row["state"]=="imported" and row["id"]==row["root_job"],"Only one retry of a reconciled original job")
    target = root/"vectors"/row["id"]
    require(p.digest(target/"receipt.json")==row["receipt"],"Imported receipt differs")
    complete = p.read(target/"receipt.json")
    verify_shards(target,complete)
    failed = set(complete["failed_requests"])
    require(failed,"No missing inputs to retry")
    spec = json.loads(row["detail"])
    origin = folder_for(root,row)
    expected = validated_requests(origin,spec)
    require(failed<=expected.keys(),"Unknown failed request")
    namespace = row["id"]+"-retry"
    dest = root/"retries"
    dest.mkdir(exist_ok=True)
    existing = db.execute("select * from jobs where root_job=? and id<>?",[row["id"],row["id"]]).fetchone()
    if existing:
        p.verify_job(folder_for(root,existing),json.loads(existing["detail"]))
        return existing["id"]

    def missing():
        for payload in rows(origin/"input.jsonl"):
            if payload["custom_id"] in failed:
                for text,info in zip(payload["body"]["input"],expected[payload["custom_id"]],strict=True):
                    require(not db.execute("select 1 from vectors where input_key=?",[info["key"]]).fetchone(),
                            "Refusing to regenerate an already imported input")
                    yield info["key"],text,info["tokens"],info["sha256"]

    with TemporaryDirectory(dir=dest,prefix=".retry-") as tmp:
        stage = Path(tmp)
        jobs = p.stage_jobs(stage,missing(),namespace)
        require(len(jobs)==1 and jobs[0]["requests"]<=len(failed),"Retry exceeds original request envelope")
        job = jobs[0] | {"scope":row["scope"]}
        folder = dest/job["job"]
        if folder.exists():
            p.verify_job(folder,job)
        else:
            os.rename(stage/job["job"],folder)
        with db:
            add_job(db,job,row["root_job"])
    return job["job"]


def validate_store(db, root, plan):
    count = 0
    usage = 0
    for row in db.execute("select * from jobs where state='imported' order by id"):
        target = root/"vectors"/row["id"]
        require(p.digest(target/"receipt.json")==row["receipt"],"Published job receipt checksum differs")
        complete = p.read(target/"receipt.json")
        spec = json.loads(row["detail"])
        expected_requests = validated_requests(folder_for(root,row),spec)
        require(set(complete["failed_requests"]) <= expected_requests.keys() and
                complete["request_mapping_sha256"]==spec["requests_sha256"],"Published result input bindings differ")
        successful = {item["key"] for cid,items in expected_requests.items()
                      if cid not in complete["failed_requests"] for item in items}
        store = verify_shards(target,complete)
        saved = {r[0]:(r[1],r[2]) for r in db.execute(
            "select input_key,shard,vector_row from vectors where job=?",[row["id"]])}
        require(saved==store.index and saved.keys()==successful,"Ledger and immutable shard mapping differ")
        count += len(saved)
        usage += complete["usage_confirmed_tokens"]
    expected = sum(j["inputs"] for j in plan["jobs"])
    require(count==db.execute("select count(*) from vectors").fetchone()[0] and count<=expected,
            "Unexpected vector mapping rows")
    reserved = db.execute("""select count(*), coalesce(sum(requests),0), coalesce(sum(tokens),0),
        coalesce(sum(nanodollars),0) from reservations""").fetchone()
    return dict(imported_new_vectors=count, expected_new_vectors=expected,
                reused_pilot_vectors=787, missing_new_vectors=expected-count, reported_usage_tokens=usage,
                reservations=dict(zip(("jobs","requests","tokens","nanodollars"),reserved,strict=True)))
