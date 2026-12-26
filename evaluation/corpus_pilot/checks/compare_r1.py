"""Compare the frozen pilot to R1 without parsing article bodies."""
import json
from collections import Counter
from pathlib import Path

import pyarrow.parquet as pq

from ..build import SCHEMA, validate
from ..prepare import RESIDUE
from ..source import BASE, OUT, ROOT, digest, save_json


R1 = BASE / "r1"
TARGETS = {
    ("Helsinki/South","Get around"): ("take the",),
    ("Japan","Cities"): ("the capital and main financial center","large port city"),
    ("Brazil","Get in > By plane"): ("The two main international gateways",),
    ("L'Estartit","Get in > By plane"): ("Most visitors",),
}
UNCHANGED = (
    "id","family","page_id","section","occurrence","title","category","revision","timestamp","source_url",
    "snapshot","site","language","license","attribution","section_path","raw_sha256","holdout","scope",
    "geo_disposition","geonameid","listing_id","catalog_id",
)


def read_json(path):
    return json.loads(path.read_bytes())


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def stats(rows):
    unsupported = Counter()
    for row in rows:
        for key,value in json.loads(row["template_events"]).items():
            if key.startswith("unsupported:"):
                unsupported[key.removeprefix("unsupported:")] += value
    return dict(
        rows=len(rows), status=dict(Counter(row["status"] for row in rows)),
        reasons=dict(Counter(row["reason"] for row in rows)),
        unsupported=dict(unsupported.most_common()), unsupported_total=sum(unsupported.values()),
        empty=sum(not row["text"] for row in rows),
        unexplained_loss=sum(row["reason"]=="unexplained_loss" for row in rows),
        residue=sum(bool(RESIDUE.search(row["text"])) for row in rows),
        catalog_links=sum(bool(row["catalog_id"]) for row in rows),
    )


def excerpts(old, new):
    cases = []
    for before,after in zip(old,new,strict=True):
        needles = TARGETS.get((after["title"],after["section_path"]))
        if needles:
            def extract(text):
                lines = [line for line in text.splitlines() if any(n in line for n in needles)]
                return "\n".join(line[:480] for line in lines)
            cases.append((before,after,extract(before["text"]),extract(after["text"])))
        elif after["reason"] in {"oversize_manual_review","markup_or_unicode_residue","structured_region_list"} and not any(
            item[1]["reason"]==after["reason"] for item in cases
        ):
            cases.append((before,after,before["text"][:300],after["text"][:300]))
    require(sum((r["title"],r["section_path"]) in TARGETS for _,r,_,_ in cases)==len(TARGETS),
            "A reviewed development case was missing")
    lines = ["# Template fidelity comparison", "Excerpts use the same revision and occurrence in both builds."]
    for before,after,old_text,new_text in cases:
        lines.extend([
            f"## {after['title']} — {after['section_path']}",
            f"**{before['status']} → {after['status']}** · {after['reason']} · [{after['id']}]({after['source_url']})",
            f"**V1**\n\n~~~~text\n{old_text or '(empty)'}\n~~~~",
            f"**R1**\n\n~~~~text\n{new_text or '(empty)'}\n~~~~",
        ])
    return "\n\n".join(lines)+"\n"


def main():
    baseline = read_json(BASE/"baseline.json")["sha256"]
    v1_hashes = read_json(R1/"v1_fingerprints.json")
    for path,expected in (baseline | v1_hashes).items():
        require(digest(ROOT/path)==expected,f"Protected input changed: {path}")
    old_dir,new_dir = OUT/"documents",R1/"documents"
    progress = read_json(new_dir/"progress.json")
    for name,expected in progress["outputs"].items():
        require(digest(new_dir/name)==expected,f"R1 output hash differs: {name}")
    require(digest(old_dir/"geography.json")==digest(new_dir/"geography.json"),"Geography changed")
    holdout = set(read_json(OUT/"sample.json")["holdout"])
    result = dict(holdout_articles=len(holdout), protected_baseline_files=len(baseline),
                  preserved_v1_files=len(v1_hashes), occurrence_lineage="exact match", families={})
    for family in ("narrative","listing"):
        tables = [pq.read_table(d/(family+".parquet")) for d in (old_dir,new_dir)]
        require(all(t.schema==SCHEMA for t in tables),"Schema changed")
        old,new = (t.to_pylist() for t in tables)
        validate(new)
        for before,after in zip(old,new,strict=True):
            require(all(before[k]==after[k] for k in UNCHANGED),f"Lineage or catalog link changed: {after['id']}")
            require(after["holdout"]==(after["page_id"] in holdout),"Holdout membership changed")
        result["families"][family] = {
            label: {version:stats([r for r in rows if include(r)]) for version,rows in [("v1",old),("r1",new)]}
            for label,include in [("all",lambda r:True),("development",lambda r:not r["holdout"]),
                                  ("holdout",lambda r:r["holdout"])]
        }
        if family=="narrative":
            (R1/"comparison_examples.md").write_text(excerpts(old,new),encoding="utf8")
    result["completed"] = ["cached pilot rebuild","lineage and catalog link verification","split comparison",
                           "protected and v1 file verification"]
    result["pending"] = ["independent human review"]
    save_json(R1/"comparison.json",result)


if __name__=="__main__":
    main()
