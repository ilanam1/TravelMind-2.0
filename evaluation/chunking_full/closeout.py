"""Read-only chunk audit and exact document input inventory. No provider interface."""
from collections import Counter
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from time import perf_counter

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq

from evaluation.chunking_pilot import sample
from evaluation.chunking_readiness.embedding_r3.runner import batches, input_key
from evaluation.corpus_full.closeout import isolation, rows
from . import run

FULL = Path("C:/TravelMindBuilds/wikivoyage-chunks-cl100k-v1")
OUT = Path(__file__).resolve().parent / "closeout_v1"
MODEL = "74ceec4931c8c0152f5ecf76bf0f6a049c03987e26c3dd977003f165b062227e"
read, digest, require = sample.read, run.digest, run.require


def integrity():
    configuration = read(FULL/"run.json")
    config_sha = digest(FULL/"run.json")
    validation = read(FULL/"validation.json")
    progress = read(FULL/"progress.json")
    require(configuration["scope"] == validation["scope"] == "full"
            and configuration["source"] == str(run.SOURCE.resolve()) and configuration["destination"] == str(FULL.resolve())
            and configuration["runner_sha256"] == digest(Path(run.__file__))
            and validation["run_sha256"] == progress["run_sha256"] == config_sha
            and progress["status"] == validation["status"] == "validated"
            and configuration["partitions"] == list(range(64)), "Full-build pins differ")
    pin = read(FULL/"source_fingerprints.json")
    ref = sample.source_receipt(run.SOURCE)
    require(digest(FULL/"source_fingerprints.json") == configuration["source_fingerprints_sha256"]
            and all(pin[key] == ref[key] for key in ("snapshot", "hashes", "inventory"))
            and pin["partitions"] == {str(k): v for k,v in ref["partitions"].items()}, "Source receipt differs")
    names = {f"partition-{i:04d}" for i in range(64)}
    require(names == progress["completed"].keys() == {p.name for p in FULL.glob("partition-*")}, "Partition coverage differs")
    sizes, eligibility, metrics = Counter(), Counter(), Counter()
    maximum = 0
    for name, expected in progress["completed"].items():
        require(digest(FULL/name/"checkpoint.json") == expected, f"Changed checkpoint: {name}")
        i = int(name.split("-")[1])
        key = run.sha256(run.core.canonical([config_sha, pin["partitions"][str(i)]])).hexdigest()
        check = run.checkpoint(FULL/name,key)
        sizes.update(check["rows"])
        eligibility.update(check["upstream"])
        metrics.update({k:v for k,v in check["metrics"].items() if k != "max_input_tokens"})
        maximum = max(maximum,check["metrics"]["max_input_tokens"])
    metrics["max_input_tokens"] = maximum
    require(dict(metrics) == validation["metrics"] and dict(eligibility) == validation["upstream_eligibility"]
            and sizes["chunks.parquet"] == validation["independent_chunk_ids"]
            and sizes["outcomes.parquet"] == validation["parents"], "Saved totals disagree")
    candidate, evaluation = run.history()
    require(evaluation == read(FULL/"evaluation_fingerprints.json")
            and configuration["policy"] == candidate["chunk_config"] and configuration["model"] == candidate["model"]
            and configuration["policy"]["model"] == MODEL, "Frozen policy or evaluation history differs")
    return dict(validation=validation, fingerprint=config_sha, checkpoint_sha256=progress["completed"],
                full_resources=read(FULL/"full-build_resources.json"), validation_resources=read(FULL/"validate_resources.json"),
                source_sha256=digest(FULL/"source_fingerprints.json"), evaluation_files=len(evaluation),
                protected=isolation())


def pilot_vectors():
    base = run.frozen.base
    accepted = {}
    for path in sorted(base.RESULTS.glob("hosted*-vectors.json")):
        manifest = read(path)
        require(manifest["model_fingerprint"] == MODEL, "Unexpected pilot model")
        store = base.VectorStore(base.RESULTS/"vectors"/MODEL, MODEL, 1536)
        require(all(store.shards[k] == v for k,v in manifest["shards"].items()), "Pilot shard receipt mismatch")
        chunks = {c["chunk_id"]:c for c in pq.read_table(base.RESULTS/manifest["provenance_parquet"]).to_pylist()}
        for row in manifest["chunks"]:
            c = chunks[row["chunk_id"]]
            text = c["model_facing_text"]
            key = input_key(MODEL, "document", text)
            require(store.index[key] == (row["shard"],row["vector_row"]) and key == row["key"]
                    and row["input_sha256"] == run.core.hash_text(text).hex()
                    and c["parent_occurrence_id"] == row["parent_occurrence_id"]
                    and row["shard"] in manifest["shards"], "Pilot vector mapping differs")
            value = (text, row["shard"], row["vector_row"])
            require(key not in accepted or accepted[key] == value, "Conflicting pilot vector mapping")
            accepted[key] = value
    return accepted


def grouped(db):
    db.execute("""create table units as select hex(embedding_input_sha256) as body_hash,
        min(chunk_id) as representative_chunk_id, arg_min(source_partition,chunk_id) as source_partition,
        min(input_token_count) as tokens, max(input_token_count) as max_tokens, count(*) as occurrences
        from chunks group by 1""")
    require(db.execute("""select count(*) from chunks where lower(hex(embedding_input_sha256)) != sha256(model_facing_text)
            or input_token_count not between 1 and 384""").fetchone()[0] == 0, "Input bytes or token bounds fail")
    require(db.execute("select count(*) from units where tokens != max_tokens").fetchone()[0] == 0,
            "Exact input token counts conflict")
    require(not db.execute("""select u.body_hash from units u join chunks c
            on u.body_hash=hex(c.embedding_input_sha256) where u.occurrences>1
            group by 1 having min(c.model_facing_text)!=max(c.model_facing_text) limit 1""").fetchall(),
            "SHA-256 collision between distinct input bytes")
    db.execute("""create table inventory as select u.* exclude(max_tokens), lower(u.body_hash) as input_sha256,
        sha256(to_json(list_value(?, 'document', lower(u.body_hash)))) as input_key
        from units u""", [MODEL])
    n, keys = db.execute("select count(*), count(distinct input_key) from inventory").fetchone()
    require(n == keys, "Input-key collision")


def encoded(value):
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def staging(db):
    partitions = [r[0] for r in db.execute("select distinct source_partition from inventory order by 1").fetchall()]

    def stream():
        for part in partitions:
            cursor = db.execute("""select i.input_key,c.model_facing_text,i.tokens from inventory i join chunks c
                on i.representative_chunk_id=c.chunk_id and i.source_partition=c.source_partition
                left join reuse r on i.input_key=r.input_key where i.source_partition=? and c.source_partition=?
                and r.input_key is null order by i.input_key""", [part,part])
            while page := cursor.fetchmany(256):
                yield from page

    jobs = []
    inputs = size = requests = 0
    total_bytes = count = 0
    for batch in batches(stream(),128,25_000):
        payload = {"custom_id": f"emb-{count:06}", "method": "POST", "url": "/v1/embeddings",
                   "body": {"model": "text-embedding-3-small", "dimensions": 1536, "encoding_format": "base64",
                            "input": [r[1] for r in batch]}}
        n = encoded(payload)+1
        if inputs+len(batch)>45_000 or size+n>100_000_000:
            jobs.append(dict(inputs=inputs, requests=requests, jsonl_bytes=size))
            inputs = size = requests = 0
        inputs += len(batch)
        size += n
        requests += 1
        count += 1
        total_bytes += n
    if requests:
        jobs.append(dict(inputs=inputs, requests=requests, jsonl_bytes=size))
    return count, total_bytes, jobs


def profile(db):
    db.execute("create table areas (page varchar, resolved boolean, unresolved boolean)")
    inventory = run.SOURCE/"inventory/source.sqlite"
    with closing(sqlite3.connect(inventory.resolve().as_uri()+"?mode=ro", uri=True)) as conn:
        cursor = conn.execute("select id,payload from context order by id")
        while page := cursor.fetchmany(1024):
            records = []
            for key, payload in page:
                edges = json.loads(payload)["parent_page_relationships"]
                records.append((key,any(e["disposition"] == "resolved" for e in edges),
                                any(e["disposition"] != "resolved" for e in edges)))
            data = pa.Table.from_pylist([dict(page=k,resolved=r,unresolved=u) for k,r,u in records])
            db.register("area_batch",data)
            db.execute("insert into areas select * from area_batch")
            db.unregister("area_batch")
    q = """select family,count(*) chunks,count(distinct parent_occurrence_id) parents,
            quantile_disc(input_token_count,[0,.25,.5,.75,.9,.95,.99,1]) input_tokens,
            quantile_disc(body_token_count,[0,.25,.5,.75,.9,.95,.99,1]) body_tokens,
            count(context_prefix) with_header,sum(input_token_count-body_token_count) header_tokens,
            count(catalog_id) catalog_linked,count(*) filter (where len(freshness.source_flags)>0) flagged,
            count(*) filter (where freshness.possible_dated_numerical_claim) dated_numbers,
            count(*) filter (where freshness.independently_verified_live) live_verified,
            count(*) filter (where article.page_id is null or article.revision is null or article.source_url is null
                or article.license is null or article.attribution is null or geography.evidence_ref is null
                or article.raw_section_sha256 is null or source_text_ref.prepared_text_sha256 is null) missing_provenance,
            count(*) filter (where geography.evidence_ref != concat(?,article.page_id)) wrong_geo_reference,
            count(*) filter (where geography.scope='settlement' and geography.direct_disposition='accepted'
                and geography.direct_geonameid is not null and not geography.country_conflict) direct_settlement,
            count(geography.country_context_code) country_code,
            count(*) filter (where geography.country_context_disposition='corroborated_claim' and
              not geography.country_conflict and geography.country_context_code is not null) corroborated_country,
            count(*) filter (where len(geography.point_country_codes)>0) point_evidence,
            count(geography.district_parent_settlement) district_parent,
            count(*) filter (where a.resolved) resolved_tourism_parent,
            count(*) filter (where a.unresolved) unresolved_tourism_edge,
            count(*) filter (where geography.country_conflict) conflicting_country,
            count(*) filter (where geography.direct_disposition='ambiguous') ambiguous_direct,
            count(*) filter (where geography.direct_disposition='unresolved') unresolved_direct,
            count(*) filter (where a.page is null) missing_page_context
            from chunks c left join areas a on c.article.page_id=a.page group by grouping sets ((family),()) order by family"""
    cur = db.execute(q,[f"sqlite:sha256:{digest_pin()}:context:"])
    keys = [d[0] for d in cur.description]
    family = [dict(zip(keys,row)) for row in cur.fetchall()]
    require(all(not (r["missing_provenance"] or r["wrong_geo_reference"] or r["missing_page_context"]
                     or r["live_verified"]) for r in family), "Chunk provenance or geographic evidence differs")
    parents = rows(db,"""select family,n chunks_per_parent,count(*) parents from (
        select family,parent_occurrence_id,count(*) n from chunks group by 1,2) group by 1,2 order by 1,2""")
    distribution = rows(db,"""select geography.scope as "scope",geography.direct_disposition as direct_disposition,
        geography.country_context_disposition as country_disposition,count(*) chunks from chunks group by 1,2,3 order by 1,2,3""")
    freshness = rows(db,"""select freshness.content_class content_class,freshness.current_claim_policy current_claim_policy,
        count(*) chunks from chunks group by 1,2 order by 1,2""")
    quality = {}
    for label, predicate, ordering in (
        ("ordinary_narrative","family='narrative' and input_token_count between 70 and 110","chunk_id"),
        ("short_listing","family='listing' and input_token_count<=12","chunk_id"),
        ("long_continuation","ordinal>0","ordinal desc,chunk_id"),
        ("direct_geo","geography.direct_geonameid is not null","chunk_id"),
        ("geo_conflict","geography.country_conflict","chunk_id"),
        ("ambiguous_geo","geography.direct_disposition='ambiguous'","chunk_id"),
        ("freshness","len(freshness.source_flags)>0","chunk_id"),
        ("unlinked_listing","family='listing' and catalog_id is null","chunk_id"),
    ):
        quality[label] = rows(db,f"""select chunk_id,parent_occurrence_id,family,ordinal,input_token_count,body_start_cp,
            body_end_cp,article.title title,article.page_id page_id,article.revision revision,article.source_url source_url,
            article.section_path section_path,geography,freshness,catalog_id,left(chunk_text,360) excerpt from chunks
            where {predicate} order by {ordering} limit 2""")
    return dict(percentiles=[0,25,50,75,90,95,99,100], by_family=family,
                fragmentation=parents, geography_distribution=distribution, freshness=freshness), quality


def digest_pin():
    return read(FULL/"source_fingerprints.json")["inventory"]


def main():
    start = perf_counter()
    OUT.mkdir(exist_ok=True)
    require(not (OUT/"progress.json").exists(), "Closeout already published; preserve its receipts")
    audit = integrity()
    run.pin(OUT/"integrity.json", audit)
    pilot = pilot_vectors()
    with (TemporaryDirectory(prefix=".work-", dir=OUT) as temp,
          duckdb.connect(str(Path(temp)/"audit.duckdb"), config={"threads":1,"memory_limit":"256MB",
                       "preserve_insertion_order":"false","temp_directory":temp}) as db):
        db.read_parquet(str(FULL/"partition-*"/"chunks.parquet")).create_view("chunks")
        db.read_parquet(str(FULL/"partition-*"/"outcomes.parquet")).create_view("outcomes")
        grouped(db)
        hold_data = read(run.frozen.base.RESULTS/"fragment_disposition_v2.json")
        held = rows(db,"select id,revision,eligibility,status,characters from outcomes where status='held' order by id")
        require({r["id"] for r in held} == {r["occurrence_id"] for r in hold_data["occurrences"]}
                and all(r["eligibility"]=="index_eligible" and r["characters"]==1 for r in held), "Held outputs differ")
        db.execute("create table pilot(input_key varchar, payload varchar, shard varchar, vector_row bigint)")
        db.executemany("insert into pilot values (?,?,?,?)", [(k,*v) for k,v in pilot.items()])
        db.execute("""create table reuse as select i.input_key,i.input_sha256,i.tokens,i.occurrences,
            p.shard,p.vector_row,c.model_facing_text=p.payload as exact
            from inventory i join pilot p using(input_key) join chunks c on c.chunk_id=i.representative_chunk_id""")
        require(not db.execute("select count(*) from reuse where not exact").fetchone()[0],
                "Pilot/full hash mapping has different input bytes")
        full_count, unique, unique_tokens = db.execute("select sum(occurrences),count(*),sum(tokens) from inventory").fetchone()
        reused, reused_tokens, reused_occurrences = db.execute("select count(*),sum(tokens),sum(occurrences) from reuse").fetchone()
        metrics = audit["validation"]["metrics"]
        require(full_count==metrics["chunks"] and full_count-unique==audit["validation"]["exact_reusable_inputs"],
                "Inventory totals differ from validated corpus")
        missing, tokens = unique-reused, unique_tokens-reused_tokens
        requests,jsonl,jobs = staging(db)
        require(sum(job["inputs"] for job in jobs)==missing, "Request plan omissions")
        corpus, quality = profile(db)
        run.pin(OUT/"profile.json",corpus)
        run.pin(OUT/"quality_sample.json",quality)
        for name, sql in {
            "unique_inputs": """select i.input_key,i.input_sha256,i.representative_chunk_id,i.source_partition,i.tokens,i.occurrences,
                    r.shard as pilot_shard,r.vector_row as pilot_vector_row from inventory i left join reuse r using(input_key) order by i.input_key""",
            "chunk_mapping": """select c.chunk_id,c.parent_occurrence_id,c.source_partition,i.input_key from chunks c
                    join inventory i on hex(c.embedding_input_sha256)=i.body_hash order by c.chunk_id""",
        }.items():
            target=OUT/f"{name}.parquet"
            staged=Path(temp)/target.name
            db.execute(f"COPY ({sql}) TO ? (FORMAT PARQUET,COMPRESSION ZSTD)",[str(staged)])
            staged.replace(target)
    mapping = {p.name:dict(sha256=digest(p),bytes=p.stat().st_size,rows=pq.ParquetFile(p).metadata.num_rows)
               for p in OUT.glob("*.parquet")}
    require(mapping["unique_inputs.parquet"]["rows"]==unique and mapping["chunk_mapping.parquet"]["rows"]==full_count,
            "Exported inventory coverage differs")
    run.pin(OUT/"embedding_inventory.json",dict(model="text-embedding-3-small",model_fingerprint=MODEL,dimensions=1536,
        role="document",snapshot=sample.SNAPSHOT,chunk_occurrences=full_count,unique_inputs=unique,
        duplicate_inputs=full_count-unique,unique_input_tokens=unique_tokens,
        tokens_saved_by_exact_dedup=metrics["tokens"]-unique_tokens,missing_inputs=missing,missing_tokens=tokens,
        total_vector_f32_bytes=unique*6144,new_vector_f32_bytes=missing*6144, mappings=mapping))
    run.pin(OUT/"vector_reuse.json",dict(verified_pilot_document_inputs=len(pilot),reusable_inputs=reused,
        reusable_tokens=reused_tokens,reusable_chunk_occurrences=reused_occurrences,
        excluded_roles=["query"], exact_input_bytes_verified=True))
    run.pin(OUT/"execution_plan.json",dict(decision="READY_FOR_IMPLEMENTATION",dispatch_authorized=False,
        preferred="batch_api",approved_blind_candidate="FAIL",expected_tokens=tokens,standard_requests=requests,
        batch_jobs=jobs,batch_request_jsonl_bytes=jsonl, standard_request_bytes_excluding_jsonl_envelope="same order of magnitude",
        output_base64_payload_bytes=missing*8192,planning_output_jsonl_bytes=missing*(8192+512),
        embedding_requests_per_line=dict(max_inputs=128,max_tokens=25_000),price_status="planning_only",
        standard_usd=round(tokens*.02/1e6,8),batch_usd=round(tokens*.01/1e6,8),
        standard_retry_ceiling_usd=round(tokens*.04/1e6,8),batch_retry_ceiling_usd=round(tokens*.02/1e6,8),
        retry_inclusive_tokens=2*tokens,retry_inclusive_requests=2*requests,retry_inclusive_max_jobs=2*len(jobs),
        proposed_minimum_free_disk_bytes=20*run.GIB,proposed_minimum_available_ram_bytes=run.GIB,
        blockers=["Stage 6.6C implementation and tests", "current official price and provider limits verification",
                  "explicit owner dispatch and spend approval", "resource preflight at execution"]))
    require(integrity()["checkpoint_sha256"]==audit["checkpoint_sha256"], "Full chunk outputs changed")
    run.pin(OUT/"progress.json",dict(status="complete",full_chunk_preparation="PASS",embedding_implementation="READY",
        blind_retrieval="FAIL",provider_dispatch=False,elapsed_seconds=perf_counter()-start,
        peak_working_set_bytes=run.pilot.resource(run.pilot.peak_bytes),
        artifacts={p.name:digest(p) for p in sorted(OUT.iterdir()) if p.is_file()}))
    print(f"{full_count} chunks, {unique} unique inputs, {reused} reused, {missing} missing, {tokens} missing tokens")


if __name__=="__main__":
    main()
