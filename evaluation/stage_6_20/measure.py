"""Read-only before/after measurement of the Stage 6.20 accommodation rule on the real catalog (no network, no writes)."""
import sys, time
from pathlib import Path
import duckdb

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from backend.accommodation import is_accommodation, lodging_sql  # noqa: E402
from backend.db import DuckDBQueryService  # noqa: E402
from backend.pois import POISearchService, nearby_query, NEAREST_POIS  # noqa: E402

PATH = Path("data/processed/integrated/integrated_pois_v4.parquet")
con = duckdb.connect()
columns = [r[0] for r in con.execute(f"DESCRIBE SELECT * FROM read_parquet('{PATH.as_posix()}')").fetchall()]
pred = lodging_sql(columns)
total, old, new = con.execute(f"""SELECT count(*), count(*) FILTER (WHERE travel_category='accommodation'),
    count(*) FILTER (WHERE {pred}) FROM read_parquet('{PATH.as_posix()}')""").fetchone()
print(f"catalog rows {total:,}; labelled accommodation before {old:,}; flagged by the shared rule {new:,}; newly caught {new-old:,}")
for label, cond in (("secondary accommodation tag", "travelmind_categories LIKE '%\"accommodation\"%' AND travel_category<>'accommodation'"),
                    ("Wikivoyage sleep listing", "listing_type='sleep' AND coalesce(travel_category,'')<>'accommodation'"),
                    ("name rule only", f"{pred} AND coalesce(travel_category,'')<>'accommodation' AND NOT (travelmind_categories LIKE '%\"accommodation\"%') AND coalesce(listing_type,'')<>'sleep'")):
    print(f"  newly caught via {label}: {con.execute(f'SELECT count(*) FROM read_parquet(?) WHERE {cond}', [str(PATH)]).fetchone()[0]:,}")
db = DuckDBQueryService()
service = POISearchService(db, PATH)
cities = {"Paris": (48.8566, 2.3522), "Bangkok": (13.7563, 100.5018), "Rome": (41.9028, 12.4964), "Amsterdam": (52.3676, 4.9041)}
print(f"{'city':10} {'before: lodging in top100':>26} {'after':>6} {'before ms':>10} {'after ms':>9}")
for city, (lat, lon) in cities.items():
    t = time.perf_counter()
    statement, parameters = nearby_query(lat, lon, 10)
    before = db.query(PATH, statement + NEAREST_POIS, *parameters, None, None, None, None, 100)
    t_before = (time.perf_counter() - t) * 1000
    t = time.perf_counter()
    after = service.search(lat, lon, 10, None, 100)
    t_after = (time.perf_counter() - t) * 1000
    ids = [r["poi_id"] for r in before]
    flagged = {r[0] for r in con.execute(f"SELECT poi_id FROM read_parquet(?) WHERE list_contains(?::VARCHAR[], poi_id) AND {pred}", [str(PATH), ids]).fetchall()}
    leftover = len([p for p in after if p.poi_id in flagged])
    print(f"{city:10} {len(flagged):>26} {leftover:>6} {t_before:>10.0f} {t_after:>9.0f}  (results {len(before)} -> {len(after)})")
