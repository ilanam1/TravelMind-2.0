import asyncio

import duckdb
import httpx
import pytest

from backend.config import Settings
from backend.main import create_app


@pytest.fixture
def get():
    def request(app, path, params=None):
        async def send():
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                return await client.get(path, params=params)

        return asyncio.run(send())

    return request


def write_identity_parquet(path, rows):
    defaults = {
        "poi_id": "osm:Italy:node:7000", "name": "Synthetic Museum", "latitude": 41.9,
        "longitude": 12.5, "source_type": "osm_only", "osm_source_id": "Italy:node:7000",
        "wv_source_id": None, "article_id": None, "article_title": None,
        "matching_method": None, "resolution_status": None,
    }
    with duckdb.connect() as db:
        db.execute("""CREATE TABLE source (
            poi_id VARCHAR, name VARCHAR, latitude DOUBLE, longitude DOUBLE, source_type VARCHAR,
            osm_source_id VARCHAR, wv_source_id VARCHAR, article_id VARCHAR, article_title VARCHAR,
            matching_method VARCHAR, resolution_status VARCHAR
        )""")
        db.executemany("INSERT INTO source VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       [tuple((defaults | row).values()) for row in rows])
        db.table("source").write_parquet(str(path))
    return path


@pytest.fixture
def identity_parquet(tmp_path):
    def write(filename, rows):
        return write_identity_parquet(tmp_path / filename, rows)

    return write


@pytest.fixture(scope="module")
def fixture_settings(tmp_path_factory):
    folder = tmp_path_factory.mktemp("catalog")
    settings = Settings(geonames_path=folder / "places.parquet", pois_path=folder / "pois.parquet")

    places = [
        ("0001", "Paris", "Paris", "Lutèce, Paname", "FR", "11", "75", 48.85, 2.35, "Europe/Paris", 2_100_000, "capital"),
        ("0002", "Paris", "Paris", "Town of Paris", "US", "TX", "277", 33.66, -95.56, "America/Chicago", 25_000, "populated_place"),
        ("0003", "München", "Munchen", "Munich, Monaco di Baviera", "DE", "02", None, 48.14, 11.58, "Europe/Berlin", 1_500_000, "populated_place"),
        ("0004", "Tokyo", "Tokyo", "東京, Tōkyō", "JP", "40", None, 35.69, 139.69, "Asia/Tokyo", 9_700_000, "capital"),
        ("0005", "Missingville", "Missingville", None, "US", None, None, None, 10.0, None, 50, "populated_place"),
        ("0006", "Invalidville", "Invalidville", None, "US", None, None, float("nan"), 10.0, None, 50, "populated_place"),
        ("0007", "Parish", "Parish", None, "US", None, None, 43.0, -76.0, "America/New_York", 3_000_000, "populated_place"),
        ("0010", "Duplicate One", None, None, "US", None, None, 30.0, 10.0, None, 50, "populated_place"),
        ("0010", "Duplicate Two", None, None, "FR", None, None, 31.0, 10.0, None, 50, "populated_place"),
        ("0011", "Invalid Country", None, None, "FRX", None, None, 30.0, 10.0, None, 50, "populated_place"),
        ("0012", "Invalid Timezone", None, None, "FR", None, None, 30.0, 10.0, "Invalid/Zone", 50, "populated_place"),
        ("0013", "Missing Timezone", None, None, "FR", None, None, 30.0, 10.0, None, 50, "populated_place"),
    ]
    poi_rows = [
        ("a-near", "Central Museum", 10, 20, "sightseeing", "node:100", "wv_first", False),
        ("b-same", "Central Museum", 10, 20, "sightseeing", "node:200", None, True),
        ("c-north", "North Cafe", 10.1, 20, "food_drink", "node:300", None, True),
        ("d-corner", "Outside the Circle", 10.09, 20.09, "nature", None, "wv_corner", True),
        ("e-far", "Far Park", 10.3, 20, "nature", "node:400", None, True),
        ("blank", " \t  ", 10, 20, "nature", None, "wv_blank", True),
        ("missing-name", None, 10, 20, "nature", None, "wv_missing", True),
        (None, "Missing ID", 10, 20, "nature", None, "wv_missingid", True),
        ("nan", "Invalid latitude", float("nan"), 20, "nature", None, "wv_nan", True),
        ("infinite", "Invalid longitude", 10, float("inf"), "nature", None, "wv_inf", True),
        ("missing", "No latitude", None, 20, "nature", None, "wv_null", True),
        ("longitude-over", "Invalid high longitude", 10, 181, "nature", None, "wv_bad_lon", True),
        ("latitude-over", "Invalid high latitude", 91, 0, "nature", None, "wv_bad_lat", True),
        ("sentinel", "Null Island sentinel", 0, 0, "nature", None, "wv_sentinel", True),
        ("equatorial", "Valid Equatorial POI", 0, 0.01, None, "node:500", None, False),
        ("east", "East of Greenwich", 10, 179.99, "nature", "node:600", None, True),
        ("west", "West of Greenwich", 10, -179.95, "nature", "node:700", None, True),
        ("dateline-far", "Far from the Dateline", 10, 179.5, "nature", "node:800", None, True),
        ("polar", "Across the Pole", 89.95, 180, "nature", "node:900", None, True),
    ]

    with duckdb.connect() as db:
        db.execute("""CREATE TABLE geonames (
            geonameid VARCHAR, name VARCHAR, asciiname VARCHAR, alternatenames VARCHAR, country_code VARCHAR,
            admin1_code VARCHAR, admin2_code VARCHAR, latitude DOUBLE, longitude DOUBLE, timezone VARCHAR,
            population BIGINT, destination_type VARCHAR
        )""")
        db.executemany("INSERT INTO geonames VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", places)
        db.table("geonames").write_parquet(str(settings.geonames_path))
        db.execute("""CREATE TABLE local_pois (
            poi_id VARCHAR, name VARCHAR, latitude DOUBLE, longitude DOUBLE, travel_category VARCHAR,
            osm_source_id VARCHAR, wv_source_id VARCHAR, route_eligible BOOLEAN, country_iso2_for_use VARCHAR,
            source_type VARCHAR
        )""")
        db.executemany("INSERT INTO local_pois VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, 'fixture')", poi_rows)
        db.table("local_pois").write_parquet(str(settings.pois_path))

    return settings


@pytest.fixture(scope="module")
def app(fixture_settings):
    return create_app(fixture_settings)
