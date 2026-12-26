"""Build the isolated pilot from the verified revision checkpoint."""
import argparse
from collections import Counter, defaultdict
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import tempfile
from time import perf_counter

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq

from evaluation.wikivoyage_audit.source_audit import sections
from .geography import geography, names_index
from .prepare import disposition, fingerprints, freshness, identifier, parse, RESIDUE
from .source import BASE, DATA, OUT, SECTIONS, WV, cached_source, digest, save_json

CAT = DATA / "integrated/integrated_pois_v4.parquet"
GEO = DATA / "geonames/geonames_clean.parquet"
LIST = WV / "wikivoyage_listings.parquet"
FIELDS = """id family page_id revision section_path category text status reason source_url timestamp snapshot site language
title license attribution scope geo_disposition geonameid raw_sha256 template_events freshness_fields listing_name
listing_description listing_id catalog_id exact_group near_group""".split()
SCHEMA = pa.schema([(f,pa.string()) for f in FIELDS]+[("section",pa.int32()),("occurrence",pa.int32()),
    ("freshness",pa.list_(pa.string())),("holdout",pa.bool_())])


def signature(page,kind,fields):
    return (page,kind,*(fields.get(k,"") for k in ("name","content","lat","long","wikidata")))


def sources(db,ids):
    db.read_parquet(str(SECTIONS)).create_view("sections")
    db.read_parquet(str(LIST)).create_view("listings")
    db.read_parquet(str(CAT)).create_view("catalog")
    db.read_parquet(str(GEO)).create_view("places")
    legacy = defaultdict(list)
    for page,path,raw,text in db.execute("""select article_id,section_path,text_raw,text_clean from sections
            where list_contains(?,article_id) order by section_id""",[ids]).fetchall():
        legacy[page].append((path,raw,text))
    matches = defaultdict(list)
    for row in db.execute("""select l.article_id,l.listing_type,l.name,l.description_raw,l.latitude_raw,l.longitude_raw,
        l.wikidata,l.listing_id,c.poi_id,l.description_clean from listings l left join catalog c
        on c.wv_source_id=l.listing_id and c.article_id=l.article_id and c.listing_type=l.listing_type
        where list_contains(?,l.article_id)""",[ids]).fetchall():
        matches[tuple(v or "" for v in row[:7])].append(row[7:])
    geo = names_index(db.execute("select geonameid,name,alternatenames,asciiname,country_code,admin1_code,latitude,longitude from places").fetchall())
    return legacy,matches,geo


def build_rows(pages,holdout,legacy,matches,geo):
    docs, comparisons, associations = [],[],{}
    occurrences = defaultdict(list)
    for page in pages:
        key = page["page_id"]
        place = geography(page,geo)
        place["attribution_notices"] = [line[:1000] for line in page["body"].splitlines()
            if re.search(r"(?i)\{\{\s*(?:attribution|credit|copied|translated|wikipedia attribution)|licensed under|adapted from",line)]
        associations[key] = place
        if page["redirect"]:
            continue
        original = list(sections(page["body"]))
        if len(original)!=len(legacy[key]):
            raise ValueError("Legacy section count differs: "+key)
        for ordinal,((heading,level,path,raw),(old_path,old_raw,old_text)) in enumerate(zip(original,legacy[key],strict=True)):
            if old_path!=path or old_raw!=raw:
                raise ValueError("Section alignment differs: "+key)
            text,events,issues,items = parse(raw)
            common = dict(page_id=key,revision=page["revision"],timestamp=page["timestamp"],source_url=page["url"],
                          site=page["site"],language=page["language"],snapshot=page["snapshot"],title=page["title"],
                          attribution=page["attribution"],license=page["license"],section=ordinal,section_path=path,
                          scope=place["scope"],geo_disposition=place["disposition"],geonameid=place["geonameid"],
                          holdout=key in holdout)
            status,reason = disposition(raw,text,events,issues,items)
            if status=="ready" and (place["scope"]=="disambiguation" or path.split(" > ")[0].lower() in {"go next","see also"}):
                status,reason = "excluded","navigation"
            narrative = common | dict(id=identifier(page,ordinal),family="narrative",occurrence=None,category=heading,
                text=text,status=status,reason=reason,raw_sha256=sha256(raw.encode()).hexdigest(),
                template_events=json.dumps(events,sort_keys=True),freshness=freshness(path+" "+text,{}))
            docs.append(narrative)
            comparisons.append((narrative,raw,old_text,text))
            for index,(kind,fields,name,desc,le,li) in enumerate(items):
                rendered = "\n\n".join(s for s in (name,desc) if s)
                status,reason = disposition(fields.get("name","")+fields.get("content",""),rendered,le,li,False)
                if status=="ready" and place["scope"]=="disambiguation":
                    status,reason="excluded","navigation"
                sensitive = {k:fields[k] for k in ("hours","price","phone","tollfree","date","lastedit","frequency") if fields.get(k)}
                doc = common | dict(id=identifier(page,ordinal,index),family="listing",occurrence=index,category=kind,
                    text=rendered,listing_name=name,listing_description=desc,status=status,reason=reason,
                    raw_sha256=narrative["raw_sha256"],template_events=json.dumps(le,sort_keys=True),
                    freshness_fields=json.dumps(sensitive,ensure_ascii=False,sort_keys=True),
                    freshness=freshness(path+" "+rendered,fields))
                docs.append(doc)
                occurrences[signature(key,kind,fields)].append((doc,fields.get("content","")))
    for sig,group in occurrences.items():
        hits = matches.get(sig,[])
        for doc,raw in group:
            old = None
            if len(group)==len(hits)==1 and sig[2] and any(sig[3:]):
                doc["listing_id"],doc["catalog_id"],old = hits[0]
            comparisons.append((doc,raw,old,doc["listing_description"]))
    return docs,comparisons,associations


def counts(values):
    return dict(sorted(Counter(values).items()))


def summarize(docs,comparisons):
    stats = {}
    paragraphs = defaultdict(list)
    for doc in docs:
        text = doc["text"]
        if text:
            doc["exact_group"],doc["near_group"] = fingerprints(text)
        for para in re.split(r"\n\s*\n",text):
            if len(para.strip())>=40:
                paragraphs[para.strip()].append((doc["page_id"],doc["family"],doc["id"]))
    stats["paragraphs"] = dict(repeated_groups=sum(len(v)>1 for v in paragraphs.values()),
        repeated_within_article=sum(len(v)>len({p for p,_,_ in v}) for v in paragraphs.values()),
        cross_family=sum(len({f for _,f,_ in v})>1 for v in paragraphs.values()))
    descriptions = Counter(d.get("listing_description") for d in docs if d.get("listing_description"))
    stats["repeated_description_groups"] = sum(n>1 for n in descriptions.values())
    narrative_paras={p for p,v in paragraphs.items() if any(f=="narrative" for _,f,_ in v)}
    stats["listing_descriptions_matching_narrative_paragraph"] = sum(n for p,n in descriptions.items() if p in narrative_paras)
    for family in ("narrative","listing"):
        subset = [d for d in docs if d["family"]==family]
        pairs = [(old,new) for d,_,old,new in comparisons if d["family"]==family and old is not None]
        lengths = sorted(len(d["text"]) for d in subset)
        groups = defaultdict(set)
        for d in subset:
            if d["text"]:
                groups[d["near_group"]].add(d["exact_group"])
        stats[family] = dict(rows=len(subset),status=counts(d["status"] for d in subset),
            reasons=counts(d["reason"] for d in subset),empty=lengths.count(0),chars=sum(lengths),
            length_p50_p95_max=[lengths[int((len(lengths)-1)*q)] for q in (.5,.95,1)],
            ready_chars=sum(len(d["text"]) for d in subset if d["status"]=="ready"),
            exact_duplicate_excess=sum(bool(d["text"]) for d in subset)-len({d["exact_group"] for d in subset if d["text"]}),
            near_groups_with_variants=sum(len(v)>1 for v in groups.values()),paired=len(pairs),
            paired_measures={field:[sum(test(pair[i]) for pair in pairs) for i in (0,1)] for field,test in {
                "empty":lambda t:not t,"markup":lambda t:bool(RESIDUE.search(t)),
                "media":lambda t:bool(re.search(r"(?i)(thumb|thumbnail|upright)\|",t)),
                "paragraph":lambda t:"\n\n" in t,"list":lambda t:bool(re.search(r"(?m)^\s*[*#]",t))}.items()},
            sensitive=sum(bool(d["freshness"]) for d in subset),
            holdout_status=counts(d["status"] for d in subset if d["holdout"]))
    stats["catalog_links"] = sum(bool(d.get("catalog_id")) for d in docs)
    return stats


def validate(docs):
    ids = set()
    for d in docs:
        if d["id"] in ids or any(not d.get(k) for k in ("snapshot","source_url","revision","page_id","timestamp","raw_sha256","license")):
            raise ValueError("Incomplete or duplicate occurrence")
        if d["status"]=="ready" and (not d["text"] or RESIDUE.search(d["text"])):
            raise ValueError("Unsuitable ready text: "+d["id"])
        ids.add(d["id"])


def examples(comparisons):
    ordered = sorted(comparisons,key=lambda row:sha256(row[0]["id"].encode()).digest())
    selected = {}
    for family in ("narrative","listing"):
        for status in ("ready","excluded","quarantine"):
            for row in [r for r in ordered if r[0]["family"]==family and r[0]["status"]==status][:8]:
                selected[row[0]["id"]]=row
    for reason in ("oversize_manual_review","unexplained_loss","listings_extracted","markup_or_unicode_residue"):
        hit=next((r for r in ordered if reason in r[0]["reason"]),None)
        if hit:
            selected[hit[0]["id"]]=hit
    parts=["# Pilot comparison excerpts","Listing comparisons use the content field. Each excerpt shows up to 450 characters."]
    for doc,raw,old,new in selected.values():
        parts.extend([f"## {doc['title']} — {doc['section_path']}",f"{doc['id']} · {doc['status']} · {doc['reason']} · [source]({doc['source_url']})"])
        for label,t in (("Raw",raw),("Legacy",old),("Pilot",new)):
            parts.extend([label,"~~~~text\n"+(t[:450] if t else "(unmatched)" if t is None else "(empty)")+"\n~~~~"])
    return "\n\n".join(parts)+"\n"


def run(target):
    published_v1 = (OUT / "documents").resolve()
    if target.resolve() == published_v1 or published_v1 in target.resolve().parents:
        raise ValueError("Use a separate output directory for R1.")
    start = perf_counter()
    pages,m = cached_source()
    inputs = {p.name:digest(p) for p in (CAT,GEO,LIST,SECTIONS,*sorted(BASE.glob("*.py")),BASE/"requirements.txt",OUT/"sample.json")}
    inputs["parser"] = __import__("mwparserfromhell").__version__
    if target.exists():
        progress=json.loads((target/"progress.json").read_bytes())
        if inputs!=progress["inputs"] or any(digest(target/k)!=v for k,v in progress["outputs"].items()):
            raise ValueError("Pilot checkpoint differs. Use a fresh output.")
        return
    target.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as temp:
        stage=Path(temp)/"build"
        stage.mkdir()
        with duckdb.connect(config={"threads":2}) as db:
            legacy,matches,geo=sources(db,[p["page_id"] for p in pages])
        docs,comparisons,places=build_rows(pages,set(m["holdout"]),legacy,matches,geo)
        stats=summarize(docs,comparisons)
        validate(docs)
        stats["geo_dispositions"]=counts(g["disposition"] for g in places.values())
        stats["scopes"]=counts(g["scope"] for g in places.values())
        stats["provenance_complete_unique"]=len(docs)
        for family in ("narrative","listing"):
            table=pa.Table.from_pylist([d for d in docs if d["family"]==family],schema=SCHEMA)
            path=stage/(family+".parquet")
            pq.write_table(table,path,compression="zstd")
            if pq.read_schema(path)!=SCHEMA or pq.ParquetFile(path).metadata.num_rows!=len(table):
                raise ValueError("Output schema or count mismatch")
        save_json(stage/"geography.json",places)
        save_json(stage/"metrics.json",stats)
        (stage/"examples.md").write_text(examples(comparisons),encoding="utf8")
        save_json(stage/"progress.json",dict(inputs=inputs,outputs={p.name:digest(p) for p in sorted(stage.iterdir())},
            completed=["sample","XML extraction","preparation","validation"],pending=["independent human review"],
            build_seconds=round(perf_counter()-start,2)))
        os.rename(stage,target)


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--output",type=Path,default=OUT.parent/"r1"/"documents")
    run(parser.parse_args().output)

