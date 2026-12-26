"""Offline lexical build, validation, literal search and technical benchmark."""

import argparse
from dataclasses import asdict
import heapq
import json
from pathlib import Path
import shutil
from time import perf_counter

import numpy as np

from evaluation.corpus_pilot.source import save_json
from evaluation.exact_retrieval import store as exact
from . import index, retrieval

require = index.require


def cached_queries():
    from evaluation.batch_embedding.planner import closeout
    base=closeout.run.frozen.base
    receipt=index.read(base.RESULTS/"hosted-structure-384-0--literal_header-vectors.json")
    root=base.RESULTS/"vectors"/exact.MODEL
    require(receipt["model_fingerprint"]==exact.MODEL,"Cached query model differs")
    for row in receipt["development_queries"]:
        probe=f"{row['intent']}/{row['language']}"
        if probe not in ("D01/en","D08/he"):
            continue
        shard,i=row["location"]
        path=root/shard/"vectors.npy"
        pin=index.read(path.with_name("receipt.json"))
        require(pin["model"]==exact.MODEL and pin["keys"][i]==row["key"]
                and index.digest(path)==pin["sha256"],"Cached query receipt differs")
        yield probe,np.load(path,mmap_mode="r")[i].copy()


def reference(adapter,query,k):
    """Independent cosine arithmetic over the explicit allowed keys."""
    vector=query.astype(np.float64)
    vector/=np.linalg.norm(vector)
    def scores():
        for keys,chunk in adapter.scoped_blocks(1024):
            arr=chunk.astype(np.float64)
            cosine=(arr*vector).sum(axis=1)/np.sqrt((arr*arr).sum(axis=1))
            yield from zip(keys,cosine,strict=True)
    return heapq.nsmallest(k,scores(),key=lambda p:(-p[1],p[0]))


def benchmark():
    path=index.OUT/"benchmark.json"
    if path.exists():
        return index.read(path)
    index.resource(index.OUT)
    starting_ram=exact.windows_memory()
    initial_free_disk=shutil.disk_usage(index.OUT).free
    begin=perf_counter()
    with exact.Store() as reader,retrieval.Retrieval(reader) as channels:
        setup=perf_counter()-begin
        lexical,dense=[],[]

        def lexical_probe(text,kind,phrase=False):
            start=perf_counter()
            hits=channels._lexical_hits(text,k=10,phrase=phrase,max_per_input=1)
            elapsed=perf_counter()-start
            start=perf_counter()
            candidates=[channels._candidate(r,rank,score,"lexical",reason,geo)
                        for r,rank,score,reason,geo in hits]
            metadata=perf_counter()-start
            lexical.append(dict(query=text,case=kind,phrase=phrase,search_seconds=elapsed,metadata_seconds=metadata,
                                returned=len(candidates),top_chunk_ids=[c.chunk_id for c in candidates]))
            return candidates

        for text,kind,phrase in (
            ("museum","common",False),
            ("Wadi Rum","named attraction",True),
            ("Grand Egyptian Museum","exact phrase",True),
            ("Sächsische Schweiz","rare",True),
            ("ירושלים","Hebrew",False),
            ("Москва","Russian",False),
            ("zqxv957travelmindnomatch","no match",False),
            ("museum","warm repeat",False),
        ):
            hits=lexical_probe(text,kind,phrase)
            if kind=="no match":
                require(not hits,"Unexpected no-match probe result")
            elif kind in ("named attraction","exact phrase"):
                require(hits,"Expected exact corpus phrase is missing")
        old=index.read(exact.OUT/"benchmark.json")
        queries=dict(cached_queries())
        require(len(queries)==2,"Technical probe coverage differs")
        for kind, kwargs, probe in (
            ("broad_country",{"country":"GB"},"D01/en"),
            ("selective_settlement",{"settlement":"2988507"},"D08/he"),
        ):
            index.resource(index.OUT)
            start=perf_counter()
            channels.scope(retrieval.page_scope(reader,channels,**kwargs))
            scope_time=perf_counter()-start
            lexical_probe("museum",kind)
            start=perf_counter()
            hits,coverage=channels.dense_hits(queries[probe],exact.MODEL,k=10)
            search=perf_counter()-start
            start=perf_counter()
            evidence=channels.expand_dense(hits,k=10,max_per_input=1)
            materialization=perf_counter()-start
            require(hits and len(hits)==len(evidence) and
                    all(channels.db.execute("select 1 from allowed where chunk_id=?",[c.chunk_id]).fetchone()
                        for c in evidence),"Scoped result leaked an ineligible occurrence")
            correct=reference(channels,queries[probe],10)
            require([h.key for h in hits]==[x[0] for x in correct]
                    and np.allclose([h.score for h in hits],[x[1] for x in correct],rtol=0,atol=1e-12),
                    "Scoped cosine disagrees with independent arithmetic")
            prior=next(r for r in old["runs"] if r["probe"]==probe and r["block_rows"]==4096)
            dense.append(dict(scope=kind,context=kwargs,probe=probe,scope_setup_seconds=scope_time,
                              search_seconds=search,materialization_seconds=materialization,**coverage,
                              reference_unfiltered_seconds=prior["seconds"],exact_rank_verified=True,
                              eligible_only=True,returned=len(evidence)))
    warm=[x["search_seconds"] for x in lexical[1:8]]
    receipt=index.verify()
    result=dict(status="technical_only",initialization_seconds=setup,first_access_seconds=lexical[0]["search_seconds"],
                cache_controlled=False,warm_median_seconds=float(np.median(warm)),warm_observed_max_seconds=max(warm),
                metadata_median_seconds=float(np.median([x["metadata_seconds"] for x in lexical])),
                lexical_queries=lexical,scoped_dense=dense,peak_process_bytes=index.peak_bytes(),
                starting_available_ram_bytes=starting_ram,available_ram_bytes=exact.windows_memory(),
                starting_free_disk_bytes=initial_free_disk,index_bytes=receipt["database_bytes"],
                read_adapter_sha256=index.digest(Path(retrieval.__file__)),
                completion_sha256=index.digest(index.OUT/"completion.json"))
    save_json(path,result)
    return result


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command",choices=("build","resume","verify","search","benchmark"))
    parser.add_argument("--query",default="")
    parser.add_argument("--phrase",action="store_true")
    parser.add_argument("--k",type=int,default=10)
    parser.add_argument("--allowed",type=Path,help="JSON Lines with explicit AllowedOccurrence fields")
    args=parser.parse_args()
    if args.command in ("build","resume"):
        result=index.build()
    elif args.command=="verify":
        result=index.verify()
    elif args.command=="benchmark":
        result=benchmark()
    else:
        with exact.Store() as reader,retrieval.Retrieval(reader) as channels:
            if args.allowed:
                with args.allowed.open(encoding="utf-8-sig") as rows:
                    channels.scope(retrieval.AllowedOccurrence(**json.loads(line)) for line in rows if line.strip())
            result=[asdict(row) for row in channels.lexical(args.query,k=args.k,phrase=args.phrase)]
    print(json.dumps(result,indent=2,ensure_ascii=False))


if __name__=="__main__":
    main()
