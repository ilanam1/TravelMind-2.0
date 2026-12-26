"""Deterministic offline Batch payload preparation from the accepted chunk inventory."""

from contextlib import ExitStack
from hashlib import sha256
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

import duckdb

from evaluation.chunking_full import closeout
from evaluation.chunking_full.run import digest, pin, require
from evaluation.chunking_pilot.core import canonical
from evaluation.chunking_readiness.embedding_r3.adapters import HostedCounter
from evaluation.chunking_readiness.embedding_r3.runner import batches, input_key
from evaluation.corpus_pilot.source import save_json

HERE = Path(__file__).resolve().parent
PLAN = HERE / "readiness_v1"
STORE = Path("C:/TravelMindBuilds/wikivoyage-embeddings-cl100k-v1")
MODEL = "text-embedding-3-small"
MODEL_PIN = closeout.MODEL
DIM = 1536
RATE = 10  # USD 0.01 per million, in nanodollars per token
LIMITS = dict(request_inputs=128, request_tokens=25_000, job_inputs=45_000, job_bytes=100_000_000,
              active_jobs=1, input_tokens=384)
ENDPOINT = "/v1/embeddings"
read = closeout.read


def verify_inputs():
    source = closeout.integrity()
    require(source == read(closeout.OUT/"integrity.json"), "Full chunk closeout differs")
    progress = read(closeout.OUT/"progress.json")
    for name, expected in progress["artifacts"].items():
        require(digest(closeout.OUT/name) == expected, f"Changed closeout asset: {name}")
    inv = read(closeout.OUT/"embedding_inventory.json")
    require((inv["model_fingerprint"],inv["dimensions"],inv["role"],inv["chunk_occurrences"],inv["unique_inputs"],
             inv["duplicate_inputs"],inv["missing_inputs"],inv["missing_tokens"]) ==
            (MODEL_PIN,DIM,"document",664983,661712,3271,660925,53396777), "Frozen embedding inventory differs")
    require(inv["new_vector_f32_bytes"] == inv["missing_inputs"]*DIM*4 and
            inv["total_vector_f32_bytes"] == inv["unique_inputs"]*DIM*4 and
            read(closeout.OUT/"vector_reuse.json")["reusable_inputs"] == inv["unique_inputs"]-inv["missing_inputs"],
            "Vector size or reuse accounting differs")
    return inv, {n: digest(closeout.OUT/n) for n in (*progress["artifacts"], "progress.json")}


def iter_partition(db, part):
    path = closeout.FULL/f"partition-{part:04}"/"chunks.parquet"
    cursor = db.execute("""select i.input_key,i.input_sha256,i.tokens,c.model_facing_text,c.family,
        c.geography.scope, c.chunk_id from inventory i join read_parquet(?) c
        on i.representative_chunk_id=c.chunk_id where i.source_partition=? and i.pilot_shard is null
        order by i.input_key""",[str(path),part])
    while rows := cursor.fetchmany(256):
        yield from rows


def checked(rows):
    for key, sha, n, text, *_ in rows:
        require(text and 0 < n <= LIMITS["input_tokens"] and sha256(text.encode()).hexdigest() == sha
                and input_key(MODEL_PIN,"document",text) == key, "Invalid embedding input binding")
        yield key,text,n,sha


def request(group, job, ordinal):
    mapping = [dict(key=key, sha256=sha, tokens=tokens) for key,_,tokens,sha in group]
    custom_id = "tm-" + sha256(canonical([MODEL_PIN,job,ordinal,mapping])).hexdigest()[:48]
    payload = dict(custom_id=custom_id, method="POST", url=ENDPOINT, body=dict(
                   model=MODEL, dimensions=DIM, encoding_format="base64", input=[r[1] for r in group]))
    line = canonical(payload)+b"\n"
    return line, dict(custom_id=custom_id, job=job, inputs=mapping, payload_sha256=sha256(line).hexdigest())


def stage_jobs(root, entries, scope, *, limits=LIMITS):
    jobs = []
    stack = ExitStack()
    totals = dict(inputs=0,tokens=0,requests=0,bytes=0)
    name = f"{scope}-001"
    try:
        for group in batches(entries,limits["request_inputs"],limits["request_tokens"]):
            line,mapping = request(group,name,totals["requests"])
            if totals["requests"] and (totals["inputs"]+len(group)>limits["job_inputs"]
                                      or totals["bytes"]+len(line)>limits["job_bytes"]):
                stack.close()
                jobs.append(finish(root,name,scope,totals))
                name = f"{scope}-{len(jobs)+1:03}"
                totals = dict(inputs=0,tokens=0,requests=0,bytes=0)
                line,mapping = request(group,name,0)
            require(len(group)<=limits["job_inputs"] and len(line)<=limits["job_bytes"], "Request exceeds job bounds")
            if not totals["requests"]:
                folder = root/name
                folder.mkdir()
                payload = stack.enter_context((folder/"input.jsonl").open("wb"))
                manifest = stack.enter_context((folder/"requests.jsonl").open("wb"))
            payload.write(line)
            manifest.write(canonical(mapping)+b"\n")
            totals["inputs"] += len(group)
            totals["tokens"] += sum(row[2] for row in group)
            totals["requests"] += 1
            totals["bytes"] += len(line)
    finally:
        stack.close()
    if totals["requests"]:
        jobs.append(finish(root,name,scope,totals))
    return jobs


def finish(root,name,scope,totals):
    return dict(job=name, scope=scope, **totals, payload_sha256=digest(root/name/"input.jsonl"),
                requests_sha256=digest(root/name/"requests.jsonl"))


def code_pins():
    return {p.name:digest(p) for p in sorted(HERE.glob("*.py"))}


def prepare():
    if PLAN.exists():
        return verify_plan()
    started = perf_counter()
    inv,pins = verify_inputs()
    with TemporaryDirectory(prefix=".plan-",dir=HERE) as temporary:
        tmp = Path(temporary)
        root = tmp/"ready"
        payloads = root/"jobs"
        payloads.mkdir(parents=True)
        with duckdb.connect(config={"threads":1,"memory_limit":"256MB","preserve_insertion_order":"false",
                                    "temp_directory":temporary}) as db:
            db.read_parquet(str(closeout.OUT/"unique_inputs.parquet")).create_view("inventory")
            db.read_parquet(str(closeout.OUT/"chunk_mapping.parquet")).create_view("mapping")
            n = db.execute("select count(*) from mapping").fetchone()[0]
            unique = db.execute("select count(*) from (select chunk_id from mapping group by 1)").fetchone()[0]
            unmatched = db.execute("select count(*) from mapping anti join inventory using(input_key)").fetchone()[0]
            require(n == unique == inv["chunk_occurrences"] and not unmatched, "Chunk mapping is not one-to-one by chunk ID")
            selected = []
            for part in range(64):
                bounds = {f:[] for f in ("narrative","listing")}
                for row in iter_partition(db,part):
                    family = row[4]
                    if len(bounds[family]) < 4:
                        bounds[family].append(row)
                    else:
                        seq = sorted(bounds[family]+[row],key=lambda r:(r[2],r[0]))
                        bounds[family] = seq[:2]+seq[-2:]
                require(all(len(x)==4 for x in bounds.values()), f"Insufficient smoke strata: {part}")
                selected.extend((part,row) for f in sorted(bounds) for row in bounds[f])
            smoke_keys = {row[0] for _,row in selected}
            require(len(smoke_keys)==512, "Smoke inputs must be 512 distinct missing keys")
            smoke = stage_jobs(payloads,checked(row for _,row in selected),"smoke")
            require(len(smoke)==1, "Smoke must fit a single job")
            rest = stage_jobs(payloads,checked(row for part in range(64) for row in iter_partition(db,part)
                                               if row[0] not in smoke_keys),"full")
        jobs = smoke+rest
        require(sum(j["inputs"] for j in jobs)==inv["missing_inputs"]
                and sum(j["tokens"] for j in jobs)==inv["missing_tokens"], "Dispatch totals differ from closeout")
        model = read(closeout.FULL/"run.json")["model"]
        counter = HostedCounter(closeout.run.frozen.base.READINESS/"cl100k_base.tiktoken")
        require(closeout.run.pilot.string_hashes(counter.identity)==model["tokenizer"] and
                all(counter.count(r[3])==r[2] for _,r in selected), "Smoke tokenizer or exact count differs")
        plan = dict(version=1,target=str(STORE.resolve()),model=MODEL,model_fingerprint=MODEL_PIN,
                    dimensions=DIM,role="document",chunk_policy="structure-384-0--literal_header",
                    tokenizer=model["tokenizer"],
                    source_run_sha256=digest(closeout.FULL/"run.json"),closeout=pins,code=code_pins(),
                    rate_nanodollars_per_token=RATE, limits=LIMITS, jobs=jobs,
                    caps=caps(jobs), smoke_caps=caps(smoke))
        save_json(root/"execution_manifest.json",plan)
        for scope in ("smoke","full"):
            save_json(root/f"{scope}_approval_template.json",approval(root,plan,scope))
        save_json(root/"smoke_membership.json",[dict(source_partition=p,key=r[0],tokens=r[2],family=r[4],
                                                   geo_scope=r[5],chunk_id=r[6]) for p,r in selected])
        save_json(root/"offline_resources.json",dict(seconds=perf_counter()-started,
            peak_working_set_bytes=closeout.run.pilot.peak_bytes(),
            available_ram_bytes=closeout.run.pilot.windows_memory(),
            staged_payload_bytes=sum(j["bytes"] for j in jobs)))
        os.rename(root,PLAN)
    return verify_plan()


def caps(jobs):
    tokens = 2*sum(job["tokens"] for job in jobs)
    return dict(tokens=tokens, nanodollars=tokens*RATE,
                jobs=2*len(jobs), requests=2*sum(job["requests"] for job in jobs))


def approval(root,plan,scope):
    return dict(owner_approved=False,scope=scope,manifest_sha256=digest(root/"execution_manifest.json"),
                caps=plan["smoke_caps"] if scope=="smoke" else plan["caps"], limits=plan["limits"],
                batch_rate_nanodollars_per_token=RATE, price_verified_on=None, account_queued_tokens=None,
                account_checks_confirmed=False)


def verify_plan():
    plan = read(PLAN/"execution_manifest.json")
    require(plan["code"] == code_pins() and plan["target"] == str(STORE.resolve())
            and plan["source_run_sha256"] == digest(closeout.FULL/"run.json"), "Execution code or target changed")
    for name, expected in plan["closeout"].items():
        require(digest(closeout.OUT/name)==expected, f"Changed closeout asset: {name}")
    for job in plan["jobs"]:
        verify_job(PLAN/"jobs"/job["job"],job)
    return plan


def verify_job(folder,job):
    require(digest(folder/"input.jsonl")==job["payload_sha256"]
            and digest(folder/"requests.jsonl")==job["requests_sha256"],"Job payload or mapping changed")
