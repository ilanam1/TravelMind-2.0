"""Checksummed vector shards and an append-only hosted budget ledger."""
from contextlib import closing, contextmanager
from hashlib import sha256
from pathlib import Path
import os
import sqlite3
from tempfile import TemporaryDirectory

import numpy as np

from evaluation.chunking_pilot.core import canonical
from evaluation.chunking_pilot.sample import read
from evaluation.corpus_pilot.source import digest, save_json
from .adapters import Blocked, PRICE_NANODOLLARS


def fingerprint(obj):
    return sha256(canonical(obj)).hexdigest()


@contextmanager
def execution_lock(path):
    with closing(sqlite3.connect(path, timeout=0)) as db:
        try:
            db.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError:
            raise Blocked("Another embedding phase holds the pilot execution lock") from None
        yield


class Ledger:
    max_tokens = 2_000_000
    max_requests = 100
    max_spend = 100_000_000  # USD 0.10 in nanodollars

    def __init__(self, path, authorization):
        self.path = path
        with closing(self.connect()) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS authorization (id INTEGER PRIMARY KEY CHECK(id=1), pin TEXT)")
            db.execute("INSERT OR IGNORE INTO authorization VALUES(1,?)", (authorization,))
            if db.execute("SELECT pin FROM authorization WHERE id=1").fetchone() != (authorization,):
                raise Blocked("Hosted ledger authorization fingerprint mismatch")
            db.execute("""CREATE TABLE IF NOT EXISTS attempts (
                id INTEGER PRIMARY KEY, batch TEXT NOT NULL, tokens INTEGER NOT NULL,
                status TEXT NOT NULL, usage INTEGER)""")

    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.execute("PRAGMA synchronous=FULL")
        return db

    def reserve(self, batch, count, tokens):
        if not (1 <= count <= 128 and 1 <= tokens <= 25_000):
            raise Blocked("Hosted request exceeds per-request limits")
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute("SELECT status FROM attempts WHERE batch=?", (batch,)).fetchall()
            if len(previous) >= 2 or any(status != "rate_limited" for (status,) in previous):
                raise Blocked("Existing hosted attempt prevents resend; retain ledger and reconcile first")
            requests, used = db.execute("SELECT count(*),coalesce(sum(tokens),0) FROM attempts").fetchone()
            if (requests + 1 > self.max_requests or used + tokens > self.max_tokens
                    or (used + tokens) * PRICE_NANODOLLARS > self.max_spend):
                raise Blocked("Cumulative hosted budget exhausted")
            return db.execute("INSERT INTO attempts(batch,tokens,status) VALUES(?,?,'reserved')",
                              (batch, tokens)).lastrowid

    def finish(self, attempt, status, usage=None):
        with closing(self.connect()) as db, db:
            result = db.execute("UPDATE attempts SET status=?,usage=? WHERE id=? AND status='reserved'",
                                (status, usage, attempt))
            if result.rowcount != 1:
                raise ValueError("Hosted reservation is missing or closed")

    def receipt(self):
        with closing(self.connect()) as db:
            db.row_factory = sqlite3.Row
            attempts = [dict(row) for row in db.execute("SELECT * FROM attempts ORDER BY id")]
        reserved = sum(row["tokens"] for row in attempts)
        confirmed = sum(row["usage"] or 0 for row in attempts)
        return dict(attempts=attempts, reserved_tokens=reserved, provider_tokens=confirmed,
                    provider_cost_usd=confirmed * PRICE_NANODOLLARS / 1e9,
                    reserved_cost_usd=reserved * PRICE_NANODOLLARS / 1e9)


class VectorStore:
    def __init__(self, root, model_pin, dimension):
        self.root = root
        self.model_pin = model_pin
        self.dimension = dimension
        self.index = {}
        self.shards = {}
        root.mkdir(parents=True, exist_ok=True)
        for entry in sorted(root.glob("shard-*")):
            self.load(entry)

    def load(self, folder):
        data = read(folder / "receipt.json")
        file = folder / "vectors.npy"
        if (data["model"] != self.model_pin or digest(file) != data["sha256"]
                or folder.name != "shard-" + fingerprint([self.model_pin, data["keys"]])):
            raise ValueError("Vector checkpoint fingerprint mismatch")
        array = np.load(file, mmap_mode="r", allow_pickle=False)
        if (array.shape != (len(data["keys"]), self.dimension) or array.dtype != np.dtype("<f4")
                or not np.isfinite(array).all()
                or not np.allclose(np.linalg.norm(array, axis=1), 1, atol=2e-6)):
            raise ValueError("Invalid stored vector shard")
        if len(set(data["keys"])) != len(data["keys"]):
            raise ValueError("Duplicate vector key in shard")
        for i, key in enumerate(data["keys"]):
            if key in self.index:
                raise ValueError("Duplicate vector key across shards")
            self.index[key] = (folder.name, i)
        self.shards[folder.name] = data

    def publish(self, keys, vectors, seconds):
        name = "shard-" + fingerprint([self.model_pin, keys])
        target = self.root / name
        with TemporaryDirectory(prefix="staging-", dir=self.root) as staging:
            tmp = Path(staging) / "shard"
            tmp.mkdir()
            file = tmp / "vectors.npy"
            with file.open("wb") as stream:
                np.save(stream, vectors, allow_pickle=False)
                stream.flush()
                os.fsync(stream.fileno())
            save_json(tmp / "receipt.json", dict(model=self.model_pin, keys=keys, sha256=digest(file),
                                               seconds=seconds))
            with (tmp / "receipt.json").open("r+b") as stream:
                os.fsync(stream.fileno())
            tmp.rename(target)
        self.load(target)

    def blocks(self):
        for name in sorted(self.shards):
            yield name, np.load(self.root / name / "vectors.npy", mmap_mode="r", allow_pickle=False)

    def vector(self, key):
        shard, row = self.index[key]
        return np.load(self.root / shard / "vectors.npy", mmap_mode="r", allow_pickle=False)[row]
