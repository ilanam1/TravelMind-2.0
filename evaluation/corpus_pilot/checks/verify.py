"""Verify the published pilot independently of its preparation checkpoint."""
from collections import Counter
from hashlib import sha1, sha256
import json

import duckdb
import pyarrow.parquet as pq

from evaluation.wikivoyage_audit.source_audit import sections
from ..build import SCHEMA, CAT, GEO, LIST
from ..source import DATA, OUT, digest, save_json


def inside_ring(x,y,ring):
    inside = False
    for (a,b),(c,d) in zip(ring,ring[1:]):
        if (b>y)!=(d>y) and x < a+(y-b)*(c-a)/(d-b):
            inside = not inside
    return inside


def country_hits(lat,lon,features):
    hits=[]
    for f in features:
        west,south,east,north=f["bbox"]
        if not (south<=lat<=north and west<=lon<=east):
            continue
        geometry=f["geometry"]
        polys=geometry["coordinates"] if geometry["type"]=="MultiPolygon" else [geometry["coordinates"]]
        for outer,*holes in polys:
            if inside_ring(lon,lat,outer) and not any(inside_ring(lon,lat,h) for h in holes):
                props=f["properties"]
                hits.append(props["ISO_A2"] if props["ISO_A2"]!="-99" else props["ISO_A2_EH"])
                break
    return sorted(hits)


def verify():
    target=OUT/"documents"
    progress=json.loads((target/"progress.json").read_bytes())
    expected={"listing.parquet","narrative.parquet","geography.json","metrics.json","examples.md"}
    assert set(progress["outputs"])==expected
    for filename,checksum in progress["outputs"].items():
        assert digest(target/filename)==checksum
    sample=json.loads((OUT/"sample.json").read_bytes())
    assert digest(OUT/"pages.parquet")==sample["cache_sha256"]
    pages={p["page_id"]:p for p in pq.read_table(OUT/"pages.parquet").to_pylist()}
    assert set(pages)=={p["page_id"] for p in sample["pages"]}
    refs={}
    for key,p in pages.items():
        assert p["namespace"]=="0" and p["site"]=="enwikivoyage" and p["language"]=="en"
        body=p["body"].encode()
        assert sha256(body).hexdigest()==p["body_sha256"] and int(p["xml_sha1"],36)==int(sha1(body).hexdigest(),16)
        for i,(_,_,path,raw) in enumerate(sections(p["body"])):
            refs[key,i]=(path,sha256(raw.encode()).hexdigest())
    counts=Counter()
    unsupported=Counter()
    restricted_ready=Counter()
    text_volumes={}
    ids=set()
    seen_sections=set()
    for family in ["narrative","listing"]:
        table=pq.read_table(target/(family+".parquet"))
        assert table.schema==SCHEMA
        volume=Counter()
        for row in table.to_pylist():
            key=row["page_id"]
            assert row["id"] not in ids
            ids.add(row["id"])
            assert refs[key,row["section"]]==(row["section_path"],row["raw_sha256"])
            assert all(row[k]==pages[key][k] for k in ("site","timestamp","revision","snapshot","language","license"))
            assert row["source_url"]==pages[key]["url"]
            if family=="narrative":
                seen_sections.add((key,row["section"]))
            if row["status"]=="ready" and family=="listing" and not row["listing_description"]:
                counts["ready_name_only_listings"]+=1
            for event,frequency in json.loads(row["template_events"]).items():
                if event.startswith("unsupported:"):
                    unsupported[event.removeprefix("unsupported:")]+=frequency
            if row["status"]=="ready" and row["freshness"]:
                restricted_ready[family]+=1
            volume["all_chars"]+=len(row["text"])
            volume["all_utf8_bytes"]+=len(row["text"].encode())
            if row["status"]=="ready":
                volume["ready_chars"]+=len(row["text"])
                volume["ready_utf8_bytes"]+=len(row["text"].encode())
        text_volumes[family]=dict(volume,ready_token_estimate=[round(volume["ready_chars"]/5),
                                                             round(volume["ready_chars"]/3)])
    assert seen_sections=={ref for ref in refs if not pages[ref[0]]["redirect"]}
    geography=json.loads((target/"geography.json").read_bytes())
    boundary=DATA/"osm/natural_earth_10m_countries.geojson"
    features=json.loads(boundary.read_bytes())["features"]
    checks=[]
    with duckdb.connect() as db:
        for key,v in geography.items():
            if not v["geonameid"]:
                continue
            name,country,lat,lon=db.execute("""select name,country_code,latitude,longitude from read_parquet(?)
                where geonameid=?""",[str(GEO),v["geonameid"]]).fetchone()
            p=country_hits(*v["source_coordinates"],features)
            g=country_hits(lat,lon,features)
            checks.append(dict(page_id=key,title=pages[key]["title"],geonameid=v["geonameid"],name=name,
                               source_country_hits=p,settlement_country_hits=g,country=country,
                               corroborated=p==g==[country]))
        base_count=db.execute("select count(*) from read_parquet(?) where list_contains(?,article_id)",
                              [str(LIST),list(pages)]).fetchone()[0]
        unmatched=db.execute("""select count(*) from read_parquet(?) d anti join read_parquet(?) c
            on d.catalog_id=c.poi_id and d.listing_id=c.wv_source_id and d.page_id=c.article_id
            where d.catalog_id is not null""",[str(target/"listing.parquet"),str(CAT)]).fetchone()[0]
        assert unmatched==0
    result=dict(pages_verified=len(pages),occurrences_verified=len(ids),legacy_standard_listings=base_count,
                orphan_linked_catalog_rows=unmatched,counts=dict(counts),country_checks=checks,
                unsupported_template_occurrences=dict(unsupported.most_common()),
                text_volumes=text_volumes,
                ready_rows_with_freshness_flags=dict(restricted_ready),
                boundary_sha256=digest(boundary),outputs=progress["outputs"])
    save_json(OUT/"validation.json",result)
    print(len(checks),"country checks,",sum(c["corroborated"] for c in checks),"corroborated")


if __name__=="__main__":
    verify()

