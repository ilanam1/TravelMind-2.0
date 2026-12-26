"""Produce R3 decisions and review artifacts without rebuilding prior stages."""
from collections import Counter, defaultdict
from hashlib import sha256
import json
import os
from pathlib import Path
import tempfile

import pyarrow.parquet as pq

from ..eligibility import decide, duplicate_summary, words
from ..source import BASE, OUT, ROOT, digest, save_json


R3 = BASE/"r3"
R1 = BASE/"r1/documents"
R2 = BASE/"r2/results"
FAMILIES = ("narrative","listing")


def read(path):
    return json.loads(path.read_bytes())


def volumes(texts):
    chars = sum(len(t) for t in texts)
    return dict(rows=len(texts),characters=chars,utf8_bytes=sum(len(t.encode()) for t in texts),
                estimated_tokens=[round(chars/5),round(chars/3)])


def summarize(pairs):
    decisions = [d for d,_ in pairs]
    eligible = [(d,t) for d,t in pairs if d["eligibility"]=="index_eligible"]
    return dict(
        dispositions=dict(Counter(d["eligibility"] for d in decisions)),
        reasons=dict(Counter(d["eligibility"]+":"+d["reason"] for d in decisions)),
        ready_before=volumes([t for d,t in pairs if d["preparation_status"]=="ready"]),
        eligible_after=volumes([t for _,t in eligible]),
        eligible_catalog_links=sum(bool(d["catalog_id"]) for d,_ in eligible),
        eligible_direct=sum(bool(d["geography"]["direct_geonameid"]) for d,_ in eligible),
        eligible_parent_settlement=sum(bool(d["geography"]["district_parent_settlement"]) for d,_ in eligible),
        eligible_country_context=sum(bool(d["geography"]["country_context_code"]) for d,_ in eligible),
        eligible_point_evidence=sum(bool(d["geography"]["point_country_codes"]) for d,_ in eligible),
        eligible_country_context_dispositions=dict(Counter(d["geography"]["country_context_disposition"] for d,_ in eligible)),
        eligible_freshness_flags=dict(Counter(flag for d,_ in eligible for flag in d["freshness"]["source_flags"])),
        eligible_with_flags=sum(bool(d["freshness"]["source_flags"]) for d,_ in eligible),
        eligible_possible_dated_claim=sum(d["freshness"]["possible_dated_numerical_claim"] for d,_ in eligible),
        eligible_sensitive_or_mixed=sum(d["freshness"]["content_class"]=="potentially_mixed_or_sensitive" for d,_ in eligible),
    )


def geography_key(decision):
    g = decision["geography"]
    return (g["scope"],g["country_context_code"],tuple(g["point_country_codes"]),g["direct_geonameid"],
            (g["district_parent_settlement"] or {}).get("geonameid"))


def review_samples(pairs):
    ordered = sorted(pairs,key=lambda p:sha256(p[0]["id"].encode()).digest())
    exact = defaultdict(list)
    for d,row in ordered:
        if d["exact_group"]:
            exact[d["exact_group"]].append((d,row))
    checks = {
        "ordinary narrative":lambda d,r: r["family"]=="narrative" and d["eligibility"]=="index_eligible"
            and not r["freshness"] and not json.loads(r["template_events"]).get("inline_listing_label"),
        "recovered inline names":lambda d,r: bool(json.loads(r["template_events"]).get("inline_listing_label")),
        "literal template projection":lambda d,r: any(k.startswith(("literal:","source_quantity:"))
                                                     for k in json.loads(r["template_events"])),
        "short substantive listing candidate":lambda d,r: r["family"]=="listing" and
            d["eligibility"]=="index_eligible" and 1<=len(words(r["listing_description"]))<=4,
        "name only listing":lambda d,r:d["reason"]=="name_only_listing",
        "freshness signal":lambda d,r:d["eligibility"]=="index_eligible" and bool(r["freshness"]),
        "ambiguous geographic candidate":lambda d,r: bool(r["text"]) and d["geography"]["direct_disposition"]=="ambiguous",
        "district parent settlement":lambda d,r: bool(r["text"] and d["geography"]["district_parent_settlement"]),
        "resolved tourism parent":lambda d,r: bool(r["text"]) and any(
            e["disposition"]=="resolved" for e in d["geography"]["parent_page_relationships"]),
        "quarantine":lambda d,r:d["eligibility"]=="quarantine",
        "excluded":lambda d,r:d["eligibility"]=="excluded",
    }
    result = {}
    for label,holdout in [("development",False),("holdout",True)]:
        picked = {}
        for tag,check in checks.items():
            hit=next(((d,r) for d,r in ordered if d["holdout"]==holdout and check(d,r)),None)
            if hit:
                picked[tag]=[hit]
        for d,r in ordered:
            if d["holdout"]!=holdout or not d["exact_group"]:
                continue
            partner=next(((other,doc) for other,doc in exact[d["exact_group"]]
                          if other["holdout"]==holdout and other["page_id"]!=d["page_id"]
                          and geography_key(other)!=geography_key(d)),None)
            if partner:
                picked["identical text, different geographic context"]=[(d,r),partner]
                break
        result[label] = {tag:[{
            "id":d["id"],"source_page_id":d["page_id"],"title":d["title"],"section_path":d["section_path"],
            "source_url":d["source_url"],"source_revision":d["revision"],"license":d["license"],
            "disposition":d["eligibility"],"reason":d["reason"],"holdout":d["holdout"],
            "catalog_id":d["catalog_id"],"exact_group":d["exact_group"],
            "geography":d["geography"],"freshness":d["freshness"],
            "prepared_excerpt":r["text"][:650],"excerpt_truncated":len(r["text"])>650,
        } for d,r in hits] for tag,hits in picked.items()}
    return result


def run(target):
    prior = read(R3/"prior_fingerprints.json")
    protected = read(BASE/"baseline.json")["sha256"]
    for path,expected in (protected | prior).items():
        if digest(ROOT/path)!=expected:
            raise ValueError(f"Protected input changed: {path}")
    support = [OUT/"pages.parquet",OUT/"sample.json",R2/"page_context.json",R3/"prior_fingerprints.json",
               BASE/"eligibility.py",Path(__file__),*(R1/(family+".parquet") for family in FAMILIES)]
    inputs = {p.relative_to(ROOT).as_posix():digest(p) for p in support}
    if target.exists():
        previous=read(target/"progress.json")
        if previous["inputs"]!=inputs or any(digest(target/k)!=v for k,v in previous["outputs"].items()):
            raise ValueError("R3 checkpoint differs")
        return

    pages={p["page_id"]:p for p in pq.read_table(OUT/"pages.parquet",
            columns=["page_id","revision","title","snapshot","site","language","url","timestamp","license","attribution","redirect"]).to_pylist()}
    context = read(R2/"page_context.json")
    holdout = set(read(OUT/"sample.json")["holdout"])
    if set(pages)!=set(context) or any(c["holdout"]!=(k in holdout) or c["title"]!=pages[k]["title"] for k,c in context.items()):
        raise ValueError("Unmatched or inconsistent cached page/context records")
    decisions, review_rows, seen = [],[],set()
    for family in FAMILIES:
        for batch in pq.ParquetFile(R1/(family+".parquet")).iter_batches():
            for row in batch.to_pylist():
                key,identifier = row["page_id"],row["id"]
                if identifier in seen or row["family"]!=family or not row["raw_sha256"]:
                    raise ValueError(f"Duplicate occurrence or incomplete source locator: {identifier}")
                source = pages[key]
                if any(row[k]!=source[k] for k in ("revision","title","snapshot","site","language","timestamp","license","attribution")) \
                        or row["source_url"]!=source["url"]:
                    raise ValueError(f"Cached page provenance differs: {identifier}")
                decision = decide(row,context[key])
                decisions.append(decision)
                review_rows.append((decision,row))
                seen.add(identifier)
    uncovered = sorted(set(context)-{d["page_id"] for d in decisions})
    if any(not pages[key]["redirect"] for key in uncovered):
        raise ValueError(f"Nonredirect pages missing documents: {uncovered}")
    pairs = [(d,r["text"]) for d,r in review_rows]
    metrics = {
        "input_occurrences":len(seen), "context_pages":len(context), "redirects_without_documents":uncovered,
        "input_catalog_links":sum(bool(d["catalog_id"]) for d in decisions),
        "r1_ready_name_only_listings":sum(r["family"]=="listing" and r["status"]=="ready" and
                                        not (r["listing_description"] or "").strip() for _,r in review_rows),
        "all":summarize(pairs),
        "splits":{s:summarize([(d,t) for d,t in pairs if d["holdout"]==h])
                  for s,h in (("development",False),("holdout",True))},
        "families":{f:summarize([(d,t) for d,t in pairs if d["family"]==f]) for f in FAMILIES},
        "scopes":{s:summarize([(d,t) for d,t in pairs if d["geography"]["scope"]==s])
                  for s in sorted({d["geography"]["scope"] for d in decisions})},
        "duplicates":duplicate_summary(decisions),
        "integrity":dict(protected_files=len(protected),prior_artifacts=len(prior)),
    }
    with tempfile.TemporaryDirectory(dir=target.parent) as temp:
        stage = Path(temp)/"results"
        stage.mkdir()
        with (stage/"decisions.jsonl").open("w",encoding="utf8",newline="\n") as f:
            for decision in decisions:
                f.write(json.dumps(decision,ensure_ascii=False,allow_nan=False,separators=(",",":"))+"\n")
        save_json(stage/"eligible_manifest.json",dict(
            text_sources={f:(R1/(f+".parquet")).relative_to(ROOT).as_posix() for f in FAMILIES},
            ids={f:[d["id"] for d in decisions if d["family"]==f and d["eligibility"]=="index_eligible"] for f in FAMILIES},
        ))
        save_json(stage/"review_examples.json",review_samples(review_rows))
        save_json(stage/"metrics.json",metrics)
        save_json(stage/"progress.json",dict(inputs=inputs,outputs={p.name:digest(p) for p in sorted(stage.iterdir())},
            completed=["protected inputs verified","context and provenance joined","eligibility and duplicate accounting",
                       "review samples and candidate manifest"],pending=["human quality review","full-corpus approval"]))
        os.rename(stage,target)


if __name__=="__main__":
    run(R3/"results")

