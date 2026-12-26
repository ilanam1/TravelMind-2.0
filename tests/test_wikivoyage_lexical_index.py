from contextlib import closing
import json
import sqlite3

import pytest

from evaluation.exact_retrieval import store as exact
from evaluation.lexical_index import index, retrieval
from test_wikivoyage_exact_store import configured


def fixture_rows():
    return [
        (("a","reuse","p1","7","3",0,0,0),("museum", "", "", "grand egyptian museum museum")),
        (("b","reuse","p2","7","3",0,1,0),("museum", "", "", "grand egyptian museum museum")),
        (("c","new","p1","7","3",0,2,0),("museum", "", "", "a museum in ירושלים москва")),
    ]


def test_normalization_and_safe_literal_expressions():
    assert index.normalized("ＣＡＦÉ—L’Arc, ИСТОРИЯ יְרוּשָׁלַיִם １２") == (
        "café l arc история יְרוּשָׁלַיִם 12"
    )
    assert retrieval.expression("museum \" : OR* (title)") == '"museum" OR "or" OR "title"'
    assert retrieval.expression('Grand "Egyptian" Museum',phrase=True)=='"grand egyptian museum"'
    assert not retrieval.expression("()**")
    assert not retrieval.expression("a"*4097)
    assert not retrieval.expression(None)


def test_partition_rollback_restart_and_corruption(tmp_path):
    path=tmp_path/"lexical.sqlite"
    with closing(sqlite3.connect(path)) as db:
        assert index.capability(db)
        index.initialize(db,"test-pin")
        index.insert_partition(db,0,fixture_rows())

        def interrupted():
            location,words=fixture_rows()[0]
            yield ("d",*location[1:5],1,*location[6:]),words
            raise InterruptedError("after one row")

        with pytest.raises(InterruptedError):
            index.insert_partition(db,1,interrupted())
    with closing(sqlite3.connect(path)) as db:
        assert index.check_partition(db,0)==3
        assert db.execute("select count(*) from occurrence").fetchone()[0]==3
        assert not db.execute("select 1 from completed where part=1").fetchone()
        initial=fixture_rows()[0]
        index.insert_partition(db,1,[(("d",*initial[0][1:5],1,*initial[0][6:]),initial[1])])
        assert index.validate(db,range(2))["rows"]==4
        with db:
            db.execute("update occurrence set page_id='bad' where chunk_id='d'")
        with pytest.raises(ValueError,match="checksum"):
            index.check_partition(db,1)


@pytest.fixture
def lexical(configured,monkeypatch):
    with closing(sqlite3.connect(configured/"lexical.sqlite")) as db:
        index.initialize(db,"test-pin")
        index.insert_partition(db,0,fixture_rows())
        assert index.validate(db,range(1))["rows"]==3
    with exact.Store(configured) as reader:
        actual=reader._metadata

        def rich(row):
            result=actual(row)
            result["article"]["source_url"]="https://example.invalid"
            result["article"].update(title="Fixture town",section_path="Museums",attribution="Fixture",license="CC BY-SA")
            result["geography"]["evidence_ref"]="geo:7"
            result["catalog_id"]=None
            return result

        monkeypatch.setattr(reader,"_metadata",rich)
        with retrieval.Retrieval(reader,configured) as adapter:
            yield adapter,reader


def test_readonly_bm25_and_independent_occurrences(lexical):
    adapter,_=lexical
    with pytest.raises(sqlite3.OperationalError,match="readonly"):
        adapter.db.execute("delete from occurrence")
    rows=adapter.lexical("museum",k=3,max_per_input=2)
    assert [c.chunk_id for c in rows]==["a","b","c"]
    assert [c.rank for c in rows]==[1,2,3]
    assert rows[0].raw_score==rows[1].raw_score<rows[2].raw_score
    assert rows[0].parent_id!=rows[1].parent_id and rows[0].input_key==rows[1].input_key
    assert rows[0].provenance_locator["attribution"]=="Fixture"
    assert adapter.evidence(rows[0])["chunk"]["chunk_id"]=="a"
    assert [c.chunk_id for c in adapter.lexical("grand egyptian museum",phrase=True,k=3)]==["a"]
    assert [c.chunk_id for c in adapter.lexical("ירושלים МОСКВА")]==["c"]
    assert not adapter.lexical("museum missing",phrase=True)
    assert not adapter.lexical('"()::')


def test_scope_applies_before_top_k_and_before_dense_expansion(lexical):
    adapter,reader=lexical
    assert adapter.lexical("museum",k=1)[0].chunk_id=="a"
    adapter.scope([retrieval.AllowedOccurrence("c","accepted fixture","corroborated_country")])
    assert adapter.lexical("museum",k=1)[0].chunk_id=="c"
    adapter.scope([retrieval.AllowedOccurrence("b","accepted fixture","district_parent"),
                   retrieval.AllowedOccurrence("c","accepted fixture","direct_settlement")])
    rows,counts=adapter.dense(reader.vector("reuse"),exact.MODEL,k=10,block_rows=1)
    assert [item.chunk_id for item in rows]==["c","b"]  # Tied vectors use input-key order.
    assert [item.geographic_evidence_type for item in rows]==["direct_settlement","district_parent"]
    assert counts==dict(occurrences=2,unique_keys=2,vectors_scored=2)
    adapter.scope([retrieval.AllowedOccurrence(c,"linked fixture","tourism_hierarchy") for c in ("a","b")])
    rows,counts=adapter.dense(reader.vector("reuse"),exact.MODEL,k=3,max_per_input=2)
    assert [item.chunk_id for item in rows]==["a","b"] and counts["vectors_scored"]==1
    adapter.scope([])
    assert not adapter.lexical("museum")
    assert adapter.dense(reader.vector("reuse"),exact.MODEL)[0]==[]
    with pytest.raises(ValueError,match="unknown occurrence"):
        adapter.scope([retrieval.AllowedOccurrence("absent","fixture","unknown")])


def test_published_index_checksum_rejects_changes(tmp_path,monkeypatch):
    published, prior = tmp_path/"published", tmp_path/"prior"
    published.mkdir()
    prior.mkdir()
    (prior/"completion.json").write_text("accepted")
    file=published/"lexical.sqlite"
    with closing(sqlite3.connect(file)) as db:
        index.initialize(db,"test-pin")
        index.insert_partition(db,0,fixture_rows())
    manifest=published/"manifest.json"
    manifest.write_text(json.dumps({"source_receipt":index.digest(prior/"completion.json")}))
    (published/"completion.json").write_text(json.dumps(dict(status="complete",
        manifest_sha256=index.digest(manifest),database_sha256=index.digest(file))))
    monkeypatch.setattr(index,"OUT",published)
    monkeypatch.setattr(exact,"OUT",prior)
    assert index.verify()["status"]=="complete"
    with file.open("ab") as output:
        output.write(b"corrupt")
    with pytest.raises(ValueError,match="publication checksum"):
        index.verify()
