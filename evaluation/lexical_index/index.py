"""Resumable, contentless FTS5 index over the sealed full chunk corpus."""

from contextlib import closing
from hashlib import sha256
import os
from pathlib import Path
import shutil
import sqlite3
from time import perf_counter

import pyarrow.parquet as pq

from evaluation.chunking_pilot.core import canonical
from evaluation.chunking_readiness.embedding_r3.ranking import terms
from evaluation.corpus_full.__main__ import peak_bytes, windows_memory
from evaluation.corpus_pilot.source import save_json
from evaluation.exact_retrieval import store as exact

BASE = Path(__file__).resolve().parent
OUT = BASE/"artifacts_v1"
STAGING = BASE/"staging_v1"
ACCEPTED = "2fd29090a0ed5cfe8db8171959359c8019f6fae6c31df95668e2f2a069957238"
GIB = 1024**3
MAX_ROWS_PER_PARTITION = 20_000
WEIGHTS = (1.0,1.0,1.0,1.0)
CONTRACT = dict(version="travelmind.lexical/1", tokenizer="unicode61 remove_diacritics 0 categories 'L* N* M*'",
                application="NFKC then Unicode casefold and pilot letter/number terms with continuing marks",
                bm25_weights=list(WEIGHTS), score="native FTS5 BM25 ascending; tie by chunk_id ascending",
                fields=["title","section","entity","body"], contentless=True,
                rowid="(partition + 1) * 1000000 + serialized row position + 1")
SCHEMA = """
create table build(pin text primary key);
create table occurrence(rowid integer primary key, chunk_id text not null unique, input_key text not null,
  parent_id text not null, page_id text not null, revision text not null, part integer not null,
  row_group integer not null, row_offset integer not null, text_sha256 text not null);
create index on_input on occurrence(input_key,chunk_id);
create index on_page on occurrence(page_id,chunk_id);
create table completed(part integer primary key, count integer not null, mapping_sha256 text not null);
"""
require, read, digest = exact.require,exact.read,exact.digest


def normalized(text):
    return " ".join(terms(text or ""))


def fields(chunk):
    article = chunk["article"]
    title = normalized(article["title"])
    entity = normalized(chunk["listing_name"])
    body = normalized(chunk["chunk_text"])
    section = []
    seen = {"",title,entity,body,"introduction","see","do","buy","eat","drink","sleep",
            "get in","get around","get out","understand","connect","cope"}
    for item in article["section_path"].split(" > "):
        value = normalized(item)
        if value not in seen:
            section.append(value)
            seen.add(value)
    # Keep a label once when it is exactly duplicated by a different column.
    return (title if title!=body else ""," ".join(section),
            entity if entity not in (title,body) else "",body)


def capability(db):
    db.execute("create virtual table temp.fts_probe using fts5(term, content='')")
    db.execute("drop table temp.fts_probe")
    return sqlite3.sqlite_version


def resource(path):
    require(windows_memory()>=GIB and shutil.disk_usage(path).free>=5*GIB,
            "Lexical build needs at least 1 GiB available RAM and 5 GiB free disk")


def checksum(rows):
    result=sha256()
    for row in rows:
        result.update(canonical(tuple(row))+b"\n")
    return result.hexdigest()


def initialize(db,pin):
    db.executescript(SCHEMA)
    # The quoted constant is the versioned tokenizer configuration, not user text.
    tokenizer = CONTRACT["tokenizer"].replace("'","''")
    db.execute(f"create virtual table search using fts5(title,section,entity,body,content='', tokenize='{tokenizer}')")
    db.execute("insert into build values(?)",[pin])
    db.commit()


def insert_partition(db, part, inputs, limit=MAX_ROWS_PER_PARTITION):
    """Failure before commit leaves no mappings, postings or completion marker."""
    start=(part+1)*1000000
    count=0
    result=sha256()
    require(db.execute("select 1 from completed where part=?",[part]).fetchone() is None,"Partition already loaded")
    with db:
        for locator, search in inputs:
            count+=1
            require(count<=limit,"Partition exceeded the bounded SQLite transaction")
            row=(start+count,*locator,sha256(canonical(search)).hexdigest())
            db.execute("insert into occurrence values(?,?,?,?,?,?,?,?,?,?)",row)
            db.execute("insert into search(rowid,title,section,entity,body) values(?,?,?,?,?)",(row[0],*search))
            result.update(canonical(row)+b"\n")
        db.execute("insert into completed values(?,?,?)",[part,count,result.hexdigest()])


def check_partition(db,part):
    receipt=db.execute("select count,mapping_sha256 from completed where part=?",[part]).fetchone()
    require(receipt is not None,"Missing partition checkpoint")
    lower=(part+1)*1000000
    rows=db.execute("select * from occurrence where rowid between ? and ? order by rowid",
                    [lower+1,lower+receipt[0]])
    require(checksum(rows)==receipt[1],"Partition mapping checksum differs")
    return receipt[0]


def source_rows(reader,part,inventory_pin):
    folder=reader.chunk_root/f"partition-{part:04d}"
    emitted=set()
    for batch in pq.ParquetFile(folder/"outcomes.parquet").iter_batches(batch_size=1024,columns=["id","status"],
                                                                     use_threads=False):
        emitted.update(r["id"] for r in batch.to_pylist() if r["status"]=="emitted")
    parquet=pq.ParquetFile(folder/"chunks.parquet")
    require(parquet.metadata.num_rows<=MAX_ROWS_PER_PARTITION,"Published partition exceeds row bound")
    accounted=set()
    revisions={}
    for group in range(parquet.num_row_groups):
        batch=parquet.read_row_group(group,columns=["chunk_id","parent_occurrence_id","article","listing_name","chunk_text",
                  "embedding_input_sha256","geography.evidence_ref"],use_threads=False)
        for offset,chunk in enumerate(batch.to_pylist()):
            c,parent,a=chunk["chunk_id"],chunk["parent_occurrence_id"],chunk["article"]
            source=reader.db.execute("select input_key,parent_id,part,row_group,row_offset from chunks where chunk_id=?",
                                     [c]).fetchone()
            key=sha256(canonical([exact.MODEL,"document",chunk["embedding_input_sha256"].hex()])).hexdigest()
            require(source is not None and tuple(source)==(key,parent,part,group,offset) and parent in emitted,
                    "Unapproved occurrence or chunk identity mapping")
            page=a["page_id"]
            if page not in revisions:
                row=reader.inventory.execute("select p.revision from pages p join context c using(id) where id=?",
                                             [page]).fetchone()
                require(row is not None,"Missing geographic context")
                revisions[page]=row[0]
            require(revisions[page]==a["revision"] and
                    chunk["geography"]["evidence_ref"]==f"sqlite:sha256:{inventory_pin}:context:{page}",
                    "Source revision or geography differs")
            accounted.add(parent)
            yield (c,key,parent,page,a["revision"],part,group,offset),fields(chunk)
    require(accounted==emitted,"Emitted parents differ from indexed parents")


def validate(db, expected, *, reader=None, inventory_pin=None):
    partitions=db.execute("select part from completed order by part").fetchall()
    require([r[0] for r in partitions]==list(expected),"Partition checkpoint set differs")
    total=sum(check_partition(db,part) for part in expected)
    require(db.execute("select count(*) from occurrence").fetchone()[0]==total and
            db.execute("select count(*) from search").fetchone()[0]==total and
            not db.execute("select rowid from occurrence except select rowid from search limit 1").fetchone(),
            "FTS and occurrence row IDs differ")
    require(db.execute("pragma quick_check").fetchone()[0]=="ok","SQLite storage integrity failed")
    db.execute("insert into search(search) values('integrity-check')")
    db.commit()
    if reader is not None:
        for part in expected:
            lower=(part+1)*1000000
            actual=db.execute("select * from occurrence where rowid between ? and ? order by rowid",
                              [lower+1,lower+MAX_ROWS_PER_PARTITION])
            for n,(row,(locator,search)) in enumerate(zip(actual,source_rows(reader,part,inventory_pin),strict=True),1):
                require(tuple(row)==(lower+n,*locator,sha256(canonical(search)).hexdigest()),
                        "Indexed text reconstruction or provenance differs")
    return dict(rows=total,parents=db.execute("select count(distinct parent_id) from occurrence").fetchone()[0],
                partitions=len(partitions),fts_integrity="passed",reconstructed=reader is not None)


def build():
    if OUT.exists():
        return verify()
    started=perf_counter()
    resource(BASE)
    require(digest(exact.OUT/"completion.json")==ACCEPTED,"Accepted exact completion differs")
    with exact.Store() as reader, closing(sqlite3.connect(":memory:")) as fts:
        full=read(reader.chunk_root/"source_fingerprints.json")
        progress=read(reader.chunk_root/"progress.json")
        require(progress["status"]=="validated" and reader.seal["chunk_mappings"]==664983
                and reader.seal["unique_vectors"]==661712 and reader.seal["model"]==exact.MODEL,
                "Full source scope differs")
        from evaluation.batch_embedding import planner
        # Verify the accepted chunk and preservation receipts. No vector arrays are read.
        _,closeout_pins=planner.verify_inputs()
        manifest=dict(contract=CONTRACT,source_receipt=ACCEPTED,sqlite=capability(fts),
                      source_snapshot=full["snapshot"],inventory_pin=full["inventory"],partitions=progress["completed"],
                      chunk_run_sha256=digest(reader.chunk_root/"run.json"),closeout_pins=closeout_pins,
                      builder_sha256=digest(Path(__file__)),target=str(OUT.resolve()))
        pin=sha256(canonical(manifest)).hexdigest()
        # The lock stays outside staging so a completed directory can be published on Windows.
        from evaluation.chunking_readiness.embedding_r3.storage import execution_lock
        with execution_lock(BASE/".build-lock.sqlite"):
            if OUT.exists():
                return verify()
            STAGING.mkdir(exist_ok=True)
            config=STAGING/"manifest.json"
            if config.exists():
                require(read(config)==manifest,"Staged build manifest differs")
            else:
                save_json(config,manifest)
            file=STAGING/"lexical.sqlite"
            with closing(sqlite3.connect(file)) as db:
                db.executescript("pragma synchronous=FULL; pragma temp_store=FILE; pragma cache_size=-32768;")
                if not db.execute("select 1 from sqlite_master where name='build'").fetchone():
                    initialize(db,pin)
                require(db.execute("select pin from build").fetchall()==[(pin,)],"Wrong stage database pin")
                # Recover SQLite's own journal, then reject corrupt committed partitions.
                require(db.execute("pragma quick_check").fetchone()[0]=="ok","Corrupt staged SQLite database")
                finished={row[0] for row in db.execute("select part from completed")}
                require(finished<=set(range(64)),"Unexpected staged partition")
                for part in sorted(finished):
                    check_partition(db,part)
                for part in range(64):
                    resource(BASE)
                    if part not in finished:
                        insert_partition(db,part,source_rows(reader,part,full["inventory"]))
                checks=validate(db,range(64),reader=reader,inventory_pin=full["inventory"])
                require((checks["rows"],checks["parents"])==(664983,643669),"Published lexical row counts differ")
                checkpoints=[dict(part=r[0],count=r[1],mapping_sha256=r[2]) for r in db.execute(
                    "select * from completed order by part")]
            receipt=dict(status="complete",manifest_sha256=digest(config),database_sha256=digest(file),
                         database_bytes=file.stat().st_size,validation=checks,checkpoints=checkpoints,
                         elapsed_seconds=perf_counter()-started,peak_process_bytes=peak_bytes(),
                         ram_at_finish_bytes=windows_memory(),disk_at_finish_bytes=shutil.disk_usage(BASE).free,
                         resumed_partitions=len(finished))
            save_json(STAGING/"completion.json",receipt)
            os.rename(STAGING,OUT)
        return receipt


def verify():
    receipt=read(OUT/"completion.json")
    require(receipt["status"]=="complete" and receipt["manifest_sha256"]==digest(OUT/"manifest.json")
            and receipt["database_sha256"]==digest(OUT/"lexical.sqlite")
            and read(OUT/"manifest.json")["source_receipt"]==digest(exact.OUT/"completion.json"),
            "Lexical publication checksum differs")
    return receipt
