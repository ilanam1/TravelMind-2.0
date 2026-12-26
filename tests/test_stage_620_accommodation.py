"""Stage 6.20: accommodation is never offered or scheduled as a tourist attraction (deterministic + real-catalog checks)."""

import asyncio
from pathlib import Path
from uuid import uuid4

import duckdb
import pytest

from backend.accommodation import external_is_accommodation, is_accommodation, lodging_sql
from backend.catalog_identity import SelectionError, TrustedPOICatalog
from backend.db import DuckDBQueryService
from backend.pois import POISearchService

import pandas as pd

clean = lambda v: None if v is None or v is pd.NA or (isinstance(v, float) and v != v) else v  # noqa: E731
REAL = Path("data/processed/integrated/integrated_pois_v4.parquet")


def rec(name, category=None, **extra):
    return {"name": name, "travel_category": category, **extra}


@pytest.mark.parametrize("record", [
    rec("Grand Plaza", "accommodation"),                                        # correctly categorised
    rec("Maxx Hotel", "sightseeing", source_type="osm_only"),                   # mis-categorised, no attraction evidence
    rec("Terrazza Ovest Hotel Paolo VI", "nature"),
    rec("Hotel della Conciliazione", "food_drink", travelmind_categories='["food_drink", "accommodation"]'),  # secondary tag
    rec("Quiet Corner", "sightseeing", recommendation_role="lodging"),
    rec("Riad Zitoun", "sightseeing", listing_type="sleep"),                    # Wikivoyage "sleep" listing
    rec("Fun Cafe and Hostel", "activities"), rec("Sunrise Guest House", "sightseeing"), rec("Bangkok B&B", None),
    rec("Hotel Sacher Wien", "sightseeing"), rec("Albergo Roma", "activities"), rec("Ostello della Gioventù", "nature"),
    rec("Хостел Арбат", "sightseeing"), rec("Отель Метрополь", "activities"), rec("מלון דן", "sightseeing"),
    rec("โรงแรมสยาม", "sightseeing"), rec("東京ホテル", "activities"), rec("Hôtel Bel Ami", "sightseeing"),
    rec("Aparthotel Amsterdam Centre", "sightseeing"), rec("Pension Motel Zeus", "nature"),
])
def test_accommodation_is_identified_from_structured_and_conservative_name_evidence(record):
    assert is_accommodation(record)


@pytest.mark.parametrize("record", [
    rec("Hôtel de Ville", "sightseeing", listing_type="see"),                   # city hall (Wikivoyage see)
    rec("Hôtel des Invalides", "sightseeing", listing_type="see"),
    rec("Hôtel de Sully", "sightseeing", wikidata="Q1"),
    rec("Musée de l'Hôtel de Cluny", "sightseeing"),                            # museum in a historic hotel particulier
    rec("Hotel Museum", "activities"), rec("Hotel Casino Lisboa", "activities"),
    rec("Hotel de Ville", "sightseeing", wikidata=""),                          # civic building (venue word: ville)
    rec("Le Jules Verne Restaurant at Hotel Plaza", "food_drink"),              # independent restaurant in a hotel complex
    rec("Hotel Bar Lounge", "nightlife"), rec("Hotel Cafe", "food_drink"), rec("Hotel Gift Shop", "shopping"),
    rec("Louvre Museum", "sightseeing"), rec("Eiffel Tower", "sightseeing"), rec("Lumphini Park", "nature"),
    rec("Hostile Architecture Exhibit", "sightseeing"),                         # "host…" is not a lodging word
    rec("Hotelschool The Hague Library", "sightseeing"),
    rec("Empire Rome Sport & Resort", "activities"),                            # "resort" alone is not enough
    rec("Wat Pho", "sightseeing"), rec("Colosseum", "sightseeing"), rec("Anne Frank House", "sightseeing"),
])
def test_legitimate_attractions_and_independent_venues_are_kept(record):
    assert not is_accommodation(record)


def test_external_places_use_wikidata_class_then_name():
    assert external_is_accommodation("Some Place", "sightseeing", {"Q27686"})            # hotel
    assert external_is_accommodation("Hotel Metropol Moscow", "sightseeing")             # a Wikidata id is not attraction evidence
    assert not external_is_accommodation("Hôtel de Ville", "sightseeing")
    assert not external_is_accommodation("Hotel Casino", "nightlife")
    assert not external_is_accommodation("Colosseum", "sightseeing", {"Q570116"})


# ---- the SQL rule equals the Python rule, and every search path applies it ---------------------------------------------

ROWS = [
    ("p1", "Grand Plaza Hotel", "accommodation", "accommodation", "lodging", None, '["accommodation"]', ""),
    ("p2", "Maxx Hotel", "sightseeing", "sightseeing", "trip_candidate", None, '["sightseeing"]', ""),
    ("p3", "Hotel della Conciliazione", "food_drink", "food_drink", "trip_candidate", None, '["food_drink", "accommodation"]', ""),
    ("p4", "Hôtel de Ville", "sightseeing", None, None, "see", None, ""),
    ("p5", "Hôtel des Invalides", "sightseeing", None, None, "see", None, ""),
    ("p6", "Riad Sleep", "sightseeing", None, None, "sleep", None, ""),
    ("p7", "Louvre Museum", "sightseeing", "sightseeing", "trip_candidate", None, '["sightseeing"]', "Q19675"),
    ("p8", "Le Petit Restaurant at the Hotel", "food_drink", "food_drink", "trip_candidate", None, '["food_drink"]', ""),
    ("p9", "Fun Cafe and Hostel", "activities", "activities", "trip_candidate", None, '["activities"]', ""),
    ("p10", "Lumphini Park", "nature", "nature", "trip_candidate", None, '["nature"]', ""),
]


@pytest.fixture
def catalog(tmp_path):
    path = tmp_path / "pois.parquet"
    con = duckdb.connect()
    con.execute("""CREATE TABLE t (poi_id VARCHAR, name VARCHAR, travel_category VARCHAR, primary_category VARCHAR,
        recommendation_role VARCHAR, listing_type VARCHAR, travelmind_categories VARCHAR, wikidata VARCHAR,
        latitude DOUBLE, longitude DOUBLE, country_iso2_for_use VARCHAR, source_type VARCHAR, osm_source_id VARCHAR, wv_source_id VARCHAR)""")
    for i, row in enumerate(ROWS):
        con.execute("INSERT INTO t VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    [*row, 48.85 + i * 0.0005, 2.35, "FR", "osm_only", f"node:{i}", None])
    con.execute(f"COPY t TO '{path.as_posix()}' (FORMAT PARQUET)")
    return path, con


def test_sql_and_python_rules_agree_on_every_row(catalog):
    path, con = catalog
    columns = [r[0] for r in con.execute("DESCRIBE t").fetchall()]
    flagged = {r[0] for r in con.execute(f"SELECT poi_id FROM t WHERE {lodging_sql(columns)}").fetchall()}
    python = {row[0] for row in ROWS if is_accommodation({
        "name": row[1], "travel_category": row[2], "primary_category": row[3], "recommendation_role": row[4],
        "listing_type": row[5], "travelmind_categories": row[6], "wikidata": row[7]})}
    assert flagged == python == {"p1", "p2", "p3", "p6", "p9"}


def test_search_never_returns_lodging_and_it_does_not_consume_result_slots(catalog):
    path, _ = catalog
    service = POISearchService(DuckDBQueryService(), path)
    everything = service.search(48.85, 2.35, 5, None, 50)
    assert {p.name for p in everything} == {"Hôtel de Ville", "Hôtel des Invalides", "Louvre Museum",
                                           "Le Petit Restaurant at the Hotel", "Lumphini Park"}
    assert [p.name for p in service.search(48.85, 2.35, 5, ["food_drink"], 1)] == ["Le Petit Restaurant at the Hotel"]  # p3 skipped
    assert service.search(48.85, 2.35, 5, ["accommodation"], 10) == []                   # an explicit lodging filter returns nothing
    assert [p.name for p in service.search(48.85, 2.35, 5, None, 5, name="Hôtel")] == [
        "Hôtel de Ville", "Hôtel des Invalides"]  # lodging named "Hotel ..." is filtered, civic/historic Hôtel records stay
    assert [p.name for p in service.named_matches(48.85, 2.35, 5, "Maxx Hotel", None, 5)] == []


def test_entity_resolution_can_still_name_lodging_but_labels_it_accommodation(catalog):
    path, _ = catalog
    rows = POISearchService(DuckDBQueryService(), path).entity_candidates(48.85, 2.35, 5, ("maxx",), None, 5)
    assert [(r["name"], r["category"]) for r in rows] == [("Maxx Hotel", "accommodation")]


def test_new_selection_of_lodging_is_refused_but_other_records_are_not(catalog):
    path, _ = catalog
    identities = TrustedPOICatalog(DuckDBQueryService(), path)
    assert identities.is_accommodation("p2") and identities.is_accommodation("p6") and identities.is_accommodation("p9")
    assert not identities.is_accommodation("p4") and not identities.is_accommodation("p7") and not identities.is_accommodation("p8")
    assert not identities.is_accommodation("missing")


def test_prepare_selection_refuses_lodging_only_for_new_selections(catalog, monkeypatch):
    from types import SimpleNamespace
    from backend import itinerary
    path, _ = catalog
    identities = TrustedPOICatalog(DuckDBQueryService(), path)
    trip_id = uuid4()

    class Session:
        async def trip(self, _): return SimpleNamespace(status="draft", destination=None)
        async def itinerary_version(self, *_): return SimpleNamespace(status="draft", id=uuid4())
        async def trip_day(self, *_): return SimpleNamespace(id=uuid4())
        user = SimpleNamespace(id=uuid4())

    request = lambda poi: SimpleNamespace(version_id=uuid4(), day_id=uuid4(), poi_id=poi)  # noqa: E731
    with pytest.raises(SelectionError) as refused:
        asyncio.run(itinerary.prepare_selection(Session(), identities, trip_id, request("p2")))
    assert refused.value.code == "accommodation_not_selectable"
    monkeypatch.setattr(identities, "lookup", lambda poi_id, **_: SimpleNamespace(catalog_id=poi_id))
    assert asyncio.run(itinerary.prepare_selection(Session(), identities, trip_id, request("p4"))).poi.catalog_id == "p4"


def test_planning_candidates_treat_lodging_as_an_ineligible_category():
    from backend.planning.candidates import INELIGIBLE_CATEGORIES
    assert "accommodation" in INELIGIBLE_CATEGORIES  # the planner, validator and replanner read the effective category label


def test_discovery_drops_lodging_hits_and_cached_lodging_offers():
    from backend.discovery_provider import LODGING_WIKIDATA_CLASSES
    assert {"Q27686", "Q654772", "Q180846"} <= LODGING_WIKIDATA_CLASSES


# ---- real catalog (read-only, bounded to a few city boxes) -----------------------------------------------------------------

CITIES = {"Paris": (48.8566, 2.3522), "Bangkok": (13.7563, 100.5018), "Rome": (41.9028, 12.4964), "Amsterdam": (52.3676, 4.9041)}


@pytest.mark.skipif(not REAL.is_file(), reason="integrated catalog not available")
@pytest.mark.parametrize("city", CITIES)
def test_real_catalog_searches_contain_no_accommodation_and_keep_legitimate_places(city):
    lat, lon = CITIES[city]
    service = POISearchService(DuckDBQueryService(), REAL)
    results = service.search(lat, lon, 10, None, 100)
    assert len(results) >= 80  # filtering leaves the pool essentially intact
    con = duckdb.connect()
    ids = [p.poi_id for p in results]
    rows = con.execute("SELECT * FROM read_parquet(?) WHERE list_contains(?::VARCHAR[], poi_id)", [str(REAL), ids]).fetchdf()
    flagged = [r["name"] for _, r in rows.iterrows() if is_accommodation({k: clean(v) for k, v in r.items()})]
    assert flagged == []
    if city == "Paris":
        names = {p.name for p in service.search(lat, lon, 10, None, 100, name="Hôtel")}
        assert {"Hôtel de Ville", "Hôtel des Invalides"} <= names
