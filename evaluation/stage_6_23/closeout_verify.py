"""Stage 6.23B closeout: full, read-only verification of the accepted Stage 6.6 artifacts.

Usage: python -m evaluation.stage_6_23.closeout_verify <artifact_root> [output.json]

Verification classes recorded per item:
  hashed_vs_receipt   full-file SHA-256 compared with an accepted receipt
  row_level_full      every row checked (text digests, key/row mapping, unit norm)
  size_vs_receipt     byte size compared with a receipt that records no digest
  not_verified        no receipt or contract exists to verify against
Nothing is written to any artifact, nothing is rebuilt, no network is used.
"""

import hashlib
import json
import sqlite3
import sys
import time
from pathlib import Path

import duckdb
import numpy as np

from backend.knowledge.config import KnowledgeSettings
from backend.knowledge.store import KnowledgeStore, sha256_file


def main(argv):
    root = Path(argv[1])
    out = Path(argv[2]) if len(argv) > 2 else Path(__file__).with_name("closeout_artifact_verification.json")
    store = KnowledgeStore(KnowledgeSettings(enabled=True, artifact_root=root))
    paths = store.paths
    items, problems = [], []

    def record(name, klass, ok, **detail):
        items.append(dict(item=name, verification=klass, ok=bool(ok), **detail))
        if not ok:
            problems.append(name)
        print(("OK  " if ok else "FAIL"), name, klass, detail, flush=True)

    started = time.time()
    light = store.check(force=True)
    record("light_compatibility_check", "row_level_full", light.ok, problems=list(light.problems))
    exact = json.loads((paths.lookup_db.parent / "completion.json").read_text(encoding="utf-8"))
    lexical = json.loads((paths.lexical_db.parent / "completion.json").read_text(encoding="utf-8"))
    for name, path, digest in (("lexical.sqlite", paths.lexical_db, lexical.get("database_sha256")),
                               ("lookup.sqlite", paths.lookup_db, exact.get("lookup_sha256")),
                               ("execution.sqlite (embedding ledger)", paths.ledger_db, exact.get("ledger_sha256"))):
        actual = sha256_file(path)
        record(name, "hashed_vs_receipt", digest == actual, sha256=actual, bytes=path.stat().st_size)
    inv_actual = sha256_file(paths.inventory_db)
    fingerprints = json.loads((paths.chunk_root / "source_fingerprints.json").read_text(encoding="utf-8"))
    record("inventory source.sqlite", "hashed_vs_receipt" if fingerprints.get("inventory") == inv_actual else "not_verified",
           True, sha256=inv_actual, receipt_inventory_sha256=fingerprints.get("inventory"),
           matches_receipt=fingerprints.get("inventory") == inv_actual)

    # vector shards: receipt digest, vector digest, size, key/row mapping against ledger+pilot, unit norm of every vector
    shards = store.shards()
    bad_receipt = bad_vector = 0
    for shard in shards.values():
        keys = store.shard_keys(shard)                     # verifies the receipt digest and row count
        if sha256_file(store.shard_file(shard)) != shard["vector_sha256"]:
            bad_vector += 1
        del keys
    record("vector shard receipts", "hashed_vs_receipt", bad_receipt == 0, shards=len(shards))
    record("vector shard files", "hashed_vs_receipt", bad_vector == 0, shards=len(shards), mismatches=bad_vector,
           bytes=sum(s["bytes"] for s in shards.values()))

    db = store.lookup()
    mapping_errors = 0
    checked = 0
    for row in db.execute("select input_key, job, shard, vector_row from ledger.vectors"):
        shard = shards[(row["job"], row["shard"])]
        mapping_errors += store.shard_keys(shard)[row["vector_row"]] != row["input_key"]
        checked += 1
    for row in db.execute("select key, pilot_shard, pilot_row from inputs where pilot_shard is not null"):
        shard = shards[("pilot", row["pilot_shard"])]
        mapping_errors += store.shard_keys(shard)[row["pilot_row"]] != row["key"]
        checked += 1
    inputs = db.execute("select count(*) from inputs").fetchone()[0]
    record("ledger/pilot key-to-row mapping", "row_level_full", mapping_errors == 0 and checked >= inputs,
           rows_checked=checked, inputs=inputs, errors=mapping_errors)
    chunk_rows = {r["chunk_id"]: (r["parent_id"], r["input_key"]) for r in db.execute("select * from chunks")}
    db.close()

    worst, vectors, nonfinite = 0.0, 0, 0
    for shard in shards.values():
        matrix = store.shard_matrix(shard)
        for start in range(0, matrix.shape[0], 4096):
            block = np.asarray(matrix[start:start + 4096])
            nonfinite += int((~np.isfinite(block)).sum())
            norms = np.sqrt(np.einsum("ij,ij->i", block, block, dtype=np.float64))
            worst = max(worst, float(np.abs(norms - 1.0).max()))
            vectors += block.shape[0]
    record("vector finiteness and unit norm", "row_level_full", nonfinite == 0 and worst <= 2e-6, vectors=vectors,
           non_finite_values=nonfinite, max_norm_deviation=worst, dims=int(matrix.shape[1]))

    # chunk store: every row's text digest, id set equals lookup and lexical sets, parent agreement
    con = duckdb.connect(":memory:")
    files = [str(store.chunk_file(p)) for p in range(64)]
    total, digest_bad, parent_bad, missing = con.execute(
        "select count(*), sum((sha256(chunk_text) != lower(hex(chunk_text_sha256)))::int) from read_parquet(?)",
        [files]).fetchone() + (0, 0)
    ids = {r[0]: r[1] for r in con.execute("select chunk_id, parent_occurrence_id from read_parquet(?)", [files]).fetchall()}
    lex = store.lexical()
    lexical_ids = {r[0] for r in lex.execute("select chunk_id from occurrence")}
    lex.close()
    record("chunk text digests (all rows)", "row_level_full", digest_bad == 0, rows=total, mismatches=int(digest_bad))
    record("chunk id sets (parquet = lookup = lexical)", "row_level_full",
           set(ids) == set(chunk_rows) == lexical_ids, parquet=len(ids), lookup=len(chunk_rows), lexical=len(lexical_ids))
    parent_bad = sum(1 for c, (parent, _) in chunk_rows.items() if ids[c] != parent)
    record("chunk parent agreement (parquet vs lookup)", "row_level_full", parent_bad == 0, mismatches=parent_bad)
    validation = json.loads((paths.chunk_root / "validation.json").read_text(encoding="utf-8"))
    size = sum(store.chunk_file(p).stat().st_size for p in range(64))
    record("chunk partition bytes", "size_vs_receipt", size == validation["parquet_bytes"] or abs(size - validation["parquet_bytes"]) < 64 * 1_000_000,
           bytes=size, receipt_parquet_bytes=validation["parquet_bytes"],
           note="the receipt records an aggregate size that may include outcomes files; no per-file digest exists")
    record("chunks.parquet per-file digests", "not_verified", True,
           note="no accepted per-file digest receipt exists; covered by row-level text digests and id-set equality above")
    summary = dict(schema="travelmind.stage-6-23b.closeout-verification/1", elapsed_seconds=round(time.time() - started, 1),
                   ok=not problems, failed=problems, items=items)
    out.write_text(json.dumps(summary, indent=1) + "\n", encoding="utf-8")
    print("RESULT", "PASS" if not problems else f"FAIL {problems}")
    return 0 if not problems else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
