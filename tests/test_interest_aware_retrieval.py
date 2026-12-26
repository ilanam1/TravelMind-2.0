from hashlib import file_digest

import duckdb

from backend.db import DuckDBQueryService
from backend.pois import POISearchService
from backend.recommendations.catalog import RecommendationCatalog
from backend.recommendations.features import FEATURE_ARTIFACT
from backend.recommendations.preferences import Interest
from backend.recommendations.ranking import Constraints, prepare_candidates


def test_section_reserve_is_deterministic_diverse_and_respects_catalog_eligibility(tmp_path):
    path = tmp_path / "catalog.parquet"
    artifact = tmp_path / FEATURE_ARTIFACT
    with duckdb.connect() as db:
        db.execute("CREATE TABLE rows (poi_id VARCHAR, latitude DOUBLE, travel_category VARCHAR)")
        db.executemany("INSERT INTO rows VALUES (?, ?, ?)", [
            *[(f"near-{i}", 10 + i / 1000, "sightseeing") for i in range(1, 11)],
            ("near-park", 10.02, "nature"),
            ("wv:wv_01", 10.04, "sightseeing"), ("wv:wv_01", 10.04, "sightseeing"),  # exact duplicate
            ("wv:wv_02", 10.03, "activities"), ("wv:wv_03", 10.029, "support"),
            ("wv:wv_04", 10.042, "sightseeing"), ("wv:wv_05", 10.8, "sightseeing"),  # outside radius
            ("wv:wv_06", 10.03, "sightseeing"), ("wv:wv_06", 10.031, "sightseeing"),  # conflicting ID
            ("wv:wv_07", 10.025, "sightseeing"), ("tm:internal", 10, "sightseeing"),
            ("hotel", 10.02, "accommodation"),
        ])
        db.sql("""
            SELECT *, poi_id AS name, 10.0::DOUBLE AS longitude, 'US' AS country_iso2_for_use,
                CASE WHEN starts_with(poi_id, 'wv:') THEN 'wikivoyage_only' END AS source_type,
                CASE WHEN starts_with(poi_id, 'wv:') THEN substring(poi_id, 4) END AS wv_source_id,
                NULL::VARCHAR AS osm_source_id, NULL::VARCHAR AS primary_category,
                NULL::VARCHAR AS travelmind_categories, 'see' AS listing_type
            FROM rows
        """).write_parquet(str(path))
        with path.open("rb") as source:
            digest = file_digest(source, "sha256").hexdigest()
        db.execute("CREATE TABLE evidence (listing VARCHAR, interest VARCHAR, section INTEGER, catalog_sha256 VARCHAR)")
        db.executemany("INSERT INTO evidence VALUES (?, ?, ?, ?)", [
            ("wv_01", "history_culture", 1, digest), ("wv_02", "history_culture", 2, digest),
            ("wv_03", "history_culture", 3, digest), ("wv_04", "museums_art", 4, digest),
            ("wv_05", "history_culture", 5, digest), ("wv_06", "history_culture", 6, digest),
            ("wv_07", "history_culture", 7, digest), ("wv_07", "museums_art", 8, digest),
        ])
        db.sql("""
            SELECT 'wv:' || listing AS poi_id, listing AS wv_source_id, '10' AS article_id, interest,
                'enwikivoyage:10:' || listing || ':wv_section_' || section AS evidence_ref,
                'section_title' AS source_field, 'fixture' AS matched_value, 0.8::DOUBLE AS strength,
                'catalog-interest-v2' AS mapping_version, 'source_section_classification' AS evidence_status,
                catalog_sha256
            FROM evidence
        """).write_parquet(str(artifact))

    service = DuckDBQueryService()
    catalog = RecommendationCatalog(service, path)
    bounds = Constraints(radius_km=6, excluded_categories={"activities"})
    balanced = catalog.retrieve(10, 10, bounds, limit=6)
    params = {"limit": 6, "requested_interests": (Interest.HISTORY_CULTURE, Interest.MUSEUMS_ART), "section_reserve": 2}
    aware = catalog.retrieve(10, 10, bounds, **params)
    assert aware == catalog.retrieve(10, 10, bounds, **params)
    assert aware.enrichment_status == "matched" and aware.reserved_count == 2
    assert aware.section_available == {Interest.HISTORY_CULTURE: 1, Interest.MUSEUMS_ART: 1}
    assert aware.excluded_category == 3 and aware.invalid == 1
    assert aware.duplicate_rows == 3 and aware.conflicting_ids == 1
    ids = [candidate.poi_id for candidate in aware.candidates]
    assert len(ids) == len(set(ids)) == len(balanced.candidates) == 6
    assert ids[:4] == [candidate.poi_id for candidate in balanced.candidates[:4]]
    assert ids[-2:] == ["wv:wv_01", "wv:wv_04"]
    assert "near-park" in ids
    assert all(item.distance_km <= 6 and item.category not in {"activities", "support", "accommodation"}
               for item in aware.candidates)
    prepared = prepare_candidates(aware.candidates, bounds)
    assert prepared.counts.duplicate_rows == 0
    assert {feature.interest for _, profile in prepared.candidates for feature in profile.features} >= {
        Interest.HISTORY_CULTURE, Interest.MUSEUMS_ART,
    }
    assert [item.poi_id for item in POISearchService(service, path).search(10, 10, 6, None, 2)] == [
        "tm:internal", "near-1",
    ]

    artifact.write_bytes(b"unreadable synthetic artifact")
    fallback = catalog.retrieve(10, 10, bounds, **params)
    assert fallback.enrichment_status == "unavailable" and fallback.reserved_count == 0
    assert [item.poi_id for item in fallback.candidates] == [item.poi_id for item in balanced.candidates]
