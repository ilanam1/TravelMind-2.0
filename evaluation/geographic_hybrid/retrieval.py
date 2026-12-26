"""Local geographic hybrid retrieval and evidence handoff."""

from collections import defaultdict
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
import shutil
from time import perf_counter

import duckdb

from backend.config import Settings
from evaluation.chunking_readiness.embedding_r3.runner import input_key
from evaluation.exact_retrieval import store as exact
from evaluation.lexical_index import index, retrieval as lexical
from .dense import ExactScope, pinned_paths, stamp
from .geography import Context, Geography

CONFIG = dict(version="travelmind.geographic-hybrid/1", rrf_k=60,
              weights={"lexical": 1, "dense": 1}, depth=40, k=10, input_cap=1, parent_cap=1,
              identity="chunk_id", tie_break="chunk_id ascending")
LEXICAL_PIN = "5d8502a6454a0c661019d6d373f0b6a4a52210536afa4f20670778d376899742"
DATABASE_PIN = "79d3770b8f735fd7a70cbb68eae3eb256da41649ee146f977e175ff4080cfee6"
SNAPSHOT = "df5aac6e6713cbdde73e805e9d10976a46850afc921b05d3e2cc022c9c8e1228"
SOURCE = Path("C:/TravelMindBuilds/wikivoyage-pinned-v1")
require = exact.require


def preflight():
    require(exact.windows_memory() >= exact.MIN_RAM and
            shutil.disk_usage(index.BASE).free >= 1024**3,
            "Hybrid retrieval needs 1 GiB available RAM and 1 GiB free scratch disk")
    require(index.digest(index.OUT / "completion.json") == LEXICAL_PIN and
            index.digest(exact.OUT / "completion.json") == index.ACCEPTED, "Accepted retrieval receipt differs")
    manifest = index.read(index.OUT / "manifest.json")
    report = index.read(index.OUT / "completion.json")
    require(report["database_sha256"] == DATABASE_PIN and report["database_bytes"] == 604827648 and
            report["validation"] == dict(rows=664983, parents=643669, partitions=64,
                 fts_integrity="passed", reconstructed=True) and manifest["source_snapshot"] == SNAPSHOT,
            "Accepted lexical inventory differs")
    source = index.read(SOURCE / "run.json")
    catalog = {path: source["inputs"][path.name] for path in (Settings.geonames_path, Settings.pois_path)}
    for path, expected in catalog.items():
        require(source["snapshot"] == SNAPSHOT and index.digest(path) == expected,
                "Accepted geographic catalog differs")
    return catalog


@dataclass(frozen=True)
class Query:
    original: str
    language: str
    vector_key: str | None = None
    canonical_english: str | None = None
    transformation: str | None = None
    destination_aliases: tuple[str, ...] = ()
    entity_names: tuple[str, ...] = ()
    phrase_terms: tuple[str, ...] = ()

    def text(self, use_english=False):
        require(isinstance(self.original, str) and 0 < len(self.original.strip()) and len(self.original) <= 4096
                and isinstance(self.language, str) and self.language.strip(), "Invalid structured query")
        require(not self.canonical_english or bool(self.transformation),
                "Canonical query requires transformation provenance")
        if use_english:
            require(self.canonical_english and self.transformation in ("oracle_paired_english", "caller_supplied_english"),
                    "No admitted English query variant")
            return self.canonical_english
        return self.original


@dataclass(frozen=True)
class Hit:
    row: object
    channel: str
    rank: int
    score: float
    reason: str
    geography: str


def fuse(channels, limit=10):
    """Rank by exact RRF fractions, with a single evidence slot per parent/input."""
    grouped = defaultdict(list)
    for name, hits in channels.items():
        require(name in CONFIG["weights"], "Unknown fusion channel")
        seen = set()
        for h in hits:
            cid = h.row["chunk_id"]
            require(h.channel == name and cid not in seen and h.rank >= 1, "Invalid channel ranking")
            grouped[cid].append(h)
            seen.add(cid)
    ordered = []
    for cid, hits in grouped.items():
        first = hits[0]
        require(all((h.row["input_key"], h.row["parent_id"], h.geography, h.reason) ==
                    (first.row["input_key"], first.row["parent_id"], first.geography, first.reason)
                    for h in hits), "Channels disagree on occurrence identity or eligibility")
        score = sum(Fraction(CONFIG["weights"][h.channel], CONFIG["rrf_k"] + h.rank) for h in hits)
        # Explicit secondary district-parent context stays behind district-local evidence.
        ordered.append((first.reason.startswith("explicit broader"), -score, cid, hits))
    selected = []
    inputs, parents = set(), set()
    for _, score, _, hits in sorted(ordered):
        key, parent = hits[0].row["input_key"], hits[0].row["parent_id"]
        if key in inputs or parent in parents:
            continue
        inputs.add(key)
        parents.add(parent)
        selected.append((float(-score), hits))
        if len(selected) == limit:
            break
    return selected


class Hybrid:
    def __init__(self, adapter, *, pack=True):
        self.adapter = adapter
        self.pack = pack
        reader = adapter.reader
        require(reader.seal["model"] == exact.MODEL and reader.seal["dimensions"] == exact.DIM and
                reader.seal["unique_vectors"] == 661712 and reader.seal["chunk_mappings"] == 664983,
                "Accepted dense inventory differs")
        inventory = Path(reader.seal["geographic_inventory"])
        self.sealed = {Path(path): stamp(Path(path)) for path in pinned_paths(adapter)}
        require(index.digest(inventory) == index.read(index.OUT / "manifest.json")["inventory_pin"],
                "Source inventory geography pin differs")
        self.geography = Geography(adapter.db, inventory)
        require(all(stamp(path) == pin for path, pin in self.sealed.items()),
                "Accepted files changed while initializing hybrid retrieval")
        self.active = None

    def scope(self, context: Context, *, facts=(), dense=True):
        self.active = None  # Release any previous packed scope before the next allocation.
        prepared = ExactScope(self.adapter, pack=self.pack)
        prepared.files.update(self.sealed)
        prepared.check()
        allowed = self.geography.allowed(context, facts)
        self.adapter.scope(allowed)
        if self.adapter.scoped and dense:
            self.counts = prepared.prepare()
        else:
            self.counts = (dict(occurrences=self.adapter.db.execute("select count(*) from allowed").fetchone()[0],
                                unique_keys=None) if self.adapter.scoped else
                           dict(occurrences=664983, unique_keys=661712))
        self.context = context
        self.active = prepared

    def _dense(self, query, vector, text):
        require(query.vector_key == input_key(exact.MODEL, "query", text), "Query-role vector key differs")
        if self.adapter.scoped:
            return self.active.search(vector, exact.MODEL, CONFIG["depth"])
        return exact.exact(self.adapter.reader.blocks(4096), vector, exact.MODEL, CONFIG["depth"])

    def _expand(self, hits):
        db = self.adapter.db
        join = "join allowed a using(chunk_id)" if self.adapter.scoped else ""
        labels = "a.reason,a.evidence_type" if self.adapter.scoped else "'unscoped','unknown'"
        for rank, hit in enumerate(hits, 1):
            row = db.execute(f"""select o.*, {labels} from occurrence o {join}
                    where o.input_key=? order by o.chunk_id limit 1""", (hit.key,)).fetchone()
            require(row is not None, "Cannot expand a vector within its admitted occurrence set")
            yield Hit(row, "dense", rank, hit.score, row[-2], row[-1])

    def channels(self, query, vector=None, *, mode="hybrid", use_english=False):
        require(mode in ("hybrid", "lexical", "dense") and self.active is not None,
                "Hybrid scope or mode is invalid")
        self.active.check()
        text = query.text(use_english)
        output, timings, scanned = {}, {}, 0
        if mode in ("hybrid", "dense"):
            start = perf_counter()
            hits, scanned = self._dense(query, vector, text)
            timings["dense"] = perf_counter() - start
            start = perf_counter()
            output["dense"] = list(self._expand(hits))
            timings["occurrence_expansion"] = perf_counter() - start
        if mode in ("hybrid", "lexical"):
            start = perf_counter()
            require(len(query.phrase_terms) <= 1, "Only one explicit phrase is supported")
            surface = query.phrase_terms[0] if query.phrase_terms else text
            output["lexical"] = [Hit(row, "lexical", rank, score, reason, geo)
                for row, rank, score, reason, geo in self.adapter._lexical_hits(
                    surface, k=CONFIG["depth"], phrase=bool(query.phrase_terms), max_per_input=1)]
            timings["lexical"] = perf_counter() - start
        return output, timings, scanned

    def results(self, channels):
        """Return original text and required provenance for final ranked evidence only."""
        start = perf_counter()
        picks = fuse(channels)
        fusion = perf_counter() - start
        start = perf_counter()
        evidence = []
        for score, hits in picks:
            first = hits[0]
            chunk = self.adapter.reader._metadata(first.row)
            article = chunk["article"]
            require((article["page_id"], article["revision"]) ==
                    (first.row["page_id"], first.row["revision"]), "Evidence locator or revision differs")
            # Candidate is the Stage 4B channel contract. Both channels share its locator and snapshot restrictions.
            locator = {k: first.row[k] for k in ("part", "row_group", "row_offset", "page_id", "revision")}
            locator.update({k: article[k] for k in ("title", "section_path", "source_url", "license", "attribution")})
            locator.update(geography_ref=chunk["geography"]["evidence_ref"], catalog_id=chunk["catalog_id"])
            candidates = [lexical.Candidate(h.row["chunk_id"], h.row["input_key"], h.row["parent_id"], h.channel,
                h.score, h.rank, h.reason, h.geography, locator, chunk["freshness"]) for h in hits]
            evidence.append(dict(fusion_score=score, candidates=candidates, chunk=chunk,
                                 geography=self.adapter.reader.geography(chunk),
                                 passage_location=passage_location(chunk, first.reason)))
        return evidence, dict(fusion=fusion, metadata=perf_counter() - start)

    def retrieve(self, query, vector=None, *, mode="hybrid", use_english=False):
        start = perf_counter()
        channels, times, scanned = self.channels(query, vector, mode=mode, use_english=use_english)
        evidence, stages = self.results(channels)
        return dict(schema="travelmind.local-retrieval/1", query=query, context=self.context, evidence=evidence,
            coverage=self.counts | dict(vectors_scored=scanned, returned=len(evidence)),
            state="empty" if not evidence else "undersized" if len(evidence) < CONFIG["k"] else "retrieved",
            answer_support="requires_evidence_validation", independent_passage_location="not_inferred_from_article",
            timings=times | stages | {"total_seconds": perf_counter() - start})


def passage_location(chunk, reason):
    if reason in ("verified_entity", "verified_passage"):
        return reason
    heading = chunk["article"]["section_path"].casefold().split(" > ")
    if any(x in {"go next", "nearby", "day trips", "excursions"} for x in heading):
        return "possible_excursion_or_onward_reference"
    if chunk["catalog_id"]:
        return "linked_catalog_entity_location_unverified"
    return "unresolved_passage_location"


def catalog_signals(ids, path=Settings.pois_path):
    """Expose source-linked point/conflict evidence without promoting nearest settlements."""
    require(len(ids) <= 4096, "Catalog inspection exceeded bounded candidate union")
    if not ids:
        return {}
    before = stamp(path)
    with duckdb.connect(config={"threads": "1", "memory_limit": "128MB"}) as connection:
        rows = connection.execute("""select poi_id, wv_source_id, article_id, boundary_iso2,
            country_boundary_status, source_country_iso2, geo_candidate_geonameid, geo_candidate_status
            from read_parquet(?) where poi_id in (select unnest(?))""", [str(path), list(ids)]).fetchall()
    require(before == stamp(path), "Catalog changed during lookup")
    output = {}
    for key, listing, page, point, status, claim, nearby, nearby_status in rows:
        require(key not in output, "Catalog identity is not unique")
        output[key] = dict(source_listing_id=listing, source_article_id=page, point_country=point,
            country_status=status, source_country_claim=claim, heuristic_nearby_id=nearby,
            heuristic_nearby_status=nearby_status, reliable_settlement=None)
    return output
