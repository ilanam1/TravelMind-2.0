import pytest

from backend.config import Settings
from backend.main import create_app


def test_health(get, app):
    response = get(app, "/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_health_and_search_on_missing_dataset(get, fixture_settings, tmp_path):
    unavailable = create_app(Settings(geonames_path=tmp_path / "missing.parquet", pois_path=fixture_settings.pois_path))
    for path, params in [("/health", None), ("/destinations/search", {"q": "Paris"})]:
        response = get(unavailable, path, params)
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "dataset_unavailable"
        assert "missing.parquet" not in response.text


def test_ambiguous_canonical_names_and_country_filter(get, app):
    response = get(app, "/destinations/search", {"q": "  pArIs  "})
    assert response.status_code == 200
    places = response.json()["results"]
    assert [place["geonameid"] for place in places] == ["0001", "0002", "0007"]
    assert [place["country_code"] for place in places[:2]] == ["FR", "US"]
    assert places[0]["admin1_code"] == "11"
    assert places[0]["timezone"] == "Europe/Paris"
    assert (places[0]["latitude"], places[0]["longitude"]) == (48.85, 2.35)

    filtered = get(app, "/destinations/search", {"q": "Paris", "country_code": "us", "limit": 1})
    assert filtered.status_code == 200
    assert [place["geonameid"] for place in filtered.json()["results"]] == ["0002"]


@pytest.mark.parametrize(("term", "country_code", "expected"), [
    ("LUTÈCE", "fr", "0001"),
    ("Monaco di Baviera", "de", "0003"),
    ("MUNCHEN", "DE", "0003"),
    ("東京", "JP", "0004"),
    ("mün", "DE", "0003"),
    ("di Baviera", "DE", "0003"),
])
def test_destination_aliases_and_international_names(get, app, term, country_code, expected):
    response = get(app, "/destinations/search", {"q": term, "country_code": country_code})
    assert response.status_code == 200
    assert response.json()["results"][0]["geonameid"] == expected


@pytest.mark.parametrize("name", ["Missingville", "Invalidville"])
def test_destinations_can_have_unavailable_coordinates(get, app, name):
    response = get(app, "/destinations/search", {"q": name})
    assert response.status_code == 200
    place = response.json()["results"][0]
    assert place["latitude"] is None and place["longitude"] is None and place["timezone"] is None


@pytest.mark.parametrize("query", [{"q": "any nonexistent city"}, {"q": "%_"}, {"q": "Paris' OR 1=1 --"}])
def test_destination_empty_results_are_literal(get, app, query):
    response = get(app, "/destinations/search", query)
    assert response.status_code == 200
    assert response.json() == {"results": []}


@pytest.mark.parametrize(("path", "params"), [
    ("/destinations/search", {}),
    ("/destinations/search", {"q": "   "}),
    ("/destinations/search", {"q": "Paris", "country_code": "FRA"}),
    ("/destinations/search", {"q": "Paris", "limit": 51}),
    ("/pois/search", {"latitude": 10}),
    ("/pois/search", {"latitude": "NaN", "longitude": 20}),
    ("/pois/search", {"latitude": 10, "longitude": "Infinity"}),
    ("/pois/search", {"latitude": 91, "longitude": 20}),
    ("/pois/search", {"latitude": 10, "longitude": -181}),
    ("/pois/search", {"latitude": 10, "longitude": 20, "radius_km": 0}),
    ("/pois/search", {"latitude": 10, "longitude": 20, "radius_km": 201}),
    ("/pois/search", {"latitude": 10, "longitude": 20, "limit": 101}),
    ("/pois/search", {"latitude": 10, "longitude": 20, "category": "  "}),
    ("/pois/search", {"latitude": 10, "longitude": 20, "category": ["nature"] * 11}),
])
def test_invalid_parameters_return_structured_422(get, app, path, params):
    response = get(app, path, params)
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "invalid_request"
    assert error["details"] and error["details"][0]["location"][0] == "query"


def test_poi_exact_distance_removes_box_corners_and_keeps_duplicates(get, app):
    response = get(app, "/pois/search", {"latitude": 10, "longitude": 20, "radius_km": 12})
    assert response.status_code == 200
    pois = response.json()["results"]
    assert [poi["poi_id"] for poi in pois] == ["a-near", "b-same", "c-north"]
    assert pois[0]["wv_source_id"] == "wv_first"
    assert [poi["osm_source_id"] for poi in pois[:2]] == ["node:100", "node:200"]
    assert pois[0]["distance_km"] == 0
    assert pois[-1]["distance_km"] == pytest.approx(11.1195, abs=0.001)

    tighter = get(app, "/pois/search", {"latitude": 10, "longitude": 20, "radius_km": 11, "limit": 1})
    assert [poi["poi_id"] for poi in tighter.json()["results"]] == ["a-near"]


def test_poi_category_filter_and_empty_results(get, app):
    params = {"latitude": 10, "longitude": 20, "radius_km": 12}
    response = get(app, "/pois/search", {**params, "category": "  FOOD_DRINK  "})
    assert response.status_code == 200
    assert [poi["poi_id"] for poi in response.json()["results"]] == ["c-north"]

    repeated = get(app, "/pois/search", {**params, "category": ["food_drink", "sightseeing"]})
    assert [poi["poi_id"] for poi in repeated.json()["results"]] == ["a-near", "b-same", "c-north"]
    for query in [{**params, "category": "unknown_label"}, {**params, "latitude": -60}]:
        empty = get(app, "/pois/search", query)
        assert empty.status_code == 200
        assert empty.json() == {"results": []}


def test_poi_excludes_sentinel_but_accepts_valid_zero_coordinates(get, app):
    response = get(app, "/pois/search", {"latitude": 0, "longitude": 0, "radius_km": 2})
    assert response.status_code == 200
    assert [poi["poi_id"] for poi in response.json()["results"]] == ["equatorial"]


@pytest.mark.parametrize("longitude", [179.95, -179.96, 180, -180])
def test_antimeridian_search_reaches_both_sides(get, app, longitude):
    response = get(app, "/pois/search", {"latitude": 10, "longitude": longitude, "radius_km": 20})
    assert response.status_code == 200
    results = response.json()["results"]
    assert {poi["poi_id"] for poi in results} == {"east", "west"}
    assert all(poi["distance_km"] < 20 for poi in results)


def test_pole_crossing_does_not_limit_longitude(get, app):
    response = get(app, "/pois/search", {"latitude": 89.95, "longitude": 0, "radius_km": 15})
    assert response.status_code == 200
    results = response.json()["results"]
    assert [poi["poi_id"] for poi in results] == ["polar"]
    assert results[0]["distance_km"] == pytest.approx(11.1195, abs=0.001)


def test_endpoints_and_response_schemas_in_openapi(get, app):
    schema = get(app, "/openapi.json").json()
    assert {"/health", "/destinations/search", "/pois/search"} <= schema["paths"].keys()
    schemas = schema["components"]["schemas"]
    assert {"HealthResponse", "DestinationSearchResponse", "POISearchResponse", "ErrorResponse"} <= schemas.keys()
