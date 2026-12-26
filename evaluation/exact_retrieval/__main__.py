"""Offline full embedding closeout and bounded exact-search benchmark."""

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import sqlite3
from tempfile import TemporaryDirectory
from time import perf_counter

import numpy as np
import pyarrow.parquet as pq

from evaluation.batch_embedding import execution, successor
from evaluation.batch_embedding import planner as p
from evaluation.corpus_full.__main__ import peak_bytes, windows_memory
from evaluation.corpus_pilot.source import save_json
from . import store

OUT = store.OUT
GIB = 1024**3
SUCCESSOR = "6cebd7a02f6b4027cb28e919412589687be632111252f71ef82f53586a2473cc"
require, digest, read = p.require,p.digest,p.read

SCHEMA = """
create table inputs(key text primary key, pilot_shard text, pilot_row integer, occurrences integer) without rowid;
create index pilot_vectors on inputs(pilot_shard,pilot_row) where pilot_shard is not null;
create table chunks(chunk_id text primary key,parent_id text,input_key text,part integer,
    row_group integer,row_offset integer) without rowid;
create index chunk_parents on chunks(parent_id,chunk_id);
create index chunk_inputs on chunks(input_key,chunk_id);
create table shards(job text,shard text,path text,rows integer,bytes integer,modified_ns integer,
    receipt_sha256 text,vector_sha256 text,primary key(job,shard)) without rowid;
"""


def resource_gate(destination, *, disk):
    require(windows_memory()>=store.MIN_RAM and shutil.disk_usage(destination).free>=disk,
            "Offline retrieval requires at least 1 GiB available RAM and the declared disk reserve")


def inventory_rows(path):
    for batch in pq.ParquetFile(path).iter_batches(batch_size=4096,use_threads=False):
        yield from batch.to_pylist()


def shard(db, job, folder, item):
    file = folder/"vectors.npy"
    receipt = folder/"receipt.json"
    db.execute("insert into shards values (?,?,?,?,?,?,?,?)",[job,folder.name,str(file),len(item["keys"]),
               *store.stat(file),digest(receipt),item["sha256"]])


def embed_audit(db, original, manifest, sha):
    root = p.STORE
    original_pin = successor.fingerprint(original)
    with closing(store.readonly(root/"execution.sqlite")) as ledger:
        require([r[0] for r in ledger.execute("select pin from run")]==[original_pin],"Execution pin differs")
        summary = successor.progress(ledger,root,original,manifest,sha,validate=True)
        require(summary["job_states"]=={"imported":16} and summary["cumulative_reservations"]==
                dict(jobs=16,requests=5164,tokens=53396777,nanodollars=533967770)
                and summary["reported_usage_tokens"]==53396777 and summary["reported_usage_nanodollars"]==533967770
                and summary["available_unique_vectors"]==661712,"Completed provider ledger totals differ")
        receipts = {}
        for row in ledger.execute("select * from jobs order by id"):
            folder = root/"vectors"/row["id"]
            complete = read(folder/"receipt.json")
            download = root/"downloads"/row["id"]
            verified = execution.checked_download(download,dict(row)|{"receipt":complete["download_sha256"]})
            receipts[row["id"]] = dict(vector_receipt_sha256=row["receipt"],download_sha256=complete["download_sha256"],
                                       output_files=verified["files"],inputs=complete["successful_inputs"],
                                       usage_tokens=complete["usage_confirmed_tokens"])
            for name,item in complete["shards"].items():
                shard(db,row["id"],folder/name,item)
    return summary,receipts


def populate(db,source_assets):
    root = p.closeout.FULL
    accepted = p.closeout.OUT
    docs = p.closeout.pilot_vectors()
    db.executemany("insert into inputs values (?,?,?,?)",(
        (r["input_key"],r["pilot_shard"],r["pilot_vector_row"],r["occurrences"])
        for r in inventory_rows(accepted/"unique_inputs.parquet")))
    reusable = list(db.execute("select key,pilot_shard,pilot_row from inputs where pilot_shard is not null order by key"))
    require(len(reusable)==787 and len({tuple(r)[1:] for r in reusable})==len(reusable)
            and all(docs.get(key,(None,None,None))[1:]==(name,i) for key,name,i in reusable),
            "Pilot document reuse does not match verified provenance")
    pilot = p.closeout.run.frozen.base.RESULTS/"vectors"/store.MODEL
    for name in sorted({r[1] for r in reusable}):
        shard(db,"pilot",pilot/name,read(pilot/name/"receipt.json"))
    db.executemany("insert into chunks values (?,?,?,?,null,null)",(
        (r["chunk_id"],r["parent_occurrence_id"],r["input_key"],r["source_partition"])
        for r in inventory_rows(accepted/"chunk_mapping.parquet")))
    n = 0
    geography = p.closeout.run.SOURCE/"inventory/source.sqlite"
    with closing(store.readonly(geography)) as inventory:
        for part in range(64):
            file = root/f"partition-{part:04d}"/"chunks.parquet"
            source_assets[str(file)] = store.stat(file)
            parquet = pq.ParquetFile(file)
            seen = {}
            for group in range(parquet.num_row_groups):
                rows = parquet.read_row_group(group,columns=["chunk_id","parent_occurrence_id","article",
                       "geography.evidence_ref","embedding_input_sha256"],use_threads=False).to_pylist()
                update = []
                for offset,c in enumerate(rows):
                    a = c["article"]
                    page = a["page_id"]
                    if page not in seen:
                        item = inventory.execute("select p.revision from pages p join context c using(id) where id=?",
                                                 [page]).fetchone()
                        require(item is not None,"Missing source page context")
                        seen[page] = item[0]
                    require(a["revision"]==seen[page] and c["geography"]["evidence_ref"].endswith(":context:"+page),
                            "Chunk provenance join disagrees with source geography")
                    key = successor.fingerprint([store.MODEL,"document",c["embedding_input_sha256"].hex()])
                    update.append((group,offset,c["chunk_id"],c["parent_occurrence_id"],part,key))
                matched = db.executemany("""update chunks set row_group=?,row_offset=? where chunk_id=?
                    and parent_id=? and part=? and input_key=? and row_group is null""",update).rowcount
                require(matched==len(update),"Chunk-to-input mapping disagrees with serialized occurrence")
                n += matched
            db.commit()
    require(n==664983 and db.execute("select count(*) from chunks where row_group is null").fetchone()[0]==0,
            "Incomplete chunk locator coverage")
    # The execution database is attached read-only to the derived lookup.
    db.execute("attach database ? as ledger",[(p.STORE/"execution.sqlite").resolve().as_uri()+"?mode=ro"])
    require(db.execute("""select count(*) from inputs i left join ledger.vectors v on i.key=v.input_key
        where (i.pilot_shard is null)!=(v.input_key is not null)""").fetchone()[0]==0
        and db.execute("""select count(*) from ledger.vectors v left join inputs i on i.key=v.input_key
                         where i.key is null""").fetchone()[0]==0
        and db.execute("select count(*),sum(occurrences) from inputs").fetchone()==(661712,664983)
        and db.execute("""select count(*) from (select input_key,count(*) n from chunks group by input_key) c
            left join inputs i on c.input_key=i.key where i.key is null or c.n!=i.occurrences""").fetchone()[0]==0,
        "Vector keys or independent occurrence counts differ")
    return geography


def audit():
    if (OUT/"completion.json").exists():
        with store.Store() as existing:
            return existing.seal["accounting"]
    begin=perf_counter()
    OUT.parent.mkdir(exist_ok=True)
    resource_gate(OUT.parent,disk=2*GIB)
    original,smoke_binding,manifest,sha = successor.load()
    require(sha==SUCCESSOR,"Successor manifest fingerprint differs")
    ledger=p.STORE/"execution.sqlite"
    initial = digest(ledger)
    inventory,pins = p.verify_inputs()
    require(inventory["unique_inputs"]==661712 and pins==manifest["closeout"],"Frozen closeout inventory differs")
    with closing(store.readonly(ledger)) as db:
        require(successor.verified_smoke(db,p.STORE,original,smoke_binding)==
                read(successor.OUT/"preservation.json")["smoke"],"Smoke artifact changed")
    with TemporaryDirectory(prefix=".stage-",dir=OUT.parent) as temp:
        target = Path(temp)/"closeout"
        target.mkdir()
        lookup=target/"lookup.sqlite"
        source_assets={str(ledger):store.stat(ledger)}
        with closing(sqlite3.connect(lookup.resolve().as_uri(),uri=True)) as db:
            db.executescript("pragma cache_size=-32768; pragma temp_store=FILE;"+SCHEMA)
            accounting,jobs = embed_audit(db,original,manifest,sha)
            geographic = populate(db,source_assets)
            source_assets[str(geographic)]=store.stat(geographic)
            new,pilot = [db.execute("select sum(bytes) from shards where (job='pilot')=?",[x]).fetchone()[0]
                         for x in (False,True)]
            shard_count = db.execute("select count(*) from shards").fetchone()[0]
        require(digest(ledger)==initial and all(store.stat(Path(f))==value for f,value in source_assets.items()),
                "Accepted artifacts changed during the closeout")
        provider = sum(f.stat().st_size for f in (p.STORE/"downloads").rglob("*.jsonl"))
        total = sum(f.stat().st_size for f in p.STORE.rglob("*") if f.is_file())
        ledger_receipts = sum(f.stat().st_size for f in p.STORE.rglob("receipt.json"))+ledger.stat().st_size
        storage = dict(new_vector_arrays=new,reused_pilot_raw_bytes=787*store.DIM*4,
                       shared_pilot_array_bytes=pilot,provider_responses=provider,ledger_and_receipts=ledger_receipts,
                       other_execution_files=total-new-provider-ledger_receipts,execution_total=total,
                       accepted_input_mappings=sum(v["bytes"] for v in inventory["mappings"].values()),
                       derived_disk_lookup=lookup.stat().st_size,shards=shard_count)
        seal = dict(schema="travelmind.exact-store/1",status="complete",model=store.MODEL,dimensions=store.DIM,
                    successor_sha256=sha,ledger=str(ledger),ledger_sha256=initial,source_assets=source_assets,
                    geographic_inventory=str(geographic),chunk_root=str(p.closeout.FULL),lookup_sha256=digest(lookup),
                    unique_vectors=661712,chunk_mappings=664983,accounting=accounting,jobs=jobs,storage_bytes=storage,
                    audit_elapsed_seconds=perf_counter()-begin,audit_peak_bytes=peak_bytes(),
                    accepted_production_files=read(p.PLAN/"offline_integrity.json")["protected"],
                    preserved_evaluation_files=255,provider_calls=0)
        save_json(target/"completion.json",seal)
        os.rename(target,OUT)
    return accounting


def benchmark():
    path = OUT/"benchmark.json"
    if path.exists():
        return read(path)
    before=windows_memory()
    resource_gate(OUT,disk=GIB)
    begin=perf_counter()
    with store.Store() as reader:
        setup=perf_counter()-begin
        reservations=reader.seal["accounting"]["cumulative_reservations"]
        require(reservations["jobs"]==16,"Expected a completed store")
        base=p.closeout.run.frozen.base
        probe_paths=base.RESULTS/"vectors"/store.MODEL
        manifest=read(base.RESULTS/"hosted-structure-384-0--literal_header-vectors.json")
        require(manifest["model_fingerprint"]==store.MODEL,"Technical query model differs")
        selected=[r for r in manifest["development_queries"] if (r["intent"],r["language"]) in
                  {("D01","en"),("D08","he")}]
        require(len(selected)==2,"Missing technical probes")
        queries={}
        for line in selected:
            name,index=line["location"]
            filename=probe_paths/name/"vectors.npy"
            item=read(filename.with_name("receipt.json"))
            require(digest(filename)==item["sha256"] and item["keys"][index]==line["key"] and
                    item["model"]==store.MODEL and reader.input(line["key"]) is None,"Wrong cached query key")
            queries[line["intent"]+"/"+line["language"]]=np.load(filename,mmap_mode="r")[index].copy()
        runs=[]

        def measure(q, vector, size, expected=None):
            available_before=windows_memory()
            start=perf_counter()
            hits,n=reader.search(vector,store.MODEL,k=10,block_rows=size)
            seconds=perf_counter()-start
            if expected:
                require(any(h.key==expected and abs(h.score-1)<1e-10 for h in hits),"Self-match failed")
            start=perf_counter()
            loc=reader.location(hits[0].key)
            require(loc is not None,"Missing winner vector location")
            lookup=perf_counter()-start
            start=perf_counter()
            results=reader.expand(hits)
            geo=reader.geography(results[0][1])
            require(geo["source_page"]["scope"]==geo["chunk"]["scope"],"Geographic provenance disagrees")
            materialize=perf_counter()-start
            runs.append(dict(probe=q,block_rows=size,scanned=n,seconds=seconds,
                             vector_location_seconds=lookup,materialize_seconds=materialize,
                             evidence=len(results),top_keys=[h.key for h in hits],top_scores=[h.score for h in hits],
                             memory_before_bytes=available_before,memory_after_bytes=windows_memory(),
                             peak_bytes_so_far=peak_bytes(),self_match=expected))
            return hits

        for label, clause in (("reused","is not null"),("new","is null")):
            key,=reader.db.execute(f"select key from inputs where pilot_shard {clause} order by key limit 1").fetchone()
            measure(label+"/self",reader.vector(key),4096,expected=key)
        signatures={}
        for size in (4096,8192,16384):
            for name,query in sorted(queries.items()):
                hits=measure(name,query,size)
                require(signatures.setdefault(name,hits)==hits,"Exact ranking changed with block size")
        repeated=reader.db.execute("select key,occurrences from inputs where occurrences>1 order by occurrences desc,key limit 1").fetchone()
        examples=reader.chunks_for(repeated[0],limit=2)
        require(len(examples)==2 and examples[0]["chunk_id"]!=examples[1]["chunk_id"],"Lost separate occurrences")
        one=reader.expand([store.Hit(repeated[0],1)],limit=10)
        require(len(one)==1,"Duplicate input consumed more than one default evidence slot")
    latency=[r["seconds"] for r in runs[1:]]
    result=dict(initialization_seconds=setup,first_access_seconds=runs[0]["seconds"],true_cold_cache=False,
                warm_median_seconds=float(np.median(latency)),warm_observed_max_seconds=max(latency),
                vectors_scanned=sum(r["scanned"] for r in runs),runs=runs,
                available_before_bytes=before,available_after_bytes=windows_memory(),process_peak_bytes=peak_bytes(),
                per_block={str(n):dict(median_seconds=float(np.median([r["seconds"] for r in runs
                            if r["block_rows"]==n and r["self_match"] is None])))
                           for n in (4096,8192,16384)},
                repeated_input_occurrences=repeated[1],receipt_sha256=digest(OUT/"completion.json"))
    save_json(path,result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command",choices=("audit","benchmark","verify","lookup-probe"))
    args=parser.parse_args()
    if args.command=="audit":
        result=audit()
    elif args.command=="benchmark":
        result=benchmark()
    elif args.command=="lookup-probe":
        result=lookup_probe()
    else:
        with store.Store() as reader:
            result={"accounting":reader.seal["accounting"],"storage_bytes":reader.seal["storage_bytes"],
                    "completion_sha256":digest(OUT/"completion.json")}
    print(json.dumps(result,indent=2))


def lookup_probe():
    path=OUT/"lookup_probe.json"
    if path.exists():
        return read(path)
    benchmark_file=OUT/"benchmark.json"
    probes=[]
    with store.Store() as reader:
        for row in read(benchmark_file)["runs"]:
            key=row["top_keys"][0]
            identity,=reader.db.execute("select chunk_id from chunks where input_key=? order by chunk_id limit 1",
                                        [key]).fetchone()
            start=perf_counter()
            chunk=reader.chunk(identity)
            lookup=perf_counter()-start
            start=perf_counter()
            reader.geography(chunk)
            geography=perf_counter()-start
            probes.append(dict(probe=row["probe"],block_rows=row["block_rows"],
                               metadata_seconds=lookup,geography_seconds=geography))
    summary=dict(observations=probes,benchmark_sha256=digest(benchmark_file),
                 median_metadata_seconds=float(np.median([r["metadata_seconds"] for r in probes])),
                 median_geography_seconds=float(np.median([r["geography_seconds"] for r in probes])))
    save_json(path,summary)
    return summary


if __name__=="__main__":
    main()
