from contextlib import closing
from fractions import Fraction
import json
import sqlite3

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from evaluation.corpus_full.inventory import SCHEMA as INVENTORY_SCHEMA
from evaluation.corpus_pilot.geographic_context import title_key
from evaluation.exact_retrieval import store as exact
from evaluation.geographic_hybrid import dense, geography as geo
from evaluation.geographic_hybrid.__main__ import score, summary
from evaluation.geographic_hybrid.retrieval import Hit, Query, fuse, passage_location
from evaluation.lexical_index.retrieval import AllowedOccurrence
from test_wikivoyage_exact_store import configured
from test_wikivoyage_lexical_index import lexical


@pytest.fixture
def geography(tmp_path):
    path = tmp_path / "inventory.sqlite"
    sites = [
        ("1", "Paris", "settlement", "2988507", "FR", "corroborated_claim", None, (), False),
        ("2", "Paris/West", "district", None, "FR", "corroborated_claim", "2988507", ("1",), False),
        ("3", "Paris (Texas)", "settlement", "4717560", "US", "corroborated_claim", None, (), False),
        ("4", "France", "country", None, "FR", "corroborated_claim", None, (), False),
        ("5", "Touring region", "region", None, "FR", "corroborated_claim", None, ("6",), False),
        ("6", "Crossroads", "settlement", "332", "FR", "corroborated_claim", None, ("5",), False),
        ("7", "Unplaced", "settlement", None, None, "point_only", None, (), False),
        ("8", "Border site", "settlement", "333", "US", "corroborated_claim", None, ("5",), True),
        ("9", "Across the border", "settlement", "334", "US", "corroborated_claim", None, ("5",), False),
        ("10", "Local sibling", "settlement", "335", "FR", "claim_only", None, (), False),
        ("11", "Heuristic country", "region", None, "FR", "corroborated_parent_name_candidate", None, (), False),
    ]
    with closing(sqlite3.connect(path)) as source:
        source.executescript(INVENTORY_SCHEMA)
        with source:
            for page, title, scope, settlement, country, strength, parent, edges, conflict in sites:
                state = dict(scope=scope, direct_geonameid=settlement,
                    direct_disposition="accepted" if settlement else "unresolved",
                    country_context_code=country, country_context_disposition=strength, country_conflict=conflict,
                    district_parent_settlement={"geonameid": parent} if parent else None,
                    parent_page_relationships=[dict(page_id=e, disposition="resolved") for e in edges])
                source.execute("insert into pages values (?,?,?,?,?,?,?)", (page, 0, title, title_key(title), "0", "1", "{}"))
                source.execute("insert into context values (?,?)", (page, json.dumps(state)))
    with closing(sqlite3.connect("file::memory:", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.executescript("""create table occurrence(chunk_id text primary key, page_id text);
                            create index on_page on occurrence(page_id,chunk_id);""")
        db.executemany("insert into occurrence values (?,?)", ((f"hit-{r[0]}", r[0]) for r in sites))
        yield geo.Geography(db, path)


def target(geography, scope, identity, origin="explicit_query"):
    value = geography.by_id(scope, identity, origin)
    return geo.Context(scope, origin, (value,))


def test_explicit_scope_overrides_trip_and_preserves_ambiguity(geography, tmp_path):
    trip = target(geography, "settlement", "4717560", "trusted_trip")
    explicit = target(geography, "settlement", "2988507")
    assert geo.context_for(explicit=explicit, trip=trip) == explicit
    dataset = tmp_path / "geonames.parquet"
    pq.write_table(pa.table(dict(name=["Paris", "Paris"], asciiname=["Paris", "Paris"],
        alternatenames=["París", ""], country_code=["FR", "US"], geonameid=["2988507", "4717560"])), dataset)
    ambiguous = geography.resolve("Paris", scope="settlement", origin="explicit_query", geonames=dataset)
    assert ambiguous.scope == "ambiguous"
    assert geo.context_for(explicit=ambiguous, trip=trip) == ambiguous
    assert list(geography.allowed(ambiguous)) == []
    resolved = geography.resolve("París", scope="settlement", origin="explicit_query", country="FR", geonames=dataset)
    assert resolved == explicit
    assert geography.allowed(geo.context_for(destination_independent=True)) is None
    assert not list(geography.allowed(geo.context_for()))
    with pytest.raises(ValueError, match="separate"):
        geo.context_for(trip=trip, oracle=explicit)


def test_eligibility_settlement_district_region_country_and_multiple(geography):
    settlement = target(geography, "settlement", "2988507")
    assert {r.chunk_id: r.evidence_type for r in geography.allowed(settlement)} == {
        "hit-1": "direct_settlement", "hit-2": "district_parent"}
    strict = target(geography, "district", "2")
    assert {r.chunk_id for r in geography.allowed(strict)} == {"hit-2"}
    broader = geo.Context(strict.scope, strict.origin, strict.targets, allow_broader=True)
    assert {r.chunk_id for r in geography.allowed(broader)} == {"hit-2"}
    region = target(geography, "region", "5")
    assert {r.chunk_id: r.evidence_type for r in geography.allowed(region)} == {
        "hit-5":"tourism_hierarchy", "hit-6":"tourism_hierarchy"}
    country = target(geography, "country", "FR")
    assert {r.chunk_id for r in geography.allowed(country)} == {
        "hit-1","hit-2","hit-4","hit-5","hit-6","hit-10"}
    multiple = geo.Context("multiple", "explicit_query", (*settlement.targets,
        *target(geography, "settlement", "4717560").targets))
    assert {r.chunk_id for r in geography.allowed(multiple)} == {"hit-1","hit-2","hit-3"}
    with pytest.raises(ValueError, match="accepted"):
        geography.by_id("settlement", "333", "explicit_query")
    geography.db.execute("delete from occurrence where chunk_id='hit-2'")
    assert not list(geography.allowed(strict))
    assert {r.chunk_id for r in geography.allowed(broader)} == {"hit-1"}


def test_entity_and_cross_border_passage_override_article_scope(geography):
    france = target(geography, "settlement", "2988507")
    us = target(geography, "settlement", "4717560")
    facts = (geo.OccurrenceLocation("hit-1", us.targets[0], "verified_passage"),
             geo.OccurrenceLocation("hit-3", france.targets[0], "verified_entity"))
    allowed = {r.chunk_id: r.reason for r in geography.allowed(france, facts)}
    assert set(allowed) == {"hit-2", "hit-3"} and allowed["hit-3"] == "verified_entity"
    assert passage_location({"article":{"section_path":"Go next"},"catalog_id":"wv:123"}, "") == (
        "possible_excursion_or_onward_reference")
    assert passage_location({"article":{"section_path":"See"},"catalog_id":"wv:123"}, "") == (
        "linked_catalog_entity_location_unverified")


@pytest.mark.parametrize("pack", [True, False])
def test_rank_equivalence_and_shared_vector_scope(lexical, pack):
    adapter, reader = lexical
    adapter.scope([AllowedOccurrence(c,"fixture","direct_settlement") for c in ("b","c")])
    prepared = dense.ExactScope(adapter, pack=pack)
    assert prepared.prepare() == {"occurrences":2, "unique_keys":2}
    query = reader.vector("reuse")
    observed, count = prepared.search(query, exact.MODEL, 10)
    old, _ = adapter.dense_hits(query, exact.MODEL, k=10, block_rows=1)
    assert count == 2 and observed == old and [h.key for h in observed] == ["new","reuse"]
    assert [r.chunk_id for r in adapter.expand_dense(observed,k=10,max_per_input=1)] == ["c","b"]
    adapter.scope([])
    with pytest.raises(ValueError, match="replaced"):
        prepared.search(query, exact.MODEL, 10)
    empty = dense.ExactScope(adapter)
    empty.prepare()
    assert empty.search(query, exact.MODEL, 10) == ([],0)


def test_resource_and_cache_invalidation(lexical, tmp_path, monkeypatch):
    adapter, reader = lexical
    adapter.scope([AllowedOccurrence("a","fixture","direct_settlement")])
    cache = dense.ExactScope(adapter)
    file = tmp_path / "bound-pin"
    file.write_bytes(b"expected pin")
    cache.remember([file])
    cache.prepare()
    expected = reader.vector("reuse")
    file.write_bytes(b"changed pin")
    with pytest.raises(ValueError, match="sealed files"):
        cache.search(expected, exact.MODEL, 10)
    monkeypatch.setattr(exact, "windows_memory", lambda:0)
    with pytest.raises(ValueError, match="RAM"):
        dense.ExactScope(adapter).prepare()


def item(cid, channel, rank, *, key=None, parent=None):
    return Hit(dict(chunk_id=cid,input_key=key or cid,parent_id=parent or cid), channel, rank, -0.25,
               "fixture", "direct_settlement")


def test_exact_rrf_ties_empty_channels_and_evidence_diversity():
    first = item("x", "lexical", 1)
    two = item("y", "lexical", 2)
    result = fuse({"lexical":[first,two],"dense":[item("y","dense",1),item("x","dense",2)]})
    assert [r[1][0].row["chunk_id"] for r in result] == ["x","y"]
    assert result[0][0] == float(Fraction(1,61) + Fraction(1,62))
    limited = fuse({"lexical":[first,item("z","lexical",2,key="x"),item("w","lexical",3,parent="x"),two],
                    "dense":[]})
    assert [h[1][0].row["chunk_id"] for h in limited] == ["x","y"]
    assert fuse({"dense":[]}) == []


def test_multilingual_query_preserves_original_and_requires_provenance():
    hebrew = Query("ירושלים", "he", canonical_english="Jerusalem", transformation="oracle_paired_english")
    assert hebrew.text() == "ירושלים"
    assert hebrew.text(True) == "Jerusalem"
    russian = Query("Москва", "ru", entity_names=("Большой театр",))
    assert russian.text() == "Москва"
    with pytest.raises(ValueError, match="provenance"):
        Query("Москва", "ru", canonical_english="Moscow").text()


def test_metrics_suppress_unjudged_top_k_and_incomplete_pool():
    ranked = dict(intent="D01", language="en", policy="scoped_hybrid", local_seconds=0.01,
        hits=[dict(evidence_id="unjudged", passage_location="unresolved_passage_location",
                   channels=[{"geographic_evidence_type": "direct_settlement"}])])
    labels = {("D01", "prior"): dict(judgment_status="judged", relevance_grade=3,
        geography="compatible", freshness="snapshot_context", supports_complete_answer="yes")}
    measured = score([ranked], set(labels) | {("D01", "unjudged")}, labels)
    assert measured[0]["returned"] == 1 and measured[0]["judged"] == 0
    assert all(measured[0][metric] is None for metric in ("recall", "precision", "rr", "ndcg", "geographic_mismatch"))
    assert all(row["recall"]["value"] is None for row in summary(measured))
