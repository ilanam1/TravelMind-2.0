"""Materialize context from the verified, cached pilot pages and R1 geography."""
from collections import Counter
import json
import os
from pathlib import Path
import tempfile

import pyarrow.parquet as pq

from ..geographic_context import build_context, source_parents
from ..source import BASE, DATA, OUT, ROOT, digest, save_json


R2 = BASE/"r2"
BOUNDARY = DATA/"osm/natural_earth_10m_countries.geojson"
R1_GEO = BASE/"r1/documents/geography.json"


def read(path):
    return json.loads(path.read_bytes())


def summarize(rows):
    edges = [edge for row in rows for edge in row["parent_page_relationships"]]
    settlements = [r for r in rows if r["scope"]=="settlement"]
    coverage = dict(
        pages=len(rows), settlements=len(settlements),
        direct_dispositions=dict(Counter(r["direct_disposition"] for r in rows)),
        direct_identities=sum(bool(r["direct_geonameid"]) for r in rows),
        country_context_codes=sum(bool(r["country_context_code"]) for r in rows),
        country_point_evidence=sum(bool(r["point_country_codes"]) for r in rows),
        country_dispositions=dict(Counter(r["country_context_disposition"] for r in rows)),
        country_conflicts=sum(r["country_conflict"] for r in rows),
        pages_with_parent_references=sum(bool(r["parent_page_relationships"]) for r in rows),
        pages_with_resolved_parent=sum(any(e["disposition"]=="resolved" for e in r["parent_page_relationships"]) for r in rows),
        parent_relationships=dict(Counter(e["disposition"] for e in edges)),
        district_parent_settlements=sum(bool(r["district_parent_settlement"]) for r in rows),
    )
    return dict(coverage=coverage,settlement_diagnoses=dict(Counter(r["direct_diagnosis"] for r in settlements)),
                settlements_missing_usable_point=sum(not r["source_coordinates"] for r in settlements))


def run(target):
    baseline = read(BASE/"baseline.json")["sha256"]
    old_outputs = read(R2/"prior_fingerprints.json")
    for path,expected in (baseline | old_outputs).items():
        if digest(ROOT/path)!=expected:
            raise ValueError(f"Protected input changed: {path}")
    cache = OUT/"pages.parquet"
    sample = read(OUT/"sample.json")
    if digest(cache)!=sample["cache_sha256"]:
        raise ValueError("Cached page hash mismatch")
    input_paths = [cache, OUT/"sample.json", R1_GEO, BOUNDARY, Path(__file__),
                   BASE/"geographic_context.py", BASE/"checks/verify.py", R2/"prior_fingerprints.json"]
    inputs = {p.relative_to(ROOT).as_posix():digest(p) for p in input_paths}
    if target.exists():
        previous = read(target/"progress.json")
        if previous["inputs"]!=inputs or any(digest(target/k)!=v for k,v in previous["outputs"].items()):
            raise ValueError("R2 checkpoint differs. Use a fresh output.")
        return
    geo = read(R1_GEO)
    pages = {p["page_id"]:p for p in pq.read_table(cache).to_pylist()}
    holdout = set(sample["holdout"])
    if set(pages)!=set(geo) or set(pages)!={p["page_id"] for p in sample["pages"]} or not holdout<=pages.keys():
        raise ValueError("R2 source coverage does not agree with the pinned pilot")
    references = {key:source_parents(page["body"]) for key,page in pages.items()}
    contexts = build_context(pages,geo,references,read(BOUNDARY)["features"],holdout)
    for key,row in contexts.items():
        if row["direct_geonameid"]!=geo[key]["geonameid"] or (row["direct_geonameid"] and row["scope"]!="settlement"):
            raise ValueError(f"Direct identity changed or scope is invalid: {key}")
    records = list(contexts.values())
    metrics = {
        "direct_identities_before":sum(bool(r["geonameid"]) for r in geo.values()),
        "direct_identities_after":sum(bool(r["direct_geonameid"]) for r in records),
        "all":summarize(records),
        "development":summarize([r for r in records if not r["holdout"]]),
        "holdout":summarize([r for r in records if r["holdout"]]),
        "by_scope":{scope:summarize([r for r in records if r["scope"]==scope])["coverage"]
                    for scope in sorted({r["scope"] for r in records})},
        "protected_files_verified":len(baseline),
        "prior_artifacts_verified":len(old_outputs),
    }
    with tempfile.TemporaryDirectory(dir=target.parent) as temp:
        stage=Path(temp)/"results"
        stage.mkdir()
        save_json(stage/"page_context.json",contexts)
        save_json(stage/"metrics.json",metrics)
        save_json(stage/"progress.json",dict(inputs=inputs,outputs={p.name:digest(p) for p in sorted(stage.iterdir())},
            completed=["protected files checked","cached page context","direct identity parity","coverage metrics"],
            pending=["human geographic validation","full-corpus approval"]))
        os.rename(stage,target)


if __name__=="__main__":
    run(R2/"results")
