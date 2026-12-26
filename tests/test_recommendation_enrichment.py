import duckdb
import pytest

from backend.config import Settings
from backend.db import DuckDBQueryService
from backend.recommendations.catalog import RecommendationCatalog, read_section_features
from backend.recommendations.enrichment import build_artifact, templates
from backend.recommendations.features import (
    FEATURE_ARTIFACT, LEGACY_MAPPING_VERSION, CatalogCandidate, FeatureEvidence, FeatureStatus, MappedFeature, map_features,
)
from backend.recommendations.preferences import Interest
from backend.recommendations.ranking import Constraints, recommend


@pytest.fixture
def snapshots(tmp_path):
    catalog, listings, sections = (tmp_path / f"{name}.parquet" for name in ("catalog", "listings", "sections"))
    with duckdb.connect() as db:
        db.execute("""CREATE TABLE w (
            article_id VARCHAR, listing_id VARCHAR, listing_type VARCHAR, latitude_raw VARCHAR,
            longitude_raw VARCHAR, description_raw VARCHAR, wikidata VARCHAR, description_clean VARCHAR
        )""")
        db.executemany("INSERT INTO w VALUES (?, ?, ?, ?, ?, ?, ?, ?)", [
            ("10", "wv_1", "see", "10.000", "10", "Gallery [[art|collection]].", "Q1", "Gallery collection."),
            ("10", "wv_2", "see", "10.5", "10", "Gallery [[art|collection]].", "Q1", "Same description, other coordinates"),
            ("20", "wv_3", "see", "10.000", "10", "Gallery [[art|collection]].", "Q1", "Other article"),
            ("10", "wv_4", "see", "10.0001", "10", "Duplicate source signature.", "", "One"),
            ("10", "wv_5", "see", "10.0001", "10", "Duplicate source signature.", "", "Two"),
            ("10", "wv_6", "see", "10.0002", "10", "Repeated in two sections.", "", "Repeated"),
            ("10", "wv_7", "drink", "10.0003", "10", "Serves coffee.", "", "Coffee"),
            ("10", "wv_8", "do", "10.0004", "10", "A climb.", "", "Climb"),
            ("10", "wv_9", "see", "10.0005", "10", "A beach.", "", "Beach"),
            ("10", "wv_10", "see", "10.0006", "10", "An old fort.", "", "Fort"),
            ("10", "wv_11", "drink", "10.0007", "10", "A dance club.", "", "Dance club"),
            ("10", "wv_12", "see", "10.0008", "10", "A museum.", "", "Museum"),
            ("10", "wv_13", "see", "10.0009", "10", "Another museum.", "", "Museum"),
        ])
        db.table("w").write_parquet(str(listings))
        sql = """SELECT 'wv:' || listing_id AS poi_id, listing_id AS wv_source_id, article_id, listing_type,
            CASE WHEN listing_id='wv_13' THEN 'different' ELSE description_clean END AS description,
            CASE WHEN listing_id='wv_12' THEN 'matched' ELSE 'wikivoyage_only' END AS source_type,
            'Same display name' AS name, 10::DOUBLE AS longitude, latitude_raw::DOUBLE AS latitude,
            CASE WHEN listing_id='wv_2' THEN 'support' WHEN listing_id='wv_3' THEN 'accommodation'
                ELSE 'sightseeing' END AS travel_category, 'IT' AS country_iso2_for_use,
            NULL::VARCHAR AS osm_source_id, NULL::VARCHAR AS primary_category, NULL::VARCHAR AS travelmind_categories
            FROM w"""
        db.sql(sql).write_parquet(str(catalog))
        db.execute("CREATE TABLE s (article_id VARCHAR, section_id VARCHAR, section_title VARCHAR, section_path VARCHAR, text_raw VARCHAR)")
        db.executemany("INSERT INTO s VALUES (?, ?, ?, ?, ?)", [
            ("10", "wv_section_1", "Museums", "See > Museums",
             "{{see|name=Other|lat=10|long=10|wikidata=Q1|content=Gallery [[art|collection]].}} "
             "{{see|lat=10.0001|long=10|content=Duplicate source signature.}} "
             "{{see|lat=10.0002|long=10|content=Repeated in two sections.}} "
             "{{see|lat=10.0008|long=10|content=A museum.}} "
             "{{see|lat=10.0009|long=10|content=Another museum.}}"),
            ("10", "wv_section_2", "Castles", "See > Castles",
             "{{see|lat=10.0002|long=10|content=Repeated in two sections.}} "
             "{{see|lat=10.0006|long=10|content=An old fort.}}"),
            ("10", "wv_section_3", "Coffee", "Drink > Coffee", "{{drink|lat=10.0003|long=10|content=Serves coffee.}}"),
            ("10", "wv_section_4", "Rock climbing", "Do > Rock climbing", "{{do|lat=10.0004|long=10|content=A climb.}}"),
            ("10", "wv_section_5", "Beaches", "See > Beaches", "{{see|lat=10.0005|long=10|content=A beach.}}"),
            ("10", "wv_section_6", "Dance clubs", "Drink > Dance clubs",
             "{{drink|lat=10.0007|long=10|content=A dance club.}}"),
            ("20", "wv_section_7", "Museums", "Sleep > Museums",
             "{{see|lat=10|long=10|wikidata=Q1|content=Gallery [[art|collection]].}}"),
        ])
        db.table("s").write_parquet(str(sections))
    return catalog, listings, sections


def test_nested_wikitext_is_preserved_and_comments_and_duplicate_keys_are_ignored():
    text = """<!-- {{see|lat=1|long=2}} --> <nowiki>{{see|lat=1|long=2}}</nowiki>
    {{see|lat=1|long=2|content=[[site|label]] {{nested|parameter=value}}}}
    {{see|lat=1|lat=2|long=3}}"""
    assert list(templates(text)) == [
        ("see", {"lat": "1", "long": "2", "content": "[[site|label]] {{nested|parameter=value}}"}),
    ]


def test_build_uses_exact_source_keys_and_preserves_covariates(snapshots):
    catalog, listings, sections = snapshots
    artifact = catalog.with_name(FEATURE_ARTIFACT)
    stats = build_artifact(catalog, listings, sections, artifact)
    assert stats == {"parsed_assertions": 11, "linked_listings": 9, "ambiguous_listings": 1, "feature_rows": 6}
    db = DuckDBQueryService()
    found = read_section_features(db, catalog, artifact)
    assert {key: values[0].interest for key, values in found.items()} == {
        "wv:wv_1": Interest.MUSEUMS_ART, "wv:wv_7": Interest.FOOD, "wv:wv_8": Interest.ADVENTURE,
        "wv:wv_9": Interest.BEACHES, "wv:wv_10": Interest.HISTORY_CULTURE, "wv:wv_11": Interest.NIGHTLIFE,
    }
    assert found["wv:wv_1"][0].evidence.reference == "enwikivoyage:10:wv_1:wv_section_1"
    assert set(read_section_features(db, catalog, artifact, ["wv:wv_1"])) == {"wv:wv_1"}
    assert not read_section_features(db, listings, artifact)
    with pytest.raises(FileExistsError):
        build_artifact(catalog, listings, sections, artifact)
    with pytest.raises(ValueError):
        build_artifact(catalog, listings, sections, listings)


def test_reader_preserves_eligibility_counts_and_exposes_features(snapshots):
    catalog, listings, sections = snapshots
    artifact = catalog.with_name(FEATURE_ARTIFACT)
    build_artifact(catalog, listings, sections, artifact)
    reader = RecommendationCatalog(DuckDBQueryService(), catalog)
    constraints = Constraints(radius_km=100)
    pool = reader.retrieve(10, 10, constraints)
    assert pool.within_radius == 13 and pool.eligible_within_radius == 11
    assert {row.category for row in pool.candidates} == {"sightseeing"}
    outcome = recommend(pool.candidates, constraints, global_preferences={"museums_art": 5})
    assert outcome.personalization_available and outcome.results[0].poi_id == "wv:wv_1"
    assert len(reader.retrieve(10, 10, constraints, eligible_only=False).candidates) == 13
    # The closest point here is support. Counts must survive an empty eligible pool.
    support_only = reader.retrieve(10.5, 10, Constraints(radius_km=0.1))
    assert support_only.within_radius == 1 and not support_only.candidates and support_only.eligible_within_radius == 0


def test_missing_and_conflicting_evidence_and_uncovered_profiles():
    row = CatalogCandidate(
        poi_id="wv:wv_1", name="Coffee shop", latitude=1, longitude=1, distance_km=1, category="nightlife",
        country_code=None, source_type="wikivoyage_only", osm_source_id=None, wv_source_id="wv_1", listing_type="drink",
    )
    assert map_features(row).status == FeatureStatus.UNMAPPED
    assert map_features(row, mapping_version=LEGACY_MAPPING_VERSION).features[0].interest == Interest.NIGHTLIFE
    coffee = MappedFeature(interest=Interest.FOOD, strength=0.8, evidence=FeatureEvidence(
        provider="wikivoyage", field="section_title", value="coffee", reference="enwikivoyage:10:wv_1:wv_section_7",
    ))
    club = MappedFeature(interest=Interest.NIGHTLIFE, strength=0.8, evidence=FeatureEvidence(
        provider="wikivoyage", field="section_title", value="dance clubs", reference="enwikivoyage:10:wv_1:wv_section_8",
    ))
    conflicting = row.model_copy(update={"section_features": (coffee, club)})
    assert map_features(conflicting).conflicting_sources and not map_features(conflicting).features
    assert map_features(row.model_copy(update={"section_features": (coffee, coffee)})).features == (coffee,)
    wrong_id = row.model_copy(update={"poi_id": "wv:wv_2", "wv_source_id": "wv_2", "section_features": (coffee,)})
    assert not map_features(wrong_id).features
    mixed = recommend([row.model_copy(update={"section_features": (coffee,)})], Constraints(radius_km=3),
                      global_preferences={"food": 3, "nightlife": 4})
    assert dict(mixed.interest_coverage) == {Interest.FOOD: 1, Interest.NIGHTLIFE: 0}
    assert mixed.unsupported_interests == (Interest.NIGHTLIFE,) and mixed.personalization_available
    assert mixed.results[0].matched_interests[0].evidence.reference == coffee.evidence.reference
    missing = recommend([row], Constraints(radius_km=3), global_preferences={"nightlife": 5})
    assert not missing.personalization_available and not missing.results[0].personalized
    assert missing.results[0].interest_score == 0 and missing.results[0].final_score == pytest.approx(10)


def test_local_snapshot_has_real_evidence_for_all_four_new_interests(tmp_path):
    catalog = Settings().pois_path
    artifact = catalog.with_name(FEATURE_ARTIFACT)
    if not artifact.is_file():
        source = catalog.parent.parent / "wikivoyage"
        artifact = tmp_path / FEATURE_ARTIFACT
        build_artifact(catalog, source / "wikivoyage_listings.parquet", source / "wikivoyage_sections.parquet", artifact)
    found = read_section_features(DuckDBQueryService(), catalog, artifact, [
        "wv:wv_0206834", "wv:wv_0113658", "wv:wv_0042783", "wv:wv_0231742", "wv:wv_0331734",
    ])
    assert {key: value[0].interest for key, value in found.items()} == {
        "wv:wv_0206834": Interest.MUSEUMS_ART, "wv:wv_0113658": Interest.BEACHES,
        "wv:wv_0042783": Interest.ADVENTURE, "wv:wv_0231742": Interest.HISTORY_CULTURE,
    }
