"""Reproduce one read-only audit phase. Run from the TravelMind 2.0 root."""

import argparse
from hashlib import file_digest
import json
from pathlib import Path

import duckdb

from source_audit import source_audit


OUT = Path(__file__).resolve().parent
ROOT = OUT.parents[1]
DATA = ROOT / "data" / "processed"
WV = DATA / "wikivoyage"
DUMP = ROOT / "data/raw/wikivoyage/enwikivoyage-latest-pages-articles.xml.bz2"
ANNOTATIONS = ROOT / "evaluation/recommendations/relevance_annotations.csv"


def fingerprint(path):
    with path.open("rb") as stream:
        return {"path": str(path), "bytes": path.stat().st_size, "sha256": file_digest(stream, "sha256").hexdigest()}


def run():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=["source", "profile", "relationships", "details"])
    parser.add_argument("--reference-dir", type=Path, default=ROOT.parent / "TravelMind/data/processed/wikivoyage")
    args = parser.parse_args()
    files = {
        "articles": args.reference_dir / "wikivoyage_articles.parquet",
        "sections": WV / "wikivoyage_sections.parquet",
        "listings": WV / "wikivoyage_listings.parquet",
        "extras": args.reference_dir / "wikivoyage_extra_templates.parquet",
        "catalog": DATA / "integrated/integrated_pois_v4.parquet",
        "features": DATA / "integrated/poi_interest_features_v2.parquet",
        "places": DATA / "geonames/geonames_clean.parquet",
    }
    if args.phase == "source":
        result = source_audit(DUMP, files["articles"], files["sections"], files["listings"])
    else:
        from parquet_audit import details, profile, relationships

        with duckdb.connect(config={"threads": 2, "memory_limit": "1200MB",
                                    "autoinstall_known_extensions": "false",
                                    "autoload_known_extensions": "false"}) as db:
            for name, path in files.items():
                db.read_parquet(str(path)).create_view(name)
            if args.phase == "profile":
                copies = [p / files[n].name for p in [DATA / "integrated", args.reference_dir]
                          for n in ["listings", "sections"]]
                result = {"inputs": [fingerprint(p) for p in [DUMP, *files.values(), *copies, ANNOTATIONS]],
                          **profile(db, files)}
            elif args.phase == "relationships":
                db.read_csv(str(ANNOTATIONS), all_varchar=True).create_view("annotations")
                result = relationships(db)
            else:
                boundary = DATA / "osm/natural_earth_10m_countries.geojson"
                geo = json.loads(boundary.read_text(encoding="utf-8"))
                result = details(db)
                result["country_boundaries"] = {
                    **fingerprint(boundary),
                    "type": geo["type"], "name": geo["name"], "crs": geo.get("crs"),
                    "feature_count": len(geo["features"]),
                    "geometry_types": sorted({f["geometry"]["type"] for f in geo["features"]}),
                    "attributes": sorted({key for f in geo["features"] for key in f["properties"]}),
                }
    target = OUT / (args.phase + ".json")
    target.write_text(json.dumps(result, indent=2, ensure_ascii=False, allow_nan=False) + "\n", encoding="utf-8")
    print(target)


if __name__ == "__main__":
    run()
