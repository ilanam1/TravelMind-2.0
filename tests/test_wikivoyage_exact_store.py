from contextlib import closing
import json
import math
from pathlib import Path
import sqlite3

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from evaluation.exact_retrieval import store
from evaluation.exact_retrieval.__main__ import SCHEMA, shard
from evaluation.corpus_pilot.source import save_json


def test_exact_cosine_cross_block_independent_math_and_ties():
    vectors = np.array([[1,0],[0,1],[1,0],[-1,0],[.6,.8]],dtype="<f4")
    keys = ["c","d","a","e","b"]
    query = [.6,.8]
    expected=[]
    for name,v in zip(keys,vectors):
        cosine=math.fsum(x*y for x,y in zip(v,query))/math.sqrt(math.fsum(float(x)**2 for x in v))
        expected.append((name,cosine))
    expected.sort(key=lambda pair:(-pair[1],pair[0]))
    blocks=[(keys[:2],vectors[:2]),(keys[2:],vectors[2:])]
    hits,n=store.exact(blocks,query,"m",4,dim=2,expected_model="m")
    assert n==5 and [h.key for h in hits]==[k for k,_ in expected[:4]]
    assert [h.score for h in hits]==pytest.approx([s for _,s in expected[:4]])
    assert store.exact(reversed(blocks),query,"m",4,dim=2,expected_model="m")[0]==hits


@pytest.mark.parametrize("query,model",[([1,0,0],"m"),([1,0],"other"),([0,0],"m"),([np.nan,0],"m")])
def test_query_validation_precedes_scan(query,model):
    def forbidden():
        pytest.fail("Scanned a block for an incompatible query")
        yield
    with pytest.raises(ValueError):
        store.exact(forbidden(),query,model,1,dim=2,expected_model="m")


@pytest.fixture
def configured(tmp_path,monkeypatch):
    path=tmp_path/"lookup.sqlite"
    ledger=tmp_path/"ledger.sqlite"
    inv=tmp_path/"inventory.sqlite"
    part=tmp_path/"partition-0000"
    part.mkdir()
    geo=dict(scope="district",district_parent_settlement={"geonameid":"42"})
    items=[dict(chunk_id=c,parent_occurrence_id=parent,article={"page_id":"7","revision":"3",
           "license":"CC BY-SA","attribution":"contributors"},geography=geo,freshness={"source_flags":[]},
           chunk_text=c) for c,parent in (("a","p1"),("b","p2"),("c","p1"))]
    pq.write_table(pa.Table.from_pylist(items),part/"chunks.parquet",row_group_size=1)
    with closing(sqlite3.connect(inv)) as db, db:
        db.executescript("create table context(id,payload);create table pages(id,revision);")
        db.execute("insert into context values(?,?)",["7",json.dumps(geo)])
        db.execute("insert into pages values('7','3')")
    with closing(sqlite3.connect(ledger)) as db, db:
        db.execute("create table vectors(input_key,job,shard,vector_row)")
        db.execute("insert into vectors values('new','actual','s-new',0)")
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript(SCHEMA)
        for job,name,keys,indexes in (("pilot","s-pilot",["query","reuse"],[0,1]),
                                      ("actual","s-new",["new"],[1])):
            folder=tmp_path/name
            folder.mkdir()
            values=np.zeros((len(keys),store.DIM),dtype="<f4")
            for row,i in enumerate(indexes):
                values[row,i]=1
            np.save(folder/"vectors.npy",values)
            item=dict(keys=keys,sha256=store.digest(folder/"vectors.npy"))
            save_json(folder/"receipt.json",item)
            shard(db,job,folder,item)
        db.executemany("insert into inputs values (?,?,?,?)",
                       [("new",None,None,1),("reuse","s-pilot",1,2)])
        db.executemany("insert into chunks values (?,?,?,?,?,0)",
                       [("a","p1","reuse",0,0),("b","p2","reuse",0,1),("c","p1","new",0,2)])
    monkeypatch.setattr(store,"windows_memory",lambda:2*1024**3)
    save_json(tmp_path/"completion.json",dict(schema="travelmind.exact-store/1",status="complete",model=store.MODEL,
        dimensions=store.DIM,lookup_sha256=store.digest(path),source_assets={},ledger=str(ledger),
        ledger_sha256=store.digest(ledger),geographic_inventory=str(inv),chunk_root=str(tmp_path),unique_vectors=2))
    return tmp_path


def test_readonly_provenance_reuse_and_bounded_occurrences(configured):
    with store.Store(configured) as adapter:
        with pytest.raises(sqlite3.OperationalError,match="readonly"):
            adapter.db.execute("delete from chunks")
        assert adapter.location("reuse")==("pilot","s-pilot",1)
        assert adapter.location("new")==("actual","s-new",0)
        assert adapter.location("query") is None
        assert adapter.geography(adapter.chunk("a"))["source_page"]["scope"]=="district"
        assert adapter.chunk("b")["article"]["attribution"]=="contributors"
        assert [c["chunk_id"] for c in adapter.chunks_for("p1",by="parent_id")]==["a","c"]
        assert [c["chunk_id"] for c in adapter.chunks_for("reuse",after="a")]==["b"]
        hits,count=adapter.search(adapter.vector("reuse"),store.MODEL,k=2,block_rows=1)
        assert count==2 and [h.key for h in hits]==["new","reuse"]
        assert [c["chunk_id"] for h,c in adapter.expand(hits,limit=3,max_per_input=2)]==["c","a","b"]
        assert [c["chunk_id"] for h,c in adapter.expand(hits)]==["c","a"]
        assert all(block.shape[0]<=1 for _,block in adapter.blocks(1))
        with pytest.raises(ValueError,match="block size"):
            next(adapter.blocks(store.BLOCK_MAX+1))


def test_corrupt_mapping_fails_closed(configured):
    path=Path(configured)/"lookup.sqlite"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("update chunks set row_group=0 where chunk_id='b'")
    with pytest.raises(ValueError,match="checksum"):
        store.Store(configured)
