"""Read-only closeout checks. JSON outputs are committed one phase at a time."""
import argparse
from collections import Counter, defaultdict
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from time import perf_counter

import duckdb
import pyarrow.parquet as pq

from evaluation.corpus_full import pipeline
from evaluation.corpus_pilot.source import BASE, ROOT, digest, save_json
from evaluation.wikivoyage_audit.source_audit import sections

OUT = ROOT/"evaluation/corpus_closeout"
R2 = BASE/"r2/results/page_context.json"
PIN = BASE/"baseline.json"


def read(path):
    return json.loads(path.read_bytes())


def require(ok,message):
    if not ok:
        raise ValueError(message)


def connect(run):
    return sqlite3.connect((run/"inventory/source.sqlite").as_uri()+"?mode=ro&immutable=1",uri=True)


def integrity(run, manifest, config):
    actual = digest(Path(config["source"]))
    require(actual==config["source_sha256"]==config["snapshot"],"Source fingerprint differs")
    require(config["inputs"]==pipeline.fingerprints(),"Pinned pipeline inputs differ")
    require((manifest["status"],manifest["scope"],manifest["limit"],manifest["configured_partitions"])==
            ("validated","full_xml",None,64) and config["kind"]=="full_xml" and config["partitions"]==64,
            "Unexpected run scope")
    inv=read(run/"inventory/checkpoint.json")
    require(inv["config"]==config and inv["status"]=="complete" and inv["pages"]==manifest["pages"]
            and inv["version"]==manifest["version"] and inv["outputs"]=={"source.sqlite":manifest["inventory_sha256"]},
            "Inventory checkpoint differs")
    pipeline.verify_files(run/"inventory",inv["outputs"])
    names={f"partition-{n:04d}" for n in range(64)}
    require({p.name for p in run.glob("partition-*")}==set(manifest["partitions"])==names,"Partition coverage differs")
    rows=Counter()
    config_sha=digest(run/"run.json")
    for i in range(64):
        part=run/f"partition-{i:04d}"
        require(digest(part/"checkpoint.json")==manifest["partitions"][part.name],f"{part.name} checkpoint digest differs")
        rows.update(pipeline.validate_partition(part,config_sha,manifest["inventory_sha256"],i)["rows"])
    require(rows["pages.parquet"]==manifest["pages"] and
            rows["documents.parquet"]==rows["decisions.parquet"]==sum(manifest["eligibility"].values()),
            "Checkpoint totals differ")
    return dict(partitions=64,partition_output_files=192,rows=dict(rows),source_sha256=actual,run_sha256=config_sha,
                inventory_sha256=manifest["inventory_sha256"],pinned_inputs_verified=len(config["inputs"]),
                prior_validation_checks=manifest["checks"])


def rows(db,query):
    cur=db.execute(query)
    keys=[c[0] for c in cur.description]
    return [dict(zip(keys,row)) for row in cur.fetchall()]


def geography(sqlite, db):
    db.execute("""create table geo(page_id varchar, scope varchar, direct varchar, parent varchar,
                            country varchar, points varchar)""")
    counts=Counter()
    by_scope=defaultdict(Counter)
    edges=Counter()
    redirect_edges=Counter()
    pilot=read(R2)
    pilot_full=Counter()
    transitions=defaultdict(Counter)
    pilot_pages=[]
    batch=[]
    for key,payload in sqlite.execute("select id,payload from context order by id"):
        g=json.loads(payload)
        fields=dict(pages=1,direct=bool(g["direct_geonameid"]),country=bool(g["country_context_code"]),
                    point=bool(g["point_country_codes"]),district_parent=bool(g["district_parent_settlement"]),
                    conflict=bool(g["country_conflict"]),ambiguous_direct=g["direct_disposition"]=="ambiguous",
                    ambiguous_country=g["country_context_disposition"]=="ambiguous",
                    parents=bool(g["parent_page_relationships"]))
        counts.update(fields)
        by_scope[g["scope"]].update(fields)
        counts["country:"+g["country_context_disposition"]]+=1
        counts["direct:"+g["direct_disposition"]]+=1
        edges.update(e["disposition"] for e in g["parent_page_relationships"])
        if key in pilot:
            pilot_full.update(fields)
            pilot_full.update("edge:"+e["disposition"] for e in g["parent_page_relationships"])
            for k in ("direct_geonameid","district_parent_settlement","country_context_code","country_context_disposition"):
                if pilot[key][k]!=g[k]:
                    transitions[k][f"{pilot[key][k]} -> {g[k]}"]+=1
            if pilot[key]["parent_page_relationships"]!=g["parent_page_relationships"]:
                pilot_pages.append(g["title"])
        batch.append((key,g["scope"],g["direct_geonameid"],(g["district_parent_settlement"] or {}).get("geonameid"),
                     g["country_context_code"],",".join(g["point_country_codes"])))
        if len(batch)>=2000:
            db.executemany("insert into geo values (?,?,?,?,?,?)",batch)
            batch.clear()
    if batch:
        db.executemany("insert into geo values (?,?,?,?,?,?)",batch)
    for payload, in sqlite.execute("select payload from relationships"):
        redirect_edges.update(e["disposition"] for e in json.loads(payload)["redirects"])
    return dict(totals=counts,by_scope=by_scope,parent_edges=edges,redirect_edges=redirect_edges,
                r2_same_pages_in_full=pilot_full,r2_context_changes=transitions,r2_pages_with_changed_parents=pilot_pages)


def profile(run, db, sqlite):
    for name in ("documents","decisions","pages"):
        db.read_parquet(str(run/"partition-*"/(name+".parquet"))).create_view(name)
    coverage=rows(db,"select count(*) pages,countif(documents>0) producing,countif(documents=0) zero,sum(documents) occurrences from pages")[0]
    namespaces=rows(sqlite,"""select namespace,count(*) pages,sum(json_extract(payload,'$.redirect') is not null) redirects,
        sum(json_extract(payload,'$.redirect') is null) nonredirect from pages group by 1 order by cast(namespace as integer)""")
    # Only projected inventory metadata enters DuckDB. Original bodies stay in SQLite.
    db.execute("create table page_types(id varchar,namespace varchar,redirect boolean,scope varchar,links bigint)")
    projection=sqlite.execute("""select p.id,p.namespace,json_extract(p.payload,'$.redirect') is not null,
       json_extract(c.payload,'$.scope'), (select count(*) from listing_matches m where m.page_id=p.id)
       from pages p left join context c on p.id=c.id""")
    while batch:=projection.fetchmany(2000):
        db.executemany("insert into page_types values (?,?,?,?,?)",batch)
    coverage["by_type"]=rows(db,"""select namespace,redirect,scope,count(*) pages,countif(documents>0) producing,
            countif(documents=0) zero,sum(documents) occurrences from pages join page_types on page_id=id
            group by all order by namespace,redirect,scope""")
    bad=rows(db,"""select count(*) invalid_noncontent_eligibles from documents d join decisions v using(id)
        left join page_types p on d.page_id=p.id where eligibility='index_eligible'
        and (p.id is null or p.namespace<>'0' or p.redirect or p.scope='disambiguation')""")[0]
    require(bad["invalid_noncontent_eligibles"]==0,"Non-content eligibility discrepancy")
    db.execute("""create table profile as select d.id,d.page_id,family,category,status,reason,eligibility,
        json_extract_string(decision_json,'$.reason') eligibility_reason,
        length(text) chars,octet_length(encode(text)) bytes,trim(text)='' blank,exact_group,
        catalog_id,listing_id from documents d join decisions v using(id)""")
    families=rows(db,"""select family,eligibility,count(*) n,countif(chars is null) null_text,countif(chars=0) empty,
        countif(blank and chars>0) whitespace_only,sum(chars) chars,sum(bytes) bytes,min(chars) min,
        approx_quantile(chars,[0.1,0.25,0.5,0.75,0.9,0.95,0.99]) percentiles,max(chars) max
        from profile group by all order by 1,2""")
    reasons=rows(db,"""select family,eligibility,eligibility_reason,count(*) n from profile
        where eligibility<>'index_eligible' group by all order by 1,2,n desc,3""")
    links=rows(db,"""select family,eligibility,count(catalog_id) links,count(distinct catalog_id) distinct_catalog,
        count(listing_id) listing_refs,countif(family='listing' and catalog_id is null) unlinked
        from profile group by all order by 1,2""")
    unlinked=rows(db,"""select case when category in ('go','marker','event') then 'extra_template_outside_legacy_crosswalk'
        when listing_id is not null then 'listing_reference_without_catalog_match'
        when p.links=0 then 'no_legacy_listing_rows_for_page'
        else 'no_unique_qualifying_signature_established' end reason,count(*) n
        from profile d join page_types p on d.page_id=p.id where d.family='listing' and d.catalog_id is null
        group by 1 order by 1""")
    geo=geography(sqlite,db)
    duplicates=rows(db,"""select count(*) as groups,sum(n) records,countif(pages>1) cross_page_groups,
        countif(contexts>1) different_geo_context_groups,sum(n) filter(where contexts>1) different_geo_context_records
        from (select exact_group,count(*) n,count(distinct p.page_id) pages,
              count(distinct (g.scope,g.direct,g.parent,g.country,g.points)) contexts
          from profile p join geo g using(page_id) where exact_group is not null
          group by 1 having count(*)>1)""")[0]
    catalog=rows(db,"select count(catalog_id) linked_occurrences,count(distinct catalog_id) unique_catalog_ids from profile")[0]
    return dict(coverage=coverage,namespaces=namespaces,noncontent=bad,families=families,reasons=reasons,links=links,
                catalog=catalog,unlinked_listings=unlinked,geography=geo,duplicates=duplicates)


SAMPLES = {
    "ordinary_narrative":"family='narrative' and eligibility='index_eligible' and not flagged",
    "listing":"family='listing' and eligibility='index_eligible'",
    "short_listing":"family='listing' and eligibility='index_eligible' and length(listing_description) between 3 and 35",
    "long_document":"eligibility='index_eligible' and length(text)>5000",
    "ambiguous_geography":"eligibility='index_eligible' and geo_disposition='ambiguous'",
    "freshness_sensitive":"eligibility='index_eligible' and flagged",
    "quarantine":"eligibility='quarantine'",
    "oversize_quarantine":"eligibility='quarantine' and reason='oversize_manual_review'",
}


def review(run, db, sqlite):
    db.read_parquet(str(run/"partition-*/documents.parquet")).create_view("documents",replace=True)
    db.read_parquet(str(run/"partition-*/decisions.parquet")).create_view("decisions",replace=True)
    result={}
    for label,predicate in SAMPLES.items():
        records=rows(db,f"""select * exclude(text,flagged,listing_description) from (
                select d.id,d.page_id,d.title,d.family,d.section,d.occurrence,d.section_path,d.source_url,d.revision,
                    d.license,d.raw_sha256,d.freshness,d.reason,d.geo_disposition,d.text,d.listing_description,
                    coalesce(len(d.freshness),0)>0 flagged,v.eligibility,
                    json_extract_string(v.decision_json,'$.reason') eligibility_reason,
                    len(d.text) prepared_length,left(d.text,500) prepared_excerpt
                from documents d join decisions v using(id)) where {predicate}
                order by sha256(id),id limit 3""")
        for r in records:
            body,=sqlite.execute("select json_extract(payload,'$.body') from pages where id=?",(r["page_id"],)).fetchone()
            _,_,_,raw=list(sections(body))[r["section"]]
            from hashlib import sha256
            require(sha256(raw.encode()).hexdigest()==r["raw_sha256"],f"Sample raw locator differs: {r['id']}")
            if r["occurrence"] is not None:
                import mwparserfromhell as mw
                from evaluation.corpus_pilot.prepare import KINDS
                templates=[t for t in mw.parse(raw).filter_templates() if str(t.name).strip().casefold() in KINDS]
                raw=str(templates[r["occurrence"]])
            r["source_excerpt"]=raw[:500]
            r["source_excerpt_truncated"]=len(raw)>500
        result[label]=records
    return result


def isolation():
    baseline=read(PIN)["sha256"]
    prior=read(BASE/"r3/prior_fingerprints.json")
    for directory in (BASE/"r3/results",ROOT/"evaluation/corpus_full/validation/pilot"):
        checkpoint_name="progress.json" if directory.name=="results" else "run.json"
        if checkpoint_name=="progress.json":
            for name,h in read(directory/checkpoint_name)["outputs"].items():
                prior[(directory/name).relative_to(ROOT).as_posix()]=h
        else:
            p=directory.parent/"progress.json"
            for name,h in read(p)["outputs"].items():
                prior[(directory/name).relative_to(ROOT).as_posix()]=h
    for name,h in (baseline | prior).items():
        require(digest(ROOT/name)==h,f"Protected file differs: {name}")
    return dict(protected=len(baseline),prior_artifacts=len(prior))


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run",type=Path,default=Path("C:/TravelMindBuilds/wikivoyage-pinned-v1"))
    parser.add_argument("phase",choices=["integrity","profile","review","isolation","all"],default="all",nargs="?")
    args=parser.parse_args()
    run=args.run.resolve()
    OUT.mkdir(exist_ok=True)
    manifest=read(run/"validated_manifest.json")
    config=read(run/"run.json")
    key=dict(run=str(run),manifest=digest(run/"validated_manifest.json"),config=digest(run/"run.json"),
             audit_script=digest(Path(__file__)))
    progress_path=OUT/"progress.json"
    progress=read(progress_path) if progress_path.exists() else dict(inputs=key,completed={})
    require(progress["inputs"]==key,"Audit checkpoint inputs differ")
    sequence=("integrity","profile","review","isolation")
    for phase in sequence if args.phase=="all" else (args.phase,):
        target=OUT/(phase+".json")
        if phase in progress["completed"]:
            require(digest(target)==progress["completed"][phase]["sha256"],"Audit output differs")
            continue
        if phase!="integrity":
            require("integrity" in progress["completed"],"Run integrity first")
        start=perf_counter()
        if phase=="integrity":
            result=integrity(run,manifest,config)
        elif phase=="isolation":
            result=isolation()
        else:
            with duckdb.connect(config={"threads":2,"memory_limit":"512MB","preserve_insertion_order":"false",
                                        "temp_directory":str(OUT/"spill")}) as db, closing(connect(run)) as sqlite:
                result=(profile if phase=="profile" else review)(run,db,sqlite)
            if phase=="profile":
                actual=Counter()
                for row in result["families"]:
                    actual[row["eligibility"]]+=row["n"]
                require(dict(actual)==manifest["eligibility"],"Profile disagrees with eligibility manifest")
                require(result["coverage"]["occurrences"]==sum(actual.values()) and
                        result["catalog"]["linked_occurrences"]==manifest["catalog_links"] and
                        result["duplicates"]["groups"]==manifest["exact_duplicate_groups"] and
                        result["duplicates"]["records"]==manifest["exact_duplicate_rows"],"Profile totals differ")
        save_json(target,result)
        progress["completed"][phase]=dict(sha256=digest(target),seconds=round(perf_counter()-start,2))
        progress["pending"]=[p for p in sequence if p not in progress["completed"]]
        save_json(progress_path,progress)
        print(phase,progress["completed"][phase]["seconds"],flush=True)


if __name__=="__main__":
    main()

