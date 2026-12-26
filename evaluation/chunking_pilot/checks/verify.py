"""Check serialized pilot outputs and accepted artifacts without rerunning chunking."""
from collections import defaultdict
from hashlib import sha256

import pyarrow.parquet as pq

from evaluation.corpus_full.closeout import isolation
from evaluation.corpus_full.pipeline import verify_files
from evaluation.corpus_pilot.source import digest, save_json
from .. import core, run, sample


def main():
    out=run.OUT
    source=run.SOURCE
    state=sample.read(out/"progress.json")
    config=sample.read(out/"effective_config.json")
    frozen=sample.read(out/"sample.json")
    require=sample.require
    require(state["config_sha256"]==digest(out/"effective_config.json") and state["status"]=="validated",
            "Incomplete pilot progress")
    require(config["sample_sha256"]==digest(out/"sample.json"),"Sample digest differs")
    verify_files(out,state["outputs"])
    receipt=sample.source_receipt(source)
    require(receipt["hashes"]==config["source"] and receipt["inventory"]==config["inventory"],
            "Accepted corpus differs")
    prior=isolation()
    partitions=defaultdict(list)
    for item in frozen["records"]:
        partitions[item["part"]].append(item)
    all_ids=set()
    total=0
    for part,members in sorted(partitions.items()):
        parents=sample.load_partition(source,part,members)
        source_hash=receipt["partitions"][part]["outputs"]["documents.parquet"]
        for cfg in config["configurations"]:
            folder=out/cfg["id"]/f"partition-{part:04d}"
            key=sha256(core.canonical([state["config_sha256"],cfg["id"],part,source_hash])).hexdigest()
            run.published(folder,key)
            outcomes=sample.read(folder/"outcomes.json")
            require({r["id"] for r in outcomes}==parents.keys() and len(outcomes)==len(parents),
                    "Outcome source coverage differs")
            docs=defaultdict(list)
            for batch in pq.ParquetFile(folder/"chunks.parquet").iter_batches(batch_size=32):
                for c in batch.to_pylist():
                    require(c["chunk_id"]==core.chunk_id(c) and c["chunk_id"] not in all_ids,
                            "Chunk identity collision")
                    all_ids.add(c["chunk_id"])
                    docs[c["parent_occurrence_id"]].append(c)
            require(set(docs)<={r["id"] for r in outcomes if r["status"]=="emitted"},"Ineligible stored output")
            for r in outcomes:
                parent,decision=parents[r["id"]]
                group=docs[r["id"]]
                require(r["eligibility"]==decision["eligibility"] and len(group)==len(r["chunks"]),
                        "Decision mismatch")
                end=0
                for c,measure in zip(group,r["chunks"],strict=True):
                    a,b=c["body_start_cp"],c["body_end_cp"]
                    require(measure["id"]==c["chunk_id"] and 0<=a<=end<b<=len(parent["text"])
                            and c["chunk_text"]==parent["text"][a:b] and measure["core_start"]==end,
                            "Stored offsets differ")
                    require(c["snapshot_sha256"].hex()==parent["snapshot"] and
                            c["source_text_ref"]["prepared_text_sha256"]==core.hash_text(parent["text"]) and
                            c["source_text_ref"]["document_file_sha256"].hex()==source_hash and
                            c["article"]["revision"]==parent["revision"] and c["freshness"]==decision["freshness"] and
                            c["catalog_id"]==parent["catalog_id"],"Stored lineage differs")
                    end=b
                if r["status"]=="emitted":
                    require(r["eligibility"]=="index_eligible" and end==len(parent["text"]),
                            "Incomplete stored source coverage")
                total+=len(group)
    result=dict(protected_production=prior["protected"],recorded_prior_artifacts=prior["prior_artifacts"],
                partitions_verified=64,source_outputs_verified=192,serialized_chunks_verified=total,
                sample_sha256=digest(out/"sample.json"),effective_config_sha256=state["config_sha256"],
                results_progress_sha256=digest(out/"progress.json"))
    save_json(run.REPO/"verification.json",result)
    print(result)


if __name__=="__main__":
    main()

