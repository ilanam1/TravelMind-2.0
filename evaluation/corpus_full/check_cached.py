"""Compare a bounded cached run against the accepted pilot at identical scope."""
import argparse
import json
from pathlib import Path
import sqlite3
from contextlib import closing

import pyarrow.parquet as pq

from evaluation.corpus_pilot.source import BASE, ROOT, digest, save_json
from .pipeline import read_json


def required(condition,message):
    if not condition:
        raise ValueError(message)


def verify(run):
    manifest = read_json(run/"validated_manifest.json")
    required(manifest["scope"]=="cached_pilot","Parity check only supports cached pilot runs")
    protected = read_json(BASE/"baseline.json")["sha256"]
    prior = read_json(BASE/"r3/prior_fingerprints.json")
    r3 = BASE/"r3/results"
    r3_checkpoint = read_json(r3/"progress.json")
    extra = {(r3/name).relative_to(ROOT).as_posix():checksum
             for name,checksum in r3_checkpoint["outputs"].items()}
    for path,checksum in (protected | prior | extra).items():
        required(digest(ROOT/path)==checksum,f"Accepted source or output changed: {path}")
    expected_docs = {}
    for family in ("narrative","listing"):
        for row in pq.read_table(BASE/"r1/documents"/(family+".parquet")).to_pylist():
            expected_docs[row["id"]]=row
    expected_decisions={}
    with (r3/"decisions.jsonl").open(encoding="utf8") as f:
        for line in f:
            decision=json.loads(line)
            expected_decisions[decision["id"]]=decision
    expected_context=read_json(BASE/"r2/results/page_context.json")
    with closing(sqlite3.connect((run/"inventory/source.sqlite").as_uri()+"?mode=ro",uri=True)) as db:
        actual_context={key:json.loads(payload) for key,payload in db.execute("select id,payload from context")}
    required(actual_context==expected_context,"R2 geographic context differs on equivalent scope")
    seen,decisions=set(),set()
    for partition in sorted(run.glob("partition-*")):
        for doc in pq.read_table(partition/"documents.parquet").to_pylist():
            key=doc["id"]
            required(key not in seen and doc==expected_docs.get(key),f"R1 prepared record differs: {key}")
            seen.add(key)
        for row in pq.read_table(partition/"decisions.parquet").to_pylist():
            key=row["id"]
            required(key not in decisions and json.loads(row["decision_json"])==expected_decisions.get(key),
                     f"R3 eligibility decision differs: {key}")
            decisions.add(key)
    required(seen==expected_docs.keys() and decisions==expected_decisions.keys(),"Occurrence coverage differs")
    save_json(run/"accepted_pilot_parity.json",dict(
        prepared_documents_equal=len(seen), page_context_records_equal=len(actual_context),
        eligibility_decisions_equal=len(decisions), protected_original_files_verified=len(protected),
        prior_artifacts_verified=len(prior | extra), validated_manifest_sha256=digest(run/"validated_manifest.json"),
    ))


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run",type=Path)
    verify(parser.parse_args().run.resolve())

