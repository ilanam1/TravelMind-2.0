import duckdb
import pytest
from functools import partial

from backend.config import Settings
from backend.db import DuckDBQueryService
from backend.destinations import DestinationSearchService
from backend.pois import POISearchService
from backend.recommendations.catalog import RecommendationCatalog
from backend.recommendations.evaluation import DESTINATIONS, REAL_PROFILES, compare
from backend.recommendations.features import LEGACY_MAPPING_VERSION, map_features
from backend.recommendations.ranking import Constraints, RankingMethod, prepare_candidates


@pytest.fixture
def small_catalog(tmp_path):
    path = tmp_path / "local.parquet"
    records = [
        ("n1", 179.96, "sightseeing", "sightseeing"),
        ("n2", 179.97, "sightseeing", "sightseeing"),
        ("n3", 179.98, "sightseeing", "sightseeing"),
        ("n4", 179.99, "sightseeing", "sightseeing"),
        ("n5", -179.99, "food_drink", "food_drink"),
        ("n6", -179.96, "nature", "nature"),
        ("outside", -179.60, "nature", "nature"),
    ]
    with duckdb.connect() as db:
        db.execute("""CREATE TABLE rows (
            poi_id VARCHAR, longitude DOUBLE, travel_category VARCHAR, primary_category VARCHAR
        )""")
        db.executemany("INSERT INTO rows VALUES (?, ?, ?, ?)", records)
        db.sql("""
            SELECT *, poi_id AS name, 1.0 AS latitude, 'ID' AS country_iso2_for_use,
                'osm_only' AS source_type, concat('Fixture:node:', poi_id) AS osm_source_id,
                NULL::VARCHAR AS wv_source_id, NULL::VARCHAR AS travelmind_categories, NULL::VARCHAR AS listing_type
            FROM rows
        """).write_parquet(str(path))
    return path


def test_diversified_pool_and_existing_nearest_discovery_across_antimeridian(small_catalog):
    db = DuckDBQueryService()
    discovery = POISearchService(db, small_catalog)
    catalog = RecommendationCatalog(db, small_catalog)
    constraints = Constraints(radius_km=20)
    nearest = discovery.search(1, 179.96, 20, None, 4)
    assert [item.poi_id for item in nearest] == ["n1", "n2", "n3", "n4"]
    assert [item.poi_id for item in discovery.search(1, 179.96, 20, ["nature"], 2)] == ["n6"]
    assert "primary_category" not in nearest[0].model_dump()
    pool = catalog.retrieve(1, 179.96, constraints, limit=4)
    assert pool.within_radius == 6
    assert [item.poi_id for item in pool.candidates] == ["n1", "n2", "n5", "n6"]
    assert pool == catalog.retrieve(1, 179.96, constraints, limit=4)
    assert catalog.retrieve(10, 10, constraints).within_radius == 0
    with pytest.raises(ValueError):
        catalog.retrieve(1, 179.96, constraints, limit=5_001)
    with pytest.raises(ValueError):
        catalog.retrieve(91, 0, constraints)


@pytest.mark.parametrize(("query", "country", "geonameid"), DESTINATIONS)
def test_real_catalog_baseline_behavior(query, country, geonameid):
    settings = Settings()
    db = DuckDBQueryService()
    destinations = DestinationSearchService(db, settings.geonames_path)
    destination = next(item for item in destinations.search(query, country, 15) if item.geonameid == geonameid)
    constraints = Constraints(radius_km=3)
    selection = RecommendationCatalog(db, settings.pois_path).retrieve(destination.latitude, destination.longitude, constraints)
    assert 0 < len(selection.candidates) <= 1_000
    assert selection.within_radius >= len(selection.candidates)
    pool = prepare_candidates(selection.candidates, constraints)
    assert any(profile.features for _, profile in pool.candidates)
    historical_baseline = prepare_candidates(
        selection.candidates, constraints, mapper=partial(map_features, mapping_version=LEGACY_MAPPING_VERSION),
    )
    near = compare(historical_baseline, REAL_PROFILES["history"], k=3)
    # An explicit distance request stays pure distance. (Before Stage 6.26 the legacy-mapped personalized order was identical to it;
    # now catalog prominence also orders places when no interest evidence separates them, so only the explicit method is pinned.)
    nearest = sorted(historical_baseline.candidates, key=lambda entry: (entry[0].distance_km, entry[0].poi_id))[:3]
    assert near[RankingMethod.DISTANCE]["ids"] == [entry[0].poi_id for entry in nearest]
    assert len(near[RankingMethod.PERSONALIZED]["ids"]) == 3
    for weights in REAL_PROFILES.values():
        outcomes = compare(pool, weights, k=3)
        assert len(outcomes) == 3
        assert all(row["constraint_violation_rate"] == 0 and row["ids"] for row in outcomes.values())
        assert all("ndcg_at_k" not in row for row in outcomes.values())
