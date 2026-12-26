"""Freeze a disk-backed, metadata-stratified sample of the accepted corpus."""
from collections import Counter, defaultdict
from contextlib import closing
import json
from pathlib import Path
import sqlite3

import duckdb
import pyarrow.parquet as pq

from evaluation.corpus_full.pipeline import SCHEMAS, validate_partition, verify_files
from evaluation.corpus_pilot.source import ROOT, digest
from .core import hash_text

AUDIT=ROOT/"evaluation/corpus_closeout"
DESIGN=ROOT/"evaluation/chunking_design"
SNAPSHOT="df5aac6e6713cbdde73e805e9d10976a46850afc921b05d3e2cc022c9c8e1228"
SEED="travelmind-6.6b.2-v1"
STATES={"index_eligible","metadata_only","quarantine","excluded"}
LIMIT=500


def read(path):
    return json.loads(path.read_bytes())


def require(condition,message):
    if not condition:
        raise ValueError(message)


def source_receipt(root):
    audit=read(AUDIT/"progress.json")
    for name,value in audit["completed"].items():
        require(digest(AUDIT/(name+".json"))==value["sha256"],"Accepted audit output changed")
    config=read(root/"run.json")
    manifest=read(root/"validated_manifest.json")
    sources={name:digest(root/name) for name in ("run.json","validated_manifest.json")}
    require(sources=={"run.json":audit["inputs"]["config"],"validated_manifest.json":audit["inputs"]["manifest"]},
            "Run differs from the accepted closeout")
    require(config["snapshot"]==config["source_sha256"]==SNAPSHOT and config["limit"] is None
            and manifest["scope"]=="full_xml" and manifest["status"]=="validated"
            and manifest["configured_partitions"]==64 and manifest["eligibility"]["index_eligible"]==643672,
            "Unexpected corpus configuration")
    inv=read(root/"inventory/checkpoint.json")
    require(inv["config"]==config and inv["outputs"]=={"source.sqlite":manifest["inventory_sha256"]}
            and inv["status"]=="complete","Inventory checkpoint differs")
    verify_files(root/"inventory",inv["outputs"])
    require({p.name for p in root.glob("partition-*")}==set(manifest["partitions"])==
            {f"partition-{i:04d}" for i in range(64)},"Unexpected partitions")
    checks={}
    for n in range(64):
        name=f"partition-{n:04d}"
        folder=root/name
        require(digest(folder/"checkpoint.json")==manifest["partitions"][name],"Partition checkpoint changed")
        checks[n]=validate_partition(folder,sources["run.json"],manifest["inventory_sha256"],n)
    return dict(snapshot=SNAPSHOT,hashes=sources,inventory=manifest["inventory_sha256"],partitions=checks)


def candidates(db,root):
    db.execute("""create temp table candidates(id varchar,page varchar,part int,family varchar,n int,exact varchar,
        eligibility varchar,geo varchar,rank_hash varchar, flags varchar[])""")
    for part in range(64):
        path=root/f"partition-{part:04d}"
        db.execute(r"""insert into candidates
            select d.id,page_id,?::int,family,len(text),exact_group,v.eligibility,
                   coalesce(geonameid,'')||':'||scope,sha256(?||d.id),
                   list_filter([
                    case when family='narrative' and len(text)=1 then 'single_character' end,
                    case when family='listing' and len(listing_description) between 1 and 35 then 'short_listing' end,
                    case when family='narrative' and len(text) between 220 and 350 then 'typical_narrative' end,
                    case when family='narrative' and len(text)>4000 then 'long_narrative' end,
                    case when family='listing' and len(text)>1500 then 'long_listing' end,
                    case when contains(text,chr(10)||chr(10)) then 'paragraphs' end,
                    case when regexp_matches(text,'(?m)^[ \t]*[*#;:]') then 'list_items' end,
                    case when regexp_matches(text,'(?m):[ \t]*\n(?:[ \t]*\n)?[ \t]*[*#;:]') then 'list_lead_in' end,
                    case when regexp_matches(text,'(?m)^[ \t]*[*#;:][^\n]+\n[ \t]+[^*#;:\n]') then 'list_continuation' end,
                    case when regexp_matches(text,'\p{Han}|\p{Arabic}|\p{Thai}|\p{Cyrillic}') then 'multilingual' end,
                    case when regexp_matches(text,'\p{M}|\x{200D}') then 'graphemes' end,
                    case when geo_disposition='ambiguous' then 'geographic_ambiguity' end,
                    case when family='listing' and catalog_id is null then 'unlinked_listing' end,
                    case when len(freshness)>0 then 'freshness' end,
                    case when regexp_matches(text,'[0-9]\.[0-9]|https?://|\b(?:Dr|St|Mr)\.') then 'hard_boundaries' end
                   ], x->x is not null)
            from read_parquet(?) d join read_parquet(?) v using(id)""",
            [part,SEED,str(path/"documents.parquet"),str(path/"decisions.parquet")])
    require(db.execute("select count(*),count(distinct id) from candidates").fetchone()==(1106046,1106046),
            "Unexpected inventory cardinality or duplicate IDs in sampling join")


FLAGS=("single_character","short_listing","typical_narrative","long_narrative","long_listing","paragraphs",
       "list_items","list_lead_in","list_continuation","multilingual","graphemes","geographic_ambiguity",
       "unlinked_listing","freshness","hard_boundaries")


def freeze(db):
    selected={}
    quotas={}
    def pick(label, sql, args, expected):
        values=db.execute(sql,args).fetchall()
        quotas[label]=dict(target=expected,selected=len(values),shortfall=expected-len(values))
        for key,page,part,family,n,exact,state in values:
            item=selected.setdefault(key,dict(id=key,page_id=page,part=part,family=family,characters=n,
                                             exact_group=exact,eligibility=state,strata=[]))
            if label not in item["strata"]:
                item["strata"].append(label)

    cols="id,page,part,family,n,exact,eligibility"
    base="eligibility='index_eligible'"
    for family,cuts in (("narrative",[122,277,597]),("listing",[85,152,268])):
        for band,(lo,hi) in enumerate(zip([0]+cuts,cuts+[10**9])):
            pick(f"representative_{family}_{band}",f"""select {cols} from candidates where {base}
                 and family=? and n>? and n<=? order by row_number() over(partition by part order by rank_hash,id),
                 rank_hash,id limit 30""",[family,lo,hi],30)
        pick(f"maximum_{family}",f"select {cols} from candidates where {base} and family=? order by n desc,id limit 8",
             [family],8)
    for label in FLAGS:
        pick(label,f"select {cols} from candidates where {base} and list_contains(flags,?) order by rank_hash,id limit 8",
             [label],8)
    for label in ("metadata_only","excluded","quarantine"):
        pick("control_"+label,f"select {cols} from candidates where eligibility=? order by rank_hash,id limit 8",[label],8)
    pick("different_geography_duplicate",f"""with groups as (select exact from candidates where {base}
         and exact is not null group by 1 having count(distinct page)>1 and count(distinct geo)>1
         order by sha256(exact),exact limit 4), examples as (
         select *,row_number() over(partition by exact,geo order by rank_hash,id) as r from candidates
         join groups using(exact) where {base})
         select {cols} from examples where r=1
         qualify row_number() over(partition by exact order by rank_hash,id)<=2 order by exact,rank_hash,id""",[],8)
    examples=read(AUDIT/"review.json")
    known={row["id"] for rows in examples.values() for row in rows}
    pick("known_closeout",f"select {cols} from candidates where list_contains(?,id) order by id",[sorted(known)],len(known))
    require(0<len(selected)<=LIMIT,"Pilot membership exceeded safe cap")

    # Union all page pairs connected by an exact-text group, including through unsampled pages.
    parents={}
    def find(page):
        while page in parents:
            page=parents[page]
        return page
    cursor=db.execute("""with g as(select exact,min(page) anchor from candidates where exact is not null
         group by 1 having count(distinct page)>1) select distinct c.page,g.anchor from candidates c join g using(exact)""")
    while batch:=cursor.fetchmany(4096):
        for a,b in batch:
            a,b=sorted((find(a),find(b)))
            if a!=b:
                parents[b]=a
    forced={find(item["page_id"]) for item in selected.values() if item["id"] in known}
    for item in selected.values():
        component=find(item["page_id"])
        item["component"]=component
        item["split"]="development" if component in forced or int.from_bytes(hash_text(SEED+component)[:8],"big")%5 else "validation"
    records=sorted(selected.values(),key=lambda x:(x["part"],x["id"]))
    return dict(seed=SEED,records=records,quotas=quotas,component_sizes=Counter(r["component"] for r in records),
                splits=Counter(r["split"] for r in records),overlapping_strata=sum(len(r["strata"])>1 for r in records))


def admit(documents, decisions, receipts, snapshot):
    def unique(rows,key):
        result={}
        for row in rows:
            require(row[key] not in result,f"Duplicate join key: {row[key]}")
            result[row[key]]=row
        return result
    keyed=unique(documents,"id")
    other=unique(decisions,"id")
    pages=unique(receipts,"page_id")
    require(keyed.keys()==other.keys(),"Missing document or decision")
    result={}
    for key,row in keyed.items():
        scalar=other[key]["eligibility"]
        v=json.loads(other[key]["decision_json"])
        require(scalar in STATES and scalar==v["eligibility"],f"Eligibility mismatch: {key}")
        require(all(row[k]==v[k] for k in ("id","site","snapshot","page_id","revision","title","family","timestamp",
            "language","source_url","section","section_path","occurrence","attribution","license","raw_sha256",
            "catalog_id","listing_id","exact_group","near_group")),"Document/decision provenance mismatch")
        require(row["status"]==v["preparation_status"] and row["reason"]==v["preparation_reason"],
                "Preparation state mismatch")
        require(row["snapshot"]==snapshot and row["revision"]==pages.get(row["page_id"],{}).get("revision"),
                "Snapshot or page revision mismatch")
        require(v["geography"]["direct_geonameid"]==row["geonameid"] and v["geography"]["scope"]==row["scope"]
                and v["geography"]["direct_disposition"]==row["geo_disposition"],"Geographic evidence mismatch")
        require(v["freshness"]["source_flags"]==row["freshness"] and
                v["freshness"]["source_fields"]==row["freshness_fields"],"Freshness evidence mismatch")
        if scalar=="index_eligible":
            require(row["status"]=="ready" and row["text"] and row["text"].strip(),"Ineligible source would leak")
        if row["text"]:
            require(hash_text(row["text"]).hex()==row["exact_group"],"Prepared source digest mismatch")
        result[key]=(row,v)
    return result


def load_partition(root, part, selected):
    folder=root/f"partition-{part:04d}"
    def get(name, column, values):
        f=folder/name
        require(pq.read_schema(f)==SCHEMAS[name],f"Unexpected input schema: {f}")
        return pq.read_table(f,filters=[(column,"in",values)]).to_pylist()
    ids=[r["id"] for r in selected]
    require(len(ids)==len(set(ids)) and len(ids)<=LIMIT,"Invalid frozen membership")
    docs=get("documents.parquet","id",ids)
    require(sum(len(r["text"].encode()) for r in docs)<=2_000_000,"Decoded partition pilot limit")
    result=admit(docs,get("decisions.parquet","id",ids),
                 get("pages.parquet","page_id",sorted({r["page_id"] for r in selected})),SNAPSHOT)
    require(result.keys()==set(ids),"Frozen source IDs missing")
    for item in selected:
        row,v=result[item["id"]]
        require((row["page_id"],row["family"],len(row["text"]),row["exact_group"],v["eligibility"])==
                (item["page_id"],item["family"],item["characters"],item["exact_group"],item["eligibility"]),
                "Frozen membership metadata differs")
    return result

