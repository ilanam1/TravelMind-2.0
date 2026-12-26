"""Read-only access to the accepted Stage 6.6 Wikivoyage artifacts, with three levels of verification.

* ``check()``          lightweight, cached, safe at start-up: existence, receipts, schema, row counts, file sizes.
* ``verify_sample()``  representative integrity sampling (chunk text digest, mapping and vector contract).
* ``verify_full()``    SHA-256 of the SQLite artifacts (and optionally every vector shard) against the accepted receipts.

Nothing here writes: SQLite files are opened with ``mode=ro`` and ``query_only``; Parquet and ``.npy`` files are only
read. Nothing is hashed or loaded wholesale during normal retrieval.

Reused from ``evaluation/exact_retrieval/store.py`` (adapted): the read-only SQLite helper, the shard/receipt/offset
contract (``keys`` in ``receipt.json`` must agree with ``lookup.sqlite`` and the ledger), and the unit-norm tolerance.
"""

import hashlib
import json
import sqlite3
import threading
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter

from .config import CHUNK_COUNT, DIMENSIONS, MODEL_FINGERPRINT, UNIQUE_VECTORS, KnowledgeSettings

PARTITIONS = 64
UNIT_TOLERANCE = 2e-6          # stored vectors are unit-normalised float32 (historical contract)


class ArtifactError(Exception):
    """An artifact is not configured, missing, incompatible or corrupt. ``code`` is machine readable."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class Paths:
    lexical_db: Path
    lookup_db: Path
    ledger_db: Path
    inventory_db: Path
    chunk_root: Path
    vector_root: Path
    pilot_vectors: Path


@dataclass(frozen=True)
class ArtifactReport:
    ok: bool
    code: str | None = None
    problems: tuple[str, ...] = ()
    checks: tuple[tuple[str, bool], ...] = ()
    elapsed_ms: float = 0.0


def build_paths(settings: KnowledgeSettings) -> Paths:
    root = settings.artifact_root
    if root is None:
        raise ArtifactError("not_configured", "TRAVELMIND_KNOWLEDGE_ARTIFACT_ROOT is not set")
    embeddings = root / "wikivoyage-embeddings-cl100k-v1"
    return Paths(settings.lexical_db, settings.lookup_db, embeddings / "execution.sqlite",
                 root / "wikivoyage-pinned-v1" / "inventory" / "source.sqlite",
                 root / "wikivoyage-chunks-cl100k-v1", embeddings / "vectors", settings.pilot_vectors)


def open_readonly(path: Path, *, temp_tables: bool = False) -> sqlite3.Connection:
    """Open an artifact with ``mode=ro``: the file itself can never be written. ``query_only`` additionally blocks
    temporary tables, so it is switched off only for connections that need a per-request temp scope table."""
    if not path.is_file():
        raise ArtifactError("missing", f"Artifact not found: {path.name}")
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    if not temp_tables:
        db.execute("pragma query_only=on")
    return db


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _json(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


class KnowledgeStore:
    def __init__(self, settings: KnowledgeSettings) -> None:
        self.settings = settings
        self._lock = threading.Lock()
        self._report: ArtifactReport | None = None
        self._check_lock = threading.Lock()  # one compatibility check at a time (a warm-up and a request must not both run it)
        self._paths: Paths | None = None
        self._shards: dict[tuple[str, str], dict] | None = None
        self._keys: dict[tuple[str, str], list[str]] = {}

    # ----- paths and connections -------------------------------------------------------------------------------
    @property
    def paths(self) -> Paths:
        if self._paths is None:
            self._paths = build_paths(self.settings)
        return self._paths

    def lexical(self) -> sqlite3.Connection:
        """A new read-only connection (never shared across threads); temp tables allowed for the scope join."""
        return open_readonly(self.paths.lexical_db, temp_tables=True)

    def lookup(self) -> sqlite3.Connection:
        """Read-only lookup database with the embedding ledger attached as ``ledger``."""
        db = open_readonly(self.paths.lookup_db)
        try:
            ledger = self.paths.ledger_db
            if not ledger.is_file():
                raise ArtifactError("missing", "Embedding ledger not found")
            db.execute("attach database ? as ledger", [ledger.resolve().as_uri() + "?mode=ro"])
        except Exception:
            db.close()
            raise
        return db

    def inventory(self) -> sqlite3.Connection:
        return open_readonly(self.paths.inventory_db)

    def chunk_file(self, part: int) -> Path:
        return self.paths.chunk_root / f"partition-{int(part):04d}" / "chunks.parquet"

    # ----- vector shards -----------------------------------------------------------------------------------------
    def shards(self) -> dict[tuple[str, str], dict]:
        with self._lock:
            if self._shards is None:
                db = open_readonly(self.paths.lookup_db)
                try:
                    self._shards = {(r["job"], r["shard"]): dict(r) for r in db.execute("select * from shards")}
                finally:
                    db.close()
            return self._shards

    def shard_file(self, shard: dict) -> Path:
        """Vector file location derived from configuration, not from the absolute path stored by the research run."""
        stored = Path(shard["path"].replace("\\", "/"))
        directory = stored.parent
        if shard["job"] == "pilot":
            return self.paths.pilot_vectors / directory.parent.name / directory.name / "vectors.npy"
        return self.paths.vector_root / shard["job"] / shard["shard"] / "vectors.npy"

    def shard_keys(self, shard: dict) -> list[str]:
        """Input keys of a shard in row order; the receipt digest is verified once per process and shard."""
        identity = (shard["job"], shard["shard"])
        with self._lock:
            cached = self._keys.get(identity)
        if cached is not None:
            return cached
        receipt = self.shard_file(shard).with_name("receipt.json")
        if not receipt.is_file() or sha256_file(receipt) != shard["receipt_sha256"]:
            raise ArtifactError("corrupt", "A vector mapping receipt is missing or differs from the accepted digest")
        keys = json.loads(receipt.read_text(encoding="utf-8"))["keys"]
        if len(keys) != shard["rows"]:
            raise ArtifactError("corrupt", "A vector mapping receipt has an unexpected row count")
        with self._lock:
            self._keys[identity] = keys
        return keys

    def shard_matrix(self, shard: dict):
        import numpy as np

        path = self.shard_file(shard)
        if not path.is_file() or path.stat().st_size != shard["bytes"]:
            raise ArtifactError("corrupt", "A vector shard is missing or has an unexpected size")
        matrix = np.load(path, mmap_mode="r", allow_pickle=False)
        if matrix.dtype != np.dtype("<f4") or matrix.shape != (shard["rows"], DIMENSIONS):
            raise ArtifactError("incompatible", "A vector shard has an unexpected dtype or shape")
        return matrix

    # ----- lightweight compatibility check -----------------------------------------------------------------------
    def check(self, *, force: bool = False) -> ArtifactReport:
        with self._check_lock:
            return self._check(force=force)

    def _check(self, *, force: bool) -> ArtifactReport:
        with self._lock:
            if self._report is not None and not force:
                return self._report
        started = perf_counter()
        problems: list[str] = []
        checks: list[tuple[str, bool]] = []
        code: str | None = None

        def record(name: str, ok: bool, problem: str = "", failure: str = "incompatible") -> None:
            nonlocal code
            checks.append((name, ok))
            if not ok:
                problems.append(problem or name)
                code = code or failure

        try:
            paths = self.paths
        except ArtifactError as error:
            report = ArtifactReport(False, error.code, (str(error),), (), (perf_counter() - started) * 1000)
            with self._lock:
                self._report = report
            return report
        for name, path in (("lexical_db", paths.lexical_db), ("lookup_db", paths.lookup_db),
                           ("ledger_db", paths.ledger_db), ("inventory_db", paths.inventory_db)):
            record(f"exists:{name}", path.is_file(), f"{name} is missing", "missing")
        for name, path in (("chunk_root", paths.chunk_root), ("vector_root", paths.vector_root),
                           ("pilot_vectors", paths.pilot_vectors)):
            record(f"exists:{name}", path.is_dir(), f"{name} is missing", "missing")
        if code is None:
            try:
                self._check_contents(record, paths)
            except ArtifactError as error:
                record("contents", False, str(error), error.code)
            except (sqlite3.Error, OSError, KeyError, ValueError) as error:
                record("contents", False, f"{type(error).__name__}: unreadable artifact", "corrupt")
        report = ArtifactReport(not problems, code, tuple(problems), tuple(checks), (perf_counter() - started) * 1000)
        with self._lock:
            self._report = report
        return report

    def _check_contents(self, record, paths: Paths) -> None:
        exact = _json(paths.lookup_db.parent / "completion.json")
        lexical = _json(paths.lexical_db.parent / "completion.json")
        if exact is not None:
            record("receipt:exact_model", exact.get("model") == MODEL_FINGERPRINT, "Embedding model identity differs")
            record("receipt:exact_dimensions", exact.get("dimensions") == DIMENSIONS, "Embedding dimensions differ")
            record("receipt:exact_counts", (exact.get("unique_vectors"), exact.get("chunk_mappings")) ==
                   (UNIQUE_VECTORS, CHUNK_COUNT), "Accepted vector and chunk counts differ")
        if lexical is not None:
            record("receipt:lexical_bytes", lexical.get("database_bytes") == paths.lexical_db.stat().st_size,
                   "Lexical database size differs from its receipt", "corrupt")
        lex = self.lexical()
        try:
            names = {r[0] for r in lex.execute("select name from sqlite_master where type='table'")}
            record("lexical:tables", {"occurrence", "search", "build"} <= names, "Lexical tables are missing")
            if {"occurrence", "search"} <= names:
                record("lexical:fts5", "fts5" in (lex.execute(
                    "select sql from sqlite_master where name='search'").fetchone()[0] or "").lower(),
                    "Lexical table is not FTS5")
                record("lexical:rows", lex.execute("select count(*) from occurrence").fetchone()[0] == CHUNK_COUNT,
                       "Lexical row count differs")
        finally:
            lex.close()
        db = self.lookup()
        try:
            names = {r[0] for r in db.execute("select name from sqlite_master where type='table'")}
            record("lookup:tables", {"inputs", "chunks", "shards"} <= names, "Lookup tables are missing")
            if {"inputs", "chunks", "shards"} <= names:
                inputs = db.execute("select count(*) from inputs").fetchone()[0]
                record("lookup:counts", (inputs, db.execute("select count(*) from chunks").fetchone()[0]) ==
                       (UNIQUE_VECTORS, CHUNK_COUNT), "Lookup counts differ from the accepted contract")
                ledger = db.execute("select count(*) from ledger.vectors").fetchone()[0]
                pilot = db.execute("select count(*) from inputs where pilot_shard is not null").fetchone()[0]
                record("ledger:vectors", ledger + pilot == inputs, "Ledger and pilot vectors do not cover every input")
                shards = self.shards()
                bad = [s for s in shards.values() if not self.shard_file(s).is_file() or
                       self.shard_file(s).stat().st_size != s["bytes"]]
                record("vectors:shards", not bad, f"{len(bad)} vector shard(s) missing or resized", "missing")
        finally:
            db.close()
        inv = self.inventory()
        try:
            names = {r[0] for r in inv.execute("select name from sqlite_master where type='table'")}
            record("inventory:tables", {"pages", "context"} <= names, "Geographic inventory tables are missing")
            if {"pages", "context"} <= names:
                record("inventory:rows", inv.execute("select count(*) from context").fetchone()[0] > 0,
                       "Geographic inventory is empty")
        finally:
            inv.close()
        missing = [p for p in range(PARTITIONS) if not self.chunk_file(p).is_file()]
        record("chunks:partitions", not missing, f"{len(missing)} chunk partition(s) missing", "missing")
        if exact is not None and not missing:
            expected = {Path(k.replace("\\", "/")).parent.name: v[0] for k, v in (exact.get("source_assets") or {}).items()
                        if k.endswith("chunks.parquet")}
            resized = [n for n, size in expected.items()
                       if self.chunk_file(int(n.split("-")[1])).stat().st_size != size]
            record("chunks:sizes", not resized, f"{len(resized)} chunk partition(s) differ from the accepted size",
                   "corrupt")

    # ----- chunk text ------------------------------------------------------------------------------------------
    def fetch_chunks(self, wanted: dict[str, int]) -> dict[str, dict]:
        """Original chunk rows for ``{chunk_id: partition}``; text digest verified for every row."""
        import duckdb

        if not wanted:
            return {}
        files = sorted({str(self.chunk_file(part)) for part in wanted.values()})
        for chunk_id in wanted:
            if len(chunk_id) != 64 or any(c not in "0123456789abcdef" for c in chunk_id):
                raise ArtifactError("corrupt", "Unexpected chunk identifier form")
        listing = ",".join(f"'{chunk_id}'" for chunk_id in wanted)
        con = duckdb.connect(":memory:")
        try:
            rows = con.execute(
                "select chunk_id, parent_occurrence_id, family, listing_name, category, chunk_text, "
                "chunk_text_sha256, article, freshness from read_parquet(?) where chunk_id in (" + listing + ")",
                [files]).fetchall()
        finally:
            con.close()
        columns = ("chunk_id", "parent_id", "family", "listing_name", "category", "text", "text_sha256", "article",
                   "freshness")
        found: dict[str, dict] = {}
        for row in rows:
            record = dict(zip(columns, row, strict=True))
            if hashlib.sha256(record["text"].encode("utf-8")).digest() != bytes(record["text_sha256"]):
                raise ArtifactError("corrupt", "A chunk text differs from its accepted digest")
            found[record["chunk_id"]] = record
        if set(found) != set(wanted):
            raise ArtifactError("corrupt", "A chunk listed by the index is missing from the chunk store")
        return found

    # ----- sampling and full verification ----------------------------------------------------------------------
    def verify_sample(self, count: int = 24, seed: int = 623) -> ArtifactReport:
        """Representative sampling: text digest, mapping agreement, vector contract. Bounded, read-only."""
        import numpy as np

        started = perf_counter()
        light = self.check()
        if not light.ok:
            return light
        rng = np.random.default_rng(seed)
        problems: list[str] = []
        checks: list[tuple[str, bool]] = []
        db = self.lookup()
        try:
            picked = []
            for _ in range(count):
                start = rng.bytes(32).hex()
                row = db.execute("select * from chunks where chunk_id>=? order by chunk_id limit 1", [start]).fetchone()
                if row is None:
                    row = db.execute("select * from chunks order by chunk_id limit 1").fetchone()
                picked.append(dict(row))
            fetched = self.fetch_chunks({r["chunk_id"]: r["part"] for r in picked})
            for row in picked:
                chunk = fetched[row["chunk_id"]]
                ok = chunk["parent_id"] == row["parent_id"]
                checks.append(("sample:chunk_mapping", ok))
                if not ok:
                    problems.append("A sampled chunk disagrees with the lookup mapping")
                located = db.execute(
                    """select coalesce(v.job,'pilot') job, coalesce(v.shard,i.pilot_shard) shard,
                              coalesce(v.vector_row,i.pilot_row) vrow
                         from inputs i left join ledger.vectors v on v.input_key=i.key where i.key=?""",
                    [row["input_key"]]).fetchone()
                good = located is not None and located["vrow"] is not None
                if good:
                    shard = self.shards()[(located["job"], located["shard"])]
                    keys = self.shard_keys(shard)
                    vector = np.asarray(self.shard_matrix(shard)[located["vrow"]], dtype=np.float64)
                    good = (keys[located["vrow"]] == row["input_key"] and np.isfinite(vector).all() and
                            abs(float(np.linalg.norm(vector)) - 1.0) <= UNIT_TOLERANCE * 500)
                checks.append(("sample:vector_contract", bool(good)))
                if not good:
                    problems.append("A sampled vector violates the key mapping or unit-norm contract")
        except ArtifactError as error:
            problems.append(str(error))
            checks.append(("sample:artifact", False))
        finally:
            db.close()
        return ArtifactReport(not problems, "corrupt" if problems else None, tuple(problems), tuple(checks),
                              (perf_counter() - started) * 1000)

    def verify_full(self, *, include_vectors: bool = False) -> ArtifactReport:
        """Explicit, expensive: hash the SQLite artifacts (and optionally every vector shard) against receipts."""
        started = perf_counter()
        light = self.check(force=True)
        if not light.ok:
            return light
        paths = self.paths
        exact = _json(paths.lookup_db.parent / "completion.json") or {}
        lexical = _json(paths.lexical_db.parent / "completion.json") or {}
        expected = (("lexical_db", paths.lexical_db, lexical.get("database_sha256")),
                    ("lookup_db", paths.lookup_db, exact.get("lookup_sha256")),
                    ("ledger_db", paths.ledger_db, exact.get("ledger_sha256")))
        problems: list[str] = []
        checks: list[tuple[str, bool]] = []
        for name, path, digest in expected:
            ok = digest is not None and sha256_file(path) == digest
            checks.append((f"sha256:{name}", ok))
            if not ok:
                problems.append(f"{name} differs from its accepted receipt")
        if include_vectors:
            for shard in self.shards().values():
                ok = sha256_file(self.shard_file(shard)) == shard["vector_sha256"]
                checks.append(("sha256:vector_shard", ok))
                if not ok:
                    problems.append("A vector shard differs from its accepted digest")
        return ArtifactReport(not problems, "corrupt" if problems else None, tuple(problems), tuple(checks),
                              (perf_counter() - started) * 1000)
