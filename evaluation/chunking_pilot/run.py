"""Pilot-only runner with atomic per-profile/per-source-partition publication."""
import argparse
from collections import Counter, defaultdict
from hashlib import sha256
from importlib.metadata import version
import json
import os
from pathlib import Path
import tempfile
from time import perf_counter

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq

from evaluation.corpus_full.__main__ import peak_bytes, windows_memory
from evaluation.corpus_full.pipeline import verify_files
from evaluation.corpus_pilot.source import ROOT, digest, save_json
from . import core, sample

OUT=Path(__file__).resolve().parent/"results"
SOURCE=Path("C:/TravelMindBuilds/wikivoyage-pinned-v1")
ASSET=Path.home()/".cache/huggingface/hub/models--xlm-roberta-base/snapshots/e73636d4f797dec63c3081bb6ed5c7b0bb3f2089/tokenizer.json"
REPO=Path(__file__).resolve().parent


def require(ok,message):
    if not ok:
        raise ValueError(message)


def resource(state):
    try:
        return state()
    except (OSError,AttributeError,ImportError):
        return None


def string_hashes(record):
    return {k:v.hex() if isinstance(v,bytes) else v for k,v in record.items()}


def freeze_sample(root,out):
    target=out/"sample.json"
    if target.exists():
        return sample.read(target)
    start=perf_counter()
    receipt=sample.source_receipt(root)
    with tempfile.TemporaryDirectory(dir=out) as scratch, duckdb.connect(config={
        "threads":1,"memory_limit":"384MB","preserve_insertion_order":"false","temp_directory":scratch
    }) as db:
        sample.candidates(db,root)
        frozen=sample.freeze(db)
    frozen["source"]=receipt
    frozen["selection_code_sha256"]=digest(Path(sample.__file__))
    save_json(target,frozen)
    save_json(out/"sampling_resources.json",dict(seconds=round(perf_counter()-start,3),
        peak_process_working_set_bytes=resource(peak_bytes),available_physical_bytes=resource(windows_memory),
        peak_spill_bytes=None))
    return frozen


def published(folder,key):
    if not folder.exists():
        return None
    check=sample.read(folder/"checkpoint.json")
    require(check["input_sha256"]==key,"Checkpoint fingerprint mismatch")
    require(set(check["outputs"])=={"chunks.parquet","outcomes.json"},"Invalid checkpoint inventory")
    verify_files(folder,check["outputs"])
    table=pq.ParquetFile(folder/"chunks.parquet")
    require(table.schema_arrow==core.SCHEMA and table.metadata.num_rows==check["chunks"],"Checkpoint schema/count mismatch")
    require(len(sample.read(folder/"outcomes.json"))==check["parents"],"Checkpoint parent count mismatch")
    return check


def publish(folder,key,produce):
    existing=published(folder,key)
    if existing:
        return False
    start=perf_counter()
    folder.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(dir=folder.parent) as temp:
        stage=Path(temp)/"partition"
        stage.mkdir()
        outcomes=[]
        count=0
        with pq.ParquetWriter(stage/"chunks.parquet",core.SCHEMA,compression="zstd") as writer:
            for chunks,outcome in produce():
                if chunks:
                    writer.write_table(pa.Table.from_pylist(chunks,schema=core.SCHEMA))
                    count+=len(chunks)
                outcomes.append(outcome)
        save_json(stage/"outcomes.json",outcomes)
        save_json(stage/"checkpoint.json",dict(input_sha256=key,parents=len(outcomes),chunks=count,
            outputs={p.name:digest(p) for p in sorted(stage.iterdir())},
            wall_seconds=round(perf_counter()-start,4),process_peak_bytes_so_far=resource(peak_bytes),
            available_physical_bytes=resource(windows_memory),
            observed_staging_bytes=sum(p.stat().st_size for p in stage.iterdir())))
        published(stage,key)
        os.rename(stage,folder)
    return True


def validate_chunks(chunks,spans,row,decision,counter,config,source_hash,inventory_hash):
    end=0
    seen=set()
    for i,(chunk,span) in enumerate(zip(chunks,spans,strict=True)):
        require(span.core_start==end and 0<=span.start<=end<span.end<=len(row["text"]),
                "Offsets, coverage or progress failed")
        body=row["text"][span.start:span.end]
        require(chunk["chunk_text"]==body and chunk["model_facing_text"]==(chunk["context_prefix"] or "")+body,
                "Source slice or model input differs")
        require(chunk["input_token_count"]==counter.count(chunk["model_facing_text"])<=config["input_cap"],
                "Assembled-input budget failed")
        if chunk["context_prefix"]:
            n=counter.count(chunk["context_prefix"],special=False)
            require(n<=32 and 4*n<=chunk["body_token_count"],"Context budget failed")
        repeated=counter.count(row["text"][span.start:span.core_start],special=False) if span.start<span.core_start else 0
        require(repeated<=(config["narrative_overlap_max"] if row["family"]=="narrative" else 0),"Overlap exceeded")
        require(chunk["chunk_id"]==core.chunk_id(chunk) and chunk["chunk_id"] not in seen
                and chunk["chunk_text_sha256"]==core.hash_text(body)
                and chunk["embedding_input_sha256"]==core.hash_text(chunk["model_facing_text"]),
                "Chunk identity or digest failed")
        require(chunk["ordinal"]==i and chunk["parent_occurrence_id"]==row["id"]
                and chunk["snapshot_sha256"].hex()==row["snapshot"]
                and chunk["article"]["page_id"]==row["page_id"] and chunk["article"]["revision"]==row["revision"]
                and chunk["article"]["source_url"]==row["source_url"]
                and chunk["source_text_ref"]["document_file_sha256"].hex()==source_hash
                and chunk["source_text_ref"]["prepared_text_sha256"]==core.hash_text(row["text"])
                and chunk["geography"]["evidence_ref"]==f"sqlite:sha256:{inventory_hash}:context:{row['page_id']}"
                and chunk["freshness"]==decision["freshness"],"Chunk provenance differs")
        end=span.end
        seen.add(chunk["chunk_id"])
    require(end==len(row["text"]),"Incomplete source")
    return end


def emit(item,row,decision,counter,cfg,source_hash,inventory_hash,baseline=None):
    outcome=dict(id=row["id"],source_url=row["source_url"],snapshot=row["snapshot"],revision=row["revision"],
                 source_partition=item["part"],family=row["family"],split=item["split"],strata=item["strata"],
                 eligibility=decision["eligibility"],characters=len(row["text"]),config=cfg["id"],
                 config_sha256=sha256(core.canonical(cfg)).hexdigest())
    if decision["eligibility"]!="index_eligible":
        return [],outcome|dict(status="not_admitted",reason=decision["reason"],chunks=[])
    outcome["unsplit_tokens"]=baseline if baseline is not None else counter.count(row["text"])
    if row["family"]=="narrative" and len(row["text"])==1:
        return [],outcome|dict(status="review_required",reason="one_code_point_narrative",chunks=[])
    cap=cfg["input_cap"]
    overlap=cfg["narrative_overlap_max"] if row["family"]=="narrative" else 0
    try:
        spans=core.split(row["text"],counter,cap,overlap)
    except core.BudgetError as error:
        return [],outcome|dict(status="blocked",reason=str(error),chunks=[])
    chunks=[]
    measures=[]
    for i,s in enumerate(spans):
        body=row["text"][s.start:s.end]
        rendered=core.render(body,row,cfg["variant"],counter,cap)
        chunk=core.make_chunk(row,decision,item["part"],source_hash,inventory_hash,i,s,counter,cfg,rendered)
        chunks.append(chunk)
        measures.append(dict(id=chunk["chunk_id"],start=s.start,end=s.end,core_start=s.core_start,boundary=s.boundary,
             repeated_chars=s.core_start-s.start,repeated_tokens=counter.count(row["text"][s.start:s.core_start],special=False)
             if s.core_start>s.start else 0,body_tokens=rendered[2],input_tokens=rendered[3],
             body_with_specials=counter.count(body),prefix_tokens=counter.count(rendered[0],special=False)
             if rendered[0] else 0,prefix_omissions=rendered[4],
             body_hash=chunk["chunk_text_sha256"].hex(),model_hash=chunk["embedding_input_sha256"].hex()))
    validate_chunks(chunks,spans,row,decision,counter,cfg,source_hash,inventory_hash)
    return chunks,outcome|dict(status="emitted",reason="complete_source_coverage",chunks=measures)


def metrics(rows):
    eligible=[p for p in rows if p["eligibility"]=="index_eligible"]
    emitted=[p for p in eligible if p["status"]=="emitted"]
    chunks=[c for r in rows for c in r["chunks"]]
    counts=Counter(r["status"] for r in rows)
    values=sorted(c["input_tokens"] for c in chunks)
    body_total=sum(c["body_tokens"] for c in chunks)
    chars=sum(p["characters"] for p in emitted)
    return dict(admission=dict(Counter(p["eligibility"] for p in rows)),eligible_parents=len(eligible),outcomes=counts,
        exceptions=dict(Counter(p["reason"] for p in eligible if p["status"]!="emitted")),
        emitted_parents=len(emitted),chunks=len(chunks),multiplication=len(chunks)/len(emitted) if emitted else None,
        chunks_per_eligible=len(chunks)/len(eligible) if eligible else None,
        split_parents_by_family=dict(Counter(p["family"] for p in emitted if len(p["chunks"])>1)),
        emitted_by_family=dict(Counter(p["family"] for p in emitted)),
        input_token_percentiles={str(q):values[round((len(values)-1)*q)] if values else None for q in (.5,.95,.99,1)},
        body_tokens=body_total,input_tokens=sum(values),
        net_context_tokens=sum(c["input_tokens"]-c["body_with_specials"] for c in chunks),
        prefix_tokens=sum(c["prefix_tokens"] for c in chunks),chunks_with_prefix=sum(c["prefix_tokens"]>0 for c in chunks),
        chunks_with_omissions=sum(bool(c["prefix_omissions"]) for c in chunks),
        prefix_omission_reasons=dict(Counter(reason for c in chunks for reason in c["prefix_omissions"])),
        overlap_chars=sum(c["repeated_chars"] for c in chunks),
        overlap_char_fraction=sum(c["repeated_chars"] for c in chunks)/chars if chars else None,
        overlap_tokens=sum(c["repeated_tokens"] for c in chunks),
        approximate_overlap_token_fraction=sum(c["repeated_tokens"] for c in chunks)/body_total if body_total else None,
        break_types=dict(Counter(c["boundary"] for c in chunks)),
        duplicate_chunk_text_excess=len(chunks)-len({c["body_hash"] for c in chunks}),
        duplicate_exact_input_excess=len(chunks)-len({c["model_hash"] for c in chunks}),
        source_coverage_failures=0,provenance_failures=0,budget_violations=0)


def example_tags(item,row,decision,chunks,outcome):
    tags=[]
    for label in ("short_listing","long_narrative","long_listing","graphemes","geographic_ambiguity","freshness"):
        if label in item["strata"]:
            tags.append(label)
    if any(c["repeated_chars"] for c in outcome["chunks"]):
        tags.append("overlap")
    if any(c["prefix_tokens"] for c in outcome["chunks"]):
        tags.append("prefix")
    if any(c["prefix_omissions"] for c in outcome["chunks"]):
        tags.append("prefix_omitted")
    if outcome["status"]=="review_required":
        tags.append("review_required")
    return tags


def run(root,out,asset):
    require(not out.is_relative_to(root),"Output must be separate from validated corpus")
    start=perf_counter()
    out.mkdir(parents=True,exist_ok=True)
    before=resource(windows_memory)
    frozen=freeze_sample(root,out)
    require(frozen.get("selection_code_sha256")==digest(Path(sample.__file__)),"Sample selection fingerprint differs")
    receipt=sample.source_receipt(root)
    require(json.loads(core.canonical(receipt))==frozen["source"],"Frozen sample source changed")
    design=sample.read(sample.DESIGN/"experiment_v1.json")
    profiles=design["profiles"]+[dict(id="structure-384-0",input_cap=384,narrative_overlap_max=0,long_listing_overlap_max=0)]
    counter=core.TokenCounter(asset)
    pins={p.name:digest(p) for p in sorted(REPO.glob("*.py"))}
    configs=[]
    for profile in sorted(profiles,key=lambda p:(p["input_cap"],p["narrative_overlap_max"])):
        for variant in design["context_experiment"]["variants"]:
            configs.append(profile | dict(id=profile["id"]+"--"+variant,variant=variant,contract="travelmind.chunk/1",
                renderer="literal-1",algorithm="structure-1",regex_version=version("regex"),
                tokenizer=string_hashes(counter.identity),prefix_cap=32,prefix_ratio=.25,
                core_code_sha256=pins["core.py"]))
    immutable=dict(sample_sha256=digest(out/"sample.json"),source=receipt["hashes"],inventory=receipt["inventory"],
                   tokenizer_path=str(asset),configurations=configs,code=pins,arrow=pa.__version__,
                   design={p.name:digest(p) for p in sorted(sample.DESIGN.glob("*.json"))})
    config_path=out/"effective_config.json"
    if config_path.exists():
        require(sample.read(config_path)==immutable,"Run config differs from the immutable checkpoint")
    else:
        save_json(config_path,immutable)
    cfg_hash=digest(config_path)
    progress_path=out/"progress.json"
    progress=sample.read(progress_path) if progress_path.exists() else dict(config_sha256=cfg_hash,completed=[],status="running")
    require(progress["config_sha256"]==cfg_hash,"Progress differs")
    if progress["status"]=="validated":
        verify_files(out,progress["outputs"])
    save_json(progress_path,progress)
    by_partition=defaultdict(list)
    require(len(frozen["records"])<=sample.LIMIT,"Pilot cap")
    for item in frozen["records"]:
        by_partition[item["part"]].append(item)
    examples=defaultdict(list)
    baselines={}
    for part,members in sorted(by_partition.items()):
        partition=sample.load_partition(root,part,members)
        source_hash=receipt["partitions"][part]["outputs"]["documents.parquet"]
        for item in members:
            row,decision=partition[item["id"]]
            if decision["eligibility"]=="index_eligible":
                baselines[item["id"]]=counter.count(row["text"])
        for cfg in configs:
            folder=out/cfg["id"]/f"partition-{part:04d}"
            key=sha256(core.canonical([cfg_hash,cfg["id"],part,source_hash])).hexdigest()
            def produce():
                for item in members:
                    row,decision=partition[item["id"]]
                    chunks,outcome=emit(item,row,decision,counter,cfg,source_hash,receipt["inventory"],baselines.get(item["id"]))
                    yield chunks,outcome
            publish(folder,key,produce)
            # Reuse persisted excerpts on resume, without regenerating chunks.
            values=sample.read(folder/"outcomes.json")
            docs={r["id"]:partition[r["id"]] for r in members}
            pending=[]
            by_id={r["id"]:r for r in members}
            for outcome in values:
                row,dec=docs[outcome["id"]]
                for label in example_tags(by_id[row["id"]],row,dec,None,outcome):
                    example_key=cfg["id"]+"/"+label
                    if len(examples[example_key])>=1:
                        continue
                    entry=dict(id=row["id"],title=row["title"],section=row["section_path"],revision=row["revision"],
                               source_url=row["source_url"],license=row["license"],status=outcome["status"],
                               prepared_excerpt=row["text"][:420],freshness=dec["freshness"],geography=dec["geography"],
                               reason=outcome["reason"],spans=outcome["chunks"][:2])
                    examples[example_key].append(entry)
                    pending.append(entry)
            if pending:
                table=pq.read_table(folder/"chunks.parquet",columns=["parent_occurrence_id","ordinal","model_facing_text"],
                                    filters=[("parent_occurrence_id","in",sorted({x["id"] for x in pending}))])
                previews=defaultdict(list)
                for chunk in table.to_pylist():
                    if chunk["ordinal"]<2:
                        previews[chunk["parent_occurrence_id"]].append(chunk["model_facing_text"][:420])
                for entry in pending:
                    entry["model_excerpts"]=previews[entry["id"]]
        if part not in progress["completed"]:
            progress["completed"].append(part)
            save_json(progress_path,progress)
    expected={i["id"] for i in frozen["records"]}
    report={}
    for cfg in configs:
        folders=sorted((out/cfg["id"]).glob("partition-*"))
        values=[p for f in folders for p in sample.read(f/"outcomes.json")]
        require(len(values)==len(expected) and {r["id"] for r in values}==expected and
                {f.name for f in folders}=={f"partition-{i:04d}" for i in by_partition},"Outcomes do not reconcile")
        chunk_ids=[c["id"] for p in values for c in p["chunks"]]
        require(len(set(chunk_ids))==len(chunk_ids),"Global chunk ID collision")
        checkpoints=[sample.read(f/"checkpoint.json") for f in folders]
        report[cfg["id"]]=dict(all=metrics(values),
            representative=metrics([r for r in values if any(s.startswith("representative_") for s in r["strata"])]),
            challenge=metrics([r for r in values if any(not s.startswith(("representative_","control_")) for s in r["strata"])]),
            splits={s:metrics([r for r in values if r["split"]==s]) for s in ("development","validation")},
            length_bands={family:{label:metrics([r for r in values if r["family"]==family and lo<=r["characters"]<hi])
                for label,lo,hi in (("short",0,128),("middle",128,1024),("long",1024,10**9))}
                for family in ("narrative","listing")},
            resources=dict(partition_processing_seconds=round(sum(c["wall_seconds"] for c in checkpoints),3),
                peak_process_working_set_bytes_so_far=max((c["process_peak_bytes_so_far"] or 0 for c in checkpoints)) or None,
                peak_observed_partition_staging_bytes=max(c["observed_staging_bytes"] for c in checkpoints),
                output_bytes=sum(p.stat().st_size for f in folders for p in f.iterdir())))
    save_json(out/"metrics.json",report)
    save_json(out/"unsplit.json",dict(parents=len(baselines),total_input_tokens=sum(baselines.values()),
        over_cap={str(cap):sum(n>cap for n in baselines.values()) for cap in (256,384,512)},tokens_by_parent=baselines))
    save_json(out/"review.json",dict(status="pending_independent_review",examples=examples))
    save_json(out/"validation.json",dict(validated=True,configs=len(configs),parents=len(expected),
        admitted=len(baselines),eligible_outcome_reconciliation=True,budget_violations=0,provenance_failures=0,
        coverage_failures=0,blocking_by_profile={k:v["all"]["outcomes"].get("blocked",0) for k,v in report.items()}))
    save_json(out/"resources.json",dict(wall_seconds=round(perf_counter()-start,3),
        process_peak_working_set_bytes=resource(peak_bytes),available_memory_start_bytes=before,
        available_memory_end_bytes=resource(windows_memory),
        output_bytes=sum(p.stat().st_size for p in out.rglob("*") if p.is_file()),peak_sampling_spill_bytes=None))
    progress.update(status="validated",outputs={p.name:digest(p) for p in sorted(out.glob("*.json"))
                    if p.name!="progress.json"},pending=["independent human review","final tokenizer compatibility"])
    save_json(progress_path,progress)


def main():
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--asset",type=Path,default=ASSET)
    cli.add_argument("--output",type=Path,default=OUT)
    args=cli.parse_args()
    run(SOURCE.resolve(),args.output.resolve(),args.asset.resolve())


if __name__=="__main__":
    main()

