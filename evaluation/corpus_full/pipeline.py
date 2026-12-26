"""Bounded partition preparation with atomic, fingerprinted checkpoints."""
from contextlib import ExitStack, closing
from functools import lru_cache
import json
import os
from pathlib import Path
import sqlite3
import tempfile

import duckdb
import mwparserfromhell
import pyarrow as pa
import pyarrow.parquet as pq

from evaluation.corpus_pilot import build, eligibility, geographic_context, geography, prepare
from evaluation.corpus_pilot.source import BASE, DATA, OUT, digest, save_json
from evaluation.wikivoyage_audit import source_audit

from . import inventory


VERSION = "wikivoyage-corpus-infra-1"
BOUNDARIES = DATA/"osm/natural_earth_10m_countries.geojson"
SCHEMAS = {
    "documents.parquet":build.SCHEMA,
    "decisions.parquet":pa.schema([("id",pa.string()),("eligibility",pa.string()),("decision_json",pa.string())]),
    "pages.parquet":pa.schema([("page_id",pa.string()),("revision",pa.string()),("documents",pa.int64())]),
}


def read_json(path):
    return json.loads(path.read_bytes())


def verify_files(folder, fingerprints):
    for name,expected in fingerprints.items():
        path = folder/name
        if not path.is_file() or digest(path)!=expected:
            raise ValueError(f"Invalid checkpoint artifact: {path}")


def fingerprints():
    files = [build.CAT, build.LIST, build.GEO, BOUNDARIES, Path(__file__),Path(inventory.__file__),
             *[Path(module.__file__) for module in (build,eligibility,geographic_context,geography,prepare,source_audit)],
             Path(geographic_context.country_hits.__code__.co_filename)]
    return {p.name:digest(p) for p in files} | {"mwparserfromhell":mwparserfromhell.__version__,
                                                "pyarrow":pa.__version__,"duckdb":duckdb.__version__}


def cached_pages(path):
    for batch in pq.ParquetFile(path).iter_batches(batch_size=8):
        yield from batch.to_pylist()


def listing_matches(sqlite, *, bounded, scratch):
    # Scan frozen inputs once, then retrieve exact matches for one page at a time.
    with duckdb.connect(config={"threads":2,"memory_limit":"384MB","temp_directory":str(scratch)}) as db:
        cursor = db.execute("""select l.article_id,l.listing_type,l.name,l.description_raw,l.latitude_raw,l.longitude_raw,
            l.wikidata,l.listing_id,c.poi_id,l.description_clean from read_parquet(?) l
            left join read_parquet(?) c on c.wv_source_id=l.listing_id and c.article_id=l.article_id
                                      and c.listing_type=l.listing_type"""
            + (" where list_contains(?,l.article_id)" if bounded else ""),
            [str(build.LIST),str(build.CAT)]+([[r[0] for r in sqlite.execute("select id from pages")]] if bounded else []))
        while rows := cursor.fetchmany(4096):
            sqlite.executemany("insert into listing_matches values (?,?,?)",[
                (row[0],json.dumps([v or "" for v in row[:7]]),json.dumps(row[7:])) for row in rows
            ])


def make_inventory(run, config):
    target = run/"inventory"
    if target.exists():
        checkpoint = read_json(target/"checkpoint.json")
        if checkpoint["version"]!=VERSION or checkpoint["config"]!=config or checkpoint["status"]!="complete":
            raise ValueError("Inventory checkpoint differs")
        verify_files(target,checkpoint["outputs"])
        return
    with tempfile.TemporaryDirectory(dir=run) as tmp:
        stage=Path(tmp)/"inventory"
        stage.mkdir()
        source = Path(config["source"])
        if config["kind"]=="cached_pilot":
            pages = cached_pages(source)
            holdout = set(read_json(OUT/"sample.json")["holdout"])
        else:
            pages = inventory.xml_pages(source,config["snapshot"],config["limit"])
            holdout = set()
        with closing(sqlite3.connect(stage/"source.sqlite")) as db, duckdb.connect() as sql:
            index = geography.names_index(sql.execute("""select geonameid,name,alternatenames,asciiname,country_code,
                        admin1_code,latitude,longitude from read_parquet(?)""",[str(build.GEO)]).fetchall())
            db.executescript(inventory.SCHEMA)
            inventory.populate(db,pages,config["partitions"],index,read_json(BOUNDARIES)["features"],holdout,config["snapshot"])
            listing_matches(db,bounded=config["kind"]!="full_xml",scratch=Path(tmp)/"duckdb-spill")
            count = db.execute("select count(*) from pages").fetchone()[0]
            db.commit()
        save_json(stage/"checkpoint.json",dict(status="complete",version=VERSION,config=config,pages=count,
                                                outputs={"source.sqlite":digest(stage/"source.sqlite")}))
        os.rename(stage,target)


def validate_partition(folder, config_id, inventory_hash, bucket):
    checkpoint = read_json(folder/"checkpoint.json")
    expected = (VERSION,"complete",config_id,inventory_hash,bucket)
    actual = tuple(checkpoint[k] for k in ("version","status","config_sha256","inventory_sha256","partition"))
    if expected!=actual or set(checkpoint["outputs"])!=SCHEMAS.keys() or set(checkpoint["rows"])!=SCHEMAS.keys():
        raise ValueError(f"Partition checkpoint differs: {bucket}")
    verify_files(folder,checkpoint["outputs"])
    for name,schema in SCHEMAS.items():
        parquet = pq.ParquetFile(folder/name)
        if parquet.schema_arrow!=schema or parquet.metadata.num_rows!=checkpoint["rows"][name]:
            raise ValueError(f"Partition schema or row count differs: {bucket}/{name}")
    return checkpoint


def prepare_page(page, context, matches, index):
    if page["redirect"] or page["namespace"]!="0":
        return [],[]
    # The accepted builder requires a legacy-shaped section alignment. Reconstruct the raw
    # alignment from this authoritative revision. Legacy cleaned text is evaluation-only.
    raw_alignment = [(path,raw,None) for _,_,path,raw in source_audit.sections(page["body"])]
    holdout = {page["page_id"]} if context["holdout"] else set()
    docs,_,_ = build.build_rows([page],holdout,{page["page_id"]:raw_alignment},matches,index)
    decisions=[]
    for doc in docs:
        if doc["text"]:
            doc["exact_group"],doc["near_group"] = prepare.fingerprints(doc["text"])
        decision = eligibility.decide(dict.fromkeys(build.SCHEMA.names)|doc,context)
        decisions.append(dict(id=doc["id"],eligibility=decision["eligibility"],
                              decision_json=json.dumps(decision,ensure_ascii=False,sort_keys=True)))
    build.validate(docs)
    return docs,decisions


def partition_output(run, bucket, config_id, inventory_hash, db, index):
    target = run/f"partition-{bucket:04d}"
    if target.exists():
        validate_partition(target,config_id,inventory_hash,bucket)
        return False
    with tempfile.TemporaryDirectory(dir=run) as tmp:
        stage=Path(tmp)/"partition"
        stage.mkdir()
        counts=dict.fromkeys(SCHEMAS,0)
        with ExitStack() as stack:
            writers={name:stack.enter_context(pq.ParquetWriter(stage/name,schema,compression="zstd"))
                     for name,schema in SCHEMAS.items()}
            def write(name, records):
                if records:
                    writers[name].write_table(pa.Table.from_pylist(records,schema=SCHEMAS[name]))
                    counts[name]+=len(records)
            receipts=[]
            for key, payload, geo in db.execute("""select p.id,p.payload,c.payload from pages p
                    left join context c on p.id=c.id where p.bucket=? order by p.id""",(bucket,)):
                page=json.loads(payload)
                matches={}
                for signature,hit in db.execute("select signature,hit from listing_matches where page_id=?",(key,)):
                    matches.setdefault(tuple(json.loads(signature)),[]).append(json.loads(hit))
                docs,decisions=prepare_page(page,json.loads(geo) if geo else None,matches,index)
                write("documents.parquet",docs)
                write("decisions.parquet",decisions)
                receipts.append(dict(page_id=key,revision=page["revision"],documents=len(docs)))
                if len(receipts)>=256:
                    write("pages.parquet",receipts)
                    receipts.clear()
            write("pages.parquet",receipts)
        save_json(stage/"checkpoint.json",dict(version=VERSION,status="complete",partition=bucket,
            config_sha256=config_id,inventory_sha256=inventory_hash,rows=counts,
            outputs={name:digest(stage/name) for name in SCHEMAS}))
        validate_partition(stage,config_id,inventory_hash,bucket)
        os.rename(stage,target)
    return True


def validate_global(run, config):
    config_id=digest(run/"run.json")
    inv=read_json(run/"inventory/checkpoint.json")
    if inv["version"]!=VERSION or inv["status"]!="complete" or inv["config"]!=config:
        raise ValueError("Inventory checkpoint mismatch")
    verify_files(run/"inventory",inv["outputs"])
    fingerprints_by_partition={}
    if {p.name for p in run.glob("partition-*")}!={f"partition-{n:04d}" for n in range(config["partitions"])}:
        raise ValueError("Expected partition coverage is incomplete or unexpected")
    with closing(sqlite3.connect(run/"inventory/source.sqlite")) as source:
        @lru_cache(maxsize=8)
        def source_record(key):
            row = source.execute("""select p.payload,c.payload from pages p join context c on p.id=c.id
                                  where p.id=?""",(key,)).fetchone()
            if row is None:
                raise ValueError(f"No inventory page or context: {key}")
            return tuple(map(json.loads,row))

        def records(path):
            for batch in pq.ParquetFile(path).iter_batches(batch_size=128):
                yield from batch.to_pylist()

        for bucket in range(config["partitions"]):
            path=run/f"partition-{bucket:04d}"
            validate_partition(path,config_id,inv["outputs"]["source.sqlite"],bucket)
            fingerprints_by_partition[path.name]=digest(path/"checkpoint.json")
            expected=source.execute("select id,revision from pages where bucket=? order by id",(bucket,))
            receipts=pq.ParquetFile(path/"pages.parquet")
            actual=((r["page_id"],r["revision"]) for batch in receipts.iter_batches() for r in batch.to_pylist())
            if any(found!=wanted for found,wanted in zip(actual,expected,strict=True)):
                raise ValueError(f"Page coverage or revision differs: {bucket}")
            for doc,decision in zip(records(path/"documents.parquet"),records(path/"decisions.parquet"),strict=True):
                page,context = source_record(doc["page_id"])
                if page["redirect"] or inventory.partition(doc["page_id"],config["partitions"])!=bucket or \
                   any(doc[k]!=page[k] for k in ("page_id","title","revision","timestamp","site","language","snapshot","license","attribution")) or \
                   doc["source_url"]!=page["url"] or not doc["raw_sha256"]:
                    raise ValueError(f"Document source provenance differs: {doc['id']}")
                verified=eligibility.decide(doc,context)
                if verified!=json.loads(decision["decision_json"]) or decision["id"]!=doc["id"] or \
                   verified["eligibility"]!=decision["eligibility"]:
                    raise ValueError(f"Eligibility or geographic context differs: {doc['id']}")
    with tempfile.TemporaryDirectory(dir=run) as scratch, duckdb.connect(config={
        "threads":2,"memory_limit":"384MB","temp_directory":scratch,"preserve_insertion_order":"false"
    }) as db:
        for name in ("documents","decisions","pages"):
            db.read_parquet(str(run/"partition-*"/(name+".parquet"))).create_view(name)
        db.read_parquet(str(build.CAT)).create_view("catalog")
        checks = {
            "duplicate_occurrences":"select count(*)-count(distinct id) from documents",
            "duplicate_decisions":"select count(*)-count(distinct id) from decisions",
            "document_decision_parity":"""select count(*) from documents full join decisions using(id)
                where documents.id is null or decisions.id is null""",
            "page_provenance":"""select count(*) from documents d left join pages p using(page_id,revision)
                where p.page_id is null or d.snapshot is distinct from ? or d.source_url is null""",
            "page_receipt_counts":"""select count(*) from pages p left join (select page_id,count(*) n from documents group by 1) d
                using(page_id) where coalesce(n,0)<>p.documents""",
            "catalog_links":"""select count(*) from documents d left join catalog c
                on d.catalog_id=c.poi_id and d.listing_id=c.wv_source_id and d.page_id=c.article_id
                where d.catalog_id is not null and c.poi_id is null""",
            "eligibility_integrity":"""select count(*) from documents d join decisions v using(id)
                where v.eligibility not in ('index_eligible','metadata_only','quarantine','excluded')
                   or (d.status in ('quarantine','excluded') and v.eligibility<>d.status)
                   or (v.eligibility='index_eligible' and (d.status<>'ready' or length(trim(d.text))=0))
                   or json_extract_string(v.decision_json,'$.geography.direct_geonameid') is distinct from d.geonameid
                   or json_extract_string(v.decision_json,'$.geography.scope') is distinct from d.scope""",
        }
        for name,query in checks.items():
            errors=db.execute(query,[config["snapshot"]] if name=="page_provenance" else []).fetchone()[0]
            if errors:
                raise ValueError(f"Global check {name} failed: {errors}")
        duplicates=db.execute("""select count(*),coalesce(sum(n),0),count(*) filter(where partitions>1)
            from (select exact_group,count(*) n,count(distinct filename) partitions
            from read_parquet(?,filename=true) where exact_group is not null group by 1 having count(*)>1)""",
            [str(run/"partition-*/documents.parquet")]).fetchone()
        statuses=dict(db.execute("select eligibility,count(*) from decisions group by 1 order by 1").fetchall())
        linked=db.execute("select count(catalog_id) from documents").fetchone()[0]
    return dict(version=VERSION,status="validated",scope=config["kind"],limit=config["limit"],pages=inv["pages"],
                eligibility=statuses,catalog_links=linked,configured_partitions=config["partitions"],
                exact_duplicate_groups=duplicates[0],exact_duplicate_rows=duplicates[1],
                cross_partition_duplicate_groups=duplicates[2],checks=list(checks),
                inventory_sha256=inv["outputs"]["source.sqlite"],partitions=fingerprints_by_partition)


def execute(run, config, *, stop_after=None):
    run.mkdir(parents=True,exist_ok=True)
    config_path=run/"run.json"
    if config_path.exists():
        if read_json(config_path)!=config:
            raise ValueError("Run inputs differ from the checkpoint")
    else:
        if any(run.iterdir()):
            raise ValueError("Use an empty output directory")
        save_json(config_path,config)
    make_inventory(run,config)
    upstream=read_json(run/"inventory/checkpoint.json")["outputs"]["source.sqlite"]
    identity=digest(config_path)
    produced=0
    with closing(sqlite3.connect(run/"inventory/source.sqlite")) as source, duckdb.connect() as sql:
        index=geography.names_index(sql.execute("""select geonameid,name,alternatenames,asciiname,country_code,
                        admin1_code,latitude,longitude from read_parquet(?)""",[str(build.GEO)]).fetchall())
        for bucket in range(config["partitions"]):
            produced+=partition_output(run,bucket,identity,upstream,source,index)
            if stop_after is not None and produced>=stop_after:
                return None
    result=validate_global(run,config)
    save_json(run/"validated_manifest.json",result)
    return result

