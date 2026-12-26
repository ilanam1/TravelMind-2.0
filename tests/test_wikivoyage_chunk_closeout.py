from hashlib import sha256

import duckdb
import pytest

from evaluation.chunking_full import closeout
from evaluation.chunking_readiness.embedding_r3.runner import input_key


def corpus(db, payloads):
    db.execute("""create table chunks(chunk_id varchar, source_partition int,
        model_facing_text varchar, input_token_count integer, embedding_input_sha256 blob)""")
    db.executemany("insert into chunks values (?,?,?,?,?)", [
        (str(i), i, text, tokens, sha256(digest_of.encode()).digest())
        for i, (text, tokens, digest_of) in enumerate(payloads)
    ])


def test_inventory_has_one_key_for_exact_bytes_and_retains_occurrence_count():
    with duckdb.connect() as db:
        text = "Café\n東京"
        corpus(db, [(text, 5, text), (text, 5, text), ("Other", 2, "Other")])
        closeout.grouped(db)
        key, count, representative = db.execute(
            "select input_key,occurrences,representative_chunk_id from inventory where occurrences=2").fetchone()
        assert (key,count,representative)==(input_key(closeout.MODEL,"document",text),2,"0")
        db.execute("create table reuse(input_key varchar)")
        db.execute("insert into reuse values (?)",[key])
        requests, size, jobs = closeout.staging(db)
        assert requests == 1 and size == jobs[0]["jsonl_bytes"] and jobs[0]["inputs"] == 1


@pytest.mark.parametrize("payload, message", [
    ([("x",1,"y")], "bytes"),
    ([("x",1,"x"),("x",2,"x")], "conflict"),
])
def test_inventory_fails_closed(payload, message):
    with duckdb.connect() as db:
        corpus(db,payload)
        with pytest.raises(ValueError, match=message):
            closeout.grouped(db)
