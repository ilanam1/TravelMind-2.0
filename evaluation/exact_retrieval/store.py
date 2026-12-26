"""Read-only exact cosine over completed TravelMind embedding artifacts."""

from contextlib import ExitStack, closing
from dataclasses import dataclass
from pathlib import Path
import sqlite3

import numpy as np
import pyarrow.parquet as pq

from evaluation.batch_embedding import planner
from evaluation.chunking_full import closeout
from evaluation.chunking_readiness.embedding_r3.ranking import top
from evaluation.corpus_full.__main__ import windows_memory

MODEL = planner.MODEL_PIN
DIM = planner.DIM
OUT = Path(__file__).resolve().parent/"artifacts_v1"
require, read, digest = planner.require, planner.read, planner.digest
BLOCK_MAX = 16384
MIN_RAM = 1024**3


def readonly(path):
    db = sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True)
    db.row_factory = sqlite3.Row
    db.execute("pragma query_only=on")
    return db


def stat(path):
    value = path.stat()
    return [value.st_size,value.st_mtime_ns]


@dataclass(frozen=True)
class Hit:
    key: str
    score: float


def exact(blocks, query, model, k, *, dim=DIM, expected_model=MODEL):
    """Rank exact cosines by descending score then ascending input key."""
    require(model==expected_model and type(k) is int and 1<=k<=1000,"Query model or K differs")
    vector = np.asarray(query)
    require(vector.shape==(dim,) and vector.dtype.kind in "if" and np.isfinite(vector).all(),
            "Invalid query dimensions or values")
    vector = vector.astype(np.float64)
    norm = np.linalg.norm(vector)
    require(abs(norm-1)<=2e-6,"Query vector must already have unit norm")
    vector /= norm
    retained = []
    scanned = 0
    for keys,matrix in blocks:
        require(matrix.shape==(len(keys),dim),"Vector block mapping differs")
        dot = np.einsum("ij,j->i",matrix,vector,dtype=np.float64,optimize=False)
        magnitudes = np.sqrt(np.einsum("ij,ij->i",matrix,matrix,dtype=np.float64,optimize=False))
        require(np.isfinite(dot).all() and np.isfinite(magnitudes).all() and
                np.all(np.abs(magnitudes-1)<=2e-6),"Stored block contains invalid vectors")
        scores = np.clip(dot/magnitudes,-1.0,1.0)
        # Keep every tie at the local cutoff until ordering by the input key.
        floor = np.partition(scores,len(scores)-k)[len(scores)-k] if len(scores)>k else -np.inf
        local = ((keys[i],float(scores[i])) for i in np.flatnonzero(scores>=floor))
        retained = top((*retained,*top(local,k)),k)
        scanned += len(keys)
    return [Hit(key,score) for key,score in retained],scanned


class Store:
    def __init__(self, directory=OUT):
        self.seal = read(directory/"completion.json")
        require(self.seal["schema"]=="travelmind.exact-store/1" and self.seal["status"]=="complete"
                and self.seal["model"]==MODEL and self.seal["dimensions"]==DIM,
                "Incomplete or incompatible vector-store receipt")
        lookup = directory/"lookup.sqlite"
        require(digest(lookup)==self.seal["lookup_sha256"],"Retrieval lookup checksum differs")
        for name, expected in self.seal["source_assets"].items():
            require(stat(Path(name))==expected,"A sealed source artifact changed")
        require(digest(Path(self.seal["ledger"]))==self.seal["ledger_sha256"],"Execution ledger checksum differs")
        self.stack = ExitStack()
        try:
            self.db = self.stack.enter_context(closing(readonly(lookup)))
            self.ledger = self.stack.enter_context(closing(readonly(Path(self.seal["ledger"]))))
            self.inventory = self.stack.enter_context(closing(readonly(Path(self.seal["geographic_inventory"]))))
            # A small manifest of shard locations, not a vector-key or text cache.
            self.shards = [dict(row) for row in self.db.execute("select * from shards order by job,shard")]
            self.shard_lookup = {(r["job"],r["shard"]):r for r in self.shards}
            self.chunk_root = Path(self.seal["chunk_root"])
        except Exception:
            self.stack.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self,*args):
        self.stack.close()

    def input(self,key):
        row = self.db.execute("select * from inputs where key=?",[key]).fetchone()
        return None if row is None else dict(row)

    def location(self,key):
        record = self.input(key)
        if record is None:
            return None
        if record["pilot_shard"] is not None:
            return "pilot",record["pilot_shard"],record["pilot_row"]
        row = self.ledger.execute("select job,shard,vector_row from vectors where input_key=?",[key]).fetchone()
        require(row is not None,"Missing imported vector assignment")
        return tuple(row)

    def _array(self,shard):
        path = Path(shard["path"])
        require(stat(path)==[shard["bytes"],shard["modified_ns"]],"Sealed vector shard changed")
        matrix = np.load(path,mmap_mode="r",allow_pickle=False)
        require(matrix.dtype==np.dtype("<f4") and matrix.shape==(shard["rows"],DIM),"Vector shard shape differs")
        return matrix

    def _keys(self,shard):
        receipt = Path(shard["path"]).with_name("receipt.json")
        require(digest(receipt)==shard["receipt_sha256"],"Vector mapping receipt changed")
        return read(receipt)["keys"]

    def vector(self,key):
        location = self.location(key)
        if location is None:
            return None
        job,shard,row = location
        info = self.shard_lookup[job,shard]
        keys = self._keys(info)
        require(0<=row<len(keys) and keys[row]==key,"Vector offset disagrees with shard map")
        return self._array(info)[row].copy()

    def blocks(self,rows):
        require(type(rows) is int and 1<=rows<=BLOCK_MAX,"Invalid bounded block size")
        buffer = np.empty((rows,DIM),dtype="<f4")
        keys = []
        for shard in self.shards:
            keys_on_disk = self._keys(shard)
            matrix = self._array(shard)
            if shard["job"]=="pilot":
                selected = [r[0] for r in self.db.execute(
                    "select pilot_row from inputs where pilot_shard=? order by pilot_row",[shard["shard"]])]
            else:
                selected = None
            size = len(matrix) if selected is None else len(selected)
            offset = 0
            while offset<size:
                n = min(rows-len(keys),size-offset)
                start = len(keys)
                if selected is None:
                    indices = slice(offset,offset+n)
                    keys.extend(keys_on_disk[indices])
                else:
                    indices = selected[offset:offset+n]
                    keys.extend(keys_on_disk[i] for i in indices)
                buffer[start:start+n] = matrix[indices]
                offset += n
                if len(keys)==rows:
                    yield keys,buffer
                    keys = []
            del matrix
        if keys:
            yield keys,buffer[:len(keys)]

    def search(self, query, model, *, k=10, block_rows=4096):
        require(windows_memory()>=MIN_RAM,"Available physical RAM is below the 1 GiB scan floor")
        hits,scanned = exact(self.blocks(block_rows),query,model,k)
        require(scanned==self.seal["unique_vectors"],"Exact scan did not cover the sealed vector store")
        return hits,scanned

    def _metadata(self, locator):
        path = self.chunk_root/f"partition-{locator['part']:04d}"/"chunks.parquet"
        table = pq.ParquetFile(path).read_row_group(locator["row_group"],use_threads=False)
        row, = table.slice(locator["row_offset"],1).to_pylist()
        require(row["chunk_id"]==locator["chunk_id"] and row["parent_occurrence_id"]==locator["parent_id"],
                "Chunk locator disagrees with provenance")
        row["input_key"] = locator["input_key"]
        return row

    def chunk(self,chunk_id):
        row = self.db.execute("select * from chunks where chunk_id=?",[chunk_id]).fetchone()
        return None if row is None else self._metadata(row)

    def chunks_for(self, key, *, by="input_key", limit=10, after=""):
        require(by in ("input_key","parent_id") and type(limit) is int and 1<=limit<=1000,
                "Invalid occurrence lookup")
        rows = self.db.execute(f"select * from chunks where {by}=? and chunk_id>? order by chunk_id limit ?",
                               [key,after,limit]).fetchall()
        return [self._metadata(row) for row in rows]

    def geography(self,chunk):
        import json
        page_id = chunk["article"]["page_id"]
        result = self.inventory.execute("select c.payload,p.revision from context c join pages p using(id) where id=?",
                                        [page_id]).fetchone()
        require(result is not None and result[1]==chunk["article"]["revision"],"No matching geographic revision")
        return {"chunk":chunk["geography"],"source_page":json.loads(result[0])}

    def expand(self,hits,*,limit=10,max_per_input=1):
        require(type(limit) is int and 1<=limit<=1000 and type(max_per_input) is int and
                1<=max_per_input<=limit,"Invalid evidence expansion limits")
        result = []
        cursors = {h.key:"" for h in hits}
        require(len(cursors)==len(hits),"Evidence expansion requires unique input hits")
        # Give distinct ranked inputs an occurrence before taking a second from any input.
        for _ in range(max_per_input):
            for hit in hits:
                if len(result)==limit:
                    return result
                matches = self.chunks_for(hit.key,limit=1,after=cursors[hit.key])
                if matches:
                    chunk, = matches
                    cursors[hit.key] = chunk["chunk_id"]
                    result.append((hit,chunk))
        return result
