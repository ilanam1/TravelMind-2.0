import pytest

from backend.config import Settings
from backend.main import create_app


@pytest.fixture(scope="module")
def real_app():
    settings = Settings()
    if not settings.geonames_path.is_file() or not settings.pois_path.is_file():
        pytest.skip("The repository's local Parquet snapshots are required for real-data smoke tests.")
    return create_app(settings)


@pytest.mark.parametrize(("name", "country", "geonameid", "timezone", "radius"), [
    ("Rome", "IT", "3169070", "Europe/Rome", 2),
    ("Bangkok", "TH", "1609350", "Asia/Bangkok", 3),
    ("Paris", "FR", "2988507", "Europe/Paris", 4),
])
def test_real_destination_and_pois(get, real_app, name, country, geonameid, timezone, radius):
    destination = get(real_app, "/destinations/search", {"q": name, "country_code": country})
    assert destination.status_code == 200
    place = next(place for place in destination.json()["results"] if place["geonameid"] == geonameid)
    assert place["country_code"] == country and place["timezone"] == timezone

    response = get(real_app, "/pois/search", {
        "latitude": place["latitude"], "longitude": place["longitude"], "radius_km": radius, "limit": 5,
    })
    assert response.status_code == 200
    results = response.json()["results"]
    assert 0 < len(results) <= 5
    assert all(poi["name"].strip() and poi["poi_id"] and 0 <= poi["distance_km"] <= radius for poi in results)
    assert all(poi["osm_source_id"] or poi["wv_source_id"] for poi in results)
    assert [p["distance_km"] for p in results] == sorted(p["distance_km"] for p in results)
