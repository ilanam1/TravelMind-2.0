"""Bounded exact search with a single, validated prepared scope."""

from collections import Counter
from itertools import groupby, islice
from pathlib import Path
from time import perf_counter

import numpy as np

from evaluation.exact_retrieval import store as exact
from evaluation.lexical_index import index

MAX_PACKED_BYTES = 128 * 1024**2
ROWS = 4096
require = exact.require


def stamp(path):
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


class ExactScope:
    def __init__(self, adapter, *, pack=True, maximum_bytes=MAX_PACKED_BYTES):
        require(0 <= maximum_bytes <= MAX_PACKED_BYTES, "Invalid prepared vector memory cap")
        self.adapter = adapter
        self.reader = adapter.reader
        self.times = Counter()
        self.files = {}
        self.packed = None
        self.counts = None
        self.maximum_bytes = maximum_bytes if pack else 0

    def remember(self, paths):
        self.files.update((Path(path), stamp(Path(path))) for path in paths)

    def check(self):
        start = perf_counter()
        require(exact.windows_memory() >= exact.MIN_RAM, "Insufficient RAM for exact scan")
        require(all(stamp(path) == expected for path, expected in self.files.items()),
                "Prepared retrieval scope no longer matches sealed files")
        self.times["pin_checks"] += perf_counter() - start

    def prepare(self):
        require(self.adapter.scoped, "An explicit eligible set is required")
        self.check()
        db = self.adapter.db
        db.execute("drop table if exists temp.eligible_key")
        db.execute("drop table if exists temp.eligible_location")
        start = perf_counter()
        db.execute("""create temp table eligible_key as
            select o.input_key from allowed a cross join occurrence o on a.chunk_id=o.chunk_id
            group by o.input_key""")
        self.times["chunk_to_input"] += perf_counter() - start
        occurrences = db.execute("select count(*) from allowed").fetchone()[0]
        keys = db.execute("select count(*) from eligible_key").fetchone()[0]
        start = perf_counter()
        db.execute("""create temp table eligible_location as
            select i.key,coalesce(v.job,'pilot') job,coalesce(v.shard,i.pilot_shard) shard,
                   coalesce(v.vector_row,i.pilot_row) vector_row
              from eligible_key z cross join locations.inputs i on i.key=z.input_key
              left join ledger.vectors v on z.input_key=v.input_key
              order by job,shard,vector_row""")
        mapped = db.execute("select count(*) from eligible_location where vector_row is not null").fetchone()[0]
        require(mapped == keys, "Eligible key has no accepted vector location")
        self.times["input_to_location"] += perf_counter() - start
        self.counts = dict(occurrences=occurrences, unique_keys=keys)
        self.changes = db.total_changes
        size = keys * exact.DIM * 4
        if 0 < size <= self.maximum_bytes and exact.windows_memory() >= exact.MIN_RAM + size + 64 * 1024**2:
            matrix = np.empty((keys, exact.DIM), dtype="<f4")
            ordered = []
            for batch_keys, batch in self._read():
                start = perf_counter()
                offset = len(ordered)
                matrix[offset:offset + len(batch)] = batch
                ordered.extend(batch_keys)
                self.times["packing"] += perf_counter() - start
            require(len(ordered) == keys, "Prepared vector count differs")
            matrix.flags.writeable = False
            self.packed = (tuple(ordered), matrix)
            self.check()
        return self.counts

    def _read(self):
        db = self.adapter.db
        rows = db.execute("""select key,job,shard,vector_row from eligible_location
                             order by job,shard,vector_row""")
        for location, group in groupby(rows, key=lambda r: (r["job"], r["shard"])):
            shard = self.reader.shard_lookup.get(location)
            require(shard is not None, "Prepared location references an unknown shard")
            path = Path(shard["path"])
            receipt = path.with_name("receipt.json")
            start = perf_counter()
            prior = (stamp(path), stamp(receipt))
            keys = self.reader._keys(shard)
            self.times["receipt_verification"] += perf_counter() - start
            start = perf_counter()
            matrix = self.reader._array(shard)
            self.times["shard_opening"] += perf_counter() - start
            while batch := list(islice(group, ROWS)):
                start = perf_counter()
                selected = [row["vector_row"] for row in batch]
                names = [row["key"] for row in batch]
                require(all(type(i) is int and 0 <= i < len(keys) and keys[i] == name
                            for i, name in zip(selected, names, strict=True)), "Prepared shard offset differs")
                self.times["offset_validation"] += perf_counter() - start
                start = perf_counter()
                data = matrix[selected]
                self.times["scattered_reads"] += perf_counter() - start
                yield names, data
            require(prior == (stamp(path), stamp(receipt)), "Shard changed while its vectors were read")
            self.files.setdefault(path, prior[0])
            self.files.setdefault(receipt, prior[1])
            del matrix

    def _blocks(self):
        if self.packed is None:
            yield from self._read()
        else:
            keys, matrix = self.packed
            for offset in range(0, len(keys), ROWS):
                yield keys[offset:offset + ROWS], matrix[offset:offset + ROWS]

    def search(self, vector, model, k):
        self.check()
        require(self.counts is not None and self.changes == self.adapter.db.total_changes,
                "Prepared scope was replaced")
        hits, count = exact.exact(self._blocks(), vector, model, k)
        require(count == self.counts["unique_keys"], "Scoped scan missed eligible vector keys")
        self.check()
        return hits, count


def pinned_paths(adapter):
    reader = adapter.reader
    return [index.OUT / "completion.json", index.OUT / "manifest.json",
            index.OUT / "lexical.sqlite", exact.OUT / "completion.json",
            exact.OUT / "lookup.sqlite", reader.seal["ledger"], reader.seal["geographic_inventory"]]
