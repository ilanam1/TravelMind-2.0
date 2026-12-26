"""Build a sparse local artifact from exact Wikivoyage section-to-listing links."""

import argparse
from collections.abc import Iterator
from hashlib import file_digest
import json
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile

import duckdb

from ..config import Settings
from .features import FEATURE_ARTIFACT, MAPPING_VERSION, SECTION_EVIDENCE_STATUS


# Leaf plus ancestor and listing kind must agree. No rule reads the listing name.
SECTION_RULES = {
    "museums_art": ("see", ("see",), ("museums", "museums and galleries", "museums and art galleries", "art galleries")),
    "history_culture": ("see", ("see",), ("archaeological sites", "castles", "historic sites", "historical sites",
                                        "colosseum, imperial forum, roman forum and palatine hill")),
    "beaches": ("see", ("see", "do"), ("beaches",)),
    "adventure": ("do", ("do",), ("rafting", "whitewater rafting", "rock climbing", "paragliding", "canyoning",
                                  "skydiving", "bungee jumping", "snow sports")),
    "nightlife": ("drink", ("drink",), ("nightclubs", "dance clubs")),
    "food": ("drink", ("drink",), ("coffee", "coffee shops", "cafés", "cafes")),
}
TOKENS = re.compile(r"<!--[\s\S]*?-->|<nowiki\b[^>]*>[\s\S]*?</nowiki\s*>|\{\{|\}\}|\[\[|\]\]|\|", re.I)
IDENTITY_FIELDS = {"lat", "long", "content", "wikidata"}
# Exact reviewed exception in this extraction. Its listing describes a zoo.
REVIEWED_REJECTIONS = (("wv_0331734", "museums_art"),)


def templates(text: str) -> Iterator[tuple[str, dict[str, str]]]:
    """Extract top-level template parameters without splitting nested markup."""
    depth = links = 0
    boundaries: list[int] = []
    for token in TOKENS.finditer(text):
        value = token.group()
        if value == "[[":
            links += 1
        elif value == "]]":
            links = max(0, links - 1)
        elif value == "{{":
            if not depth:
                boundaries = [token.end()] if not links else []
            depth += 1
        elif value == "}}" and depth:
            depth -= 1
            if not depth and boundaries:
                ends = [point - 1 for point in boundaries[1:]] + [token.start()]
                parts = [text[start:end].strip() for start, end in zip(boundaries, ends, strict=True)]
                kind, *parameters = parts
                fields: dict[str, str] = {}
                for parameter in parameters:
                    key, separator, field = parameter.partition("=")
                    key = key.strip().lower()
                    if separator and key in IDENTITY_FIELDS:
                        if key in fields:
                            break
                        fields[key] = field.strip()
                else:
                    yield kind.lower(), fields
        elif value == "|" and depth == 1 and not links and boundaries:
            boundaries.append(token.end())


def _section_assertions(db, sections_path: Path) -> list[tuple[str, ...]]:
    by_heading = {heading: (interest, kind, parents) for interest, (kind, parents, headings) in
                  SECTION_RULES.items() for heading in headings}
    rows = db.execute("""
        SELECT article_id, section_id, lower(trim(section_title)), section_path, text_raw
        FROM read_parquet(?)
        WHERE lower(trim(section_title)) IN (SELECT unnest(?::VARCHAR[]))
          AND regexp_full_match(article_id, '[0-9]+') AND regexp_full_match(section_id, 'wv_section_[0-9]+')
          AND text_raw IS NOT NULL
    """, [str(sections_path), list(by_heading)]).fetchall()
    records = []
    for article, section_id, heading, section_path, text in rows:
        interest, kind, parents = by_heading[heading]
        path = [part.strip().lower() for part in (section_path or "").split(">")]
        if len(path) != 2 or path[0] not in parents or path[1] != heading:
            continue
        for template, fields in templates(text):
            if template == kind and fields.get("lat") and fields.get("long") and (
                fields.get("content") or re.fullmatch(r"Q[1-9][0-9]*", fields.get("wikidata", ""))
            ):
                records.append((article, section_id, heading, interest, kind, fields["lat"], fields["long"],
                                fields.get("content", ""), fields.get("wikidata", "")))
    return records


CREATE_MATCHES = r"""
    CREATE TEMP TABLE matches AS
    WITH source AS (
        SELECT trim(article_id) AS article, listing_id, lower(trim(listing_type)) AS template,
               try_cast(latitude_raw AS DOUBLE) AS lat, try_cast(longitude_raw AS DOUBLE) AS lon,
               trim(regexp_replace(coalesce(description_raw, ''), '\s+', ' ', 'g')) AS content,
               trim(coalesce(wikidata, '')) AS qid, description_clean
        FROM read_parquet(?)
        WHERE article_id IN (SELECT DISTINCT article FROM assertions)
          AND listing_type IN ('see', 'do', 'drink')
          AND regexp_full_match(listing_id, 'wv_[0-9]+')
        QUALIFY count(*) OVER (PARTITION BY article_id, listing_id) = 1
    ), linked AS (
        SELECT DISTINCT article, listing_id, section_id, heading, interest, template, description_clean
        FROM assertions a JOIN source s USING (article, template)
        WHERE try_cast(a.lat AS DOUBLE) = s.lat AND try_cast(a.lon AS DOUBLE) = s.lon
          AND s.lat BETWEEN -90 AND 90 AND s.lon BETWEEN -180 AND 180 AND (s.lat <> 0 OR s.lon <> 0)
          AND trim(a.qid) = s.qid
          AND trim(regexp_replace(a.content, '\s+', ' ', 'g')) = s.content
          AND (s.content <> '' OR regexp_full_match(s.qid, 'Q[1-9][0-9]*'))
          AND (SELECT count(*) FROM source other WHERE other.article = s.article AND other.template = s.template
               AND other.lat = s.lat AND other.lon = s.lon AND other.qid = s.qid AND other.content = s.content) = 1
    )
    SELECT *, count(*) OVER (PARTITION BY article, listing_id) AS section_count FROM linked
"""

SELECT_FEATURES = """
    WITH integrated AS (
        SELECT poi_id, article_id, wv_source_id, source_type, listing_type, description
        FROM read_parquet(?)
        WHERE wv_source_id IN (SELECT listing_id FROM matches)
        QUALIFY count(*) OVER (PARTITION BY wv_source_id) = 1
            AND count(*) OVER (PARTITION BY poi_id) = 1
    )
    SELECT c.poi_id, m.article AS article_id, m.listing_id AS wv_source_id, m.interest, 0.8::DOUBLE AS strength,
           'section_title' AS source_field, m.heading AS matched_value,
           'enwikivoyage:' || m.article || ':' || m.listing_id || ':' || m.section_id AS evidence_ref,
           ?::VARCHAR AS mapping_version, ?::VARCHAR AS evidence_status, ?::VARCHAR AS catalog_sha256
    FROM matches m JOIN integrated c ON c.wv_source_id=m.listing_id AND c.article_id=m.article
    WHERE section_count=1 AND c.source_type='wikivoyage_only' AND c.poi_id='wv:' || m.listing_id
      AND c.listing_type=m.template AND c.description IS NOT DISTINCT FROM m.description_clean
      AND NOT EXISTS (SELECT 1 FROM rejected r WHERE r.listing_id=m.listing_id AND r.interest=m.interest)
    ORDER BY c.poi_id, m.interest
"""


def build_artifact(catalog: Path, listings: Path, sections: Path, output: Path) -> dict[str, int]:
    catalog, output = catalog.resolve(), output.resolve()
    if output in {catalog, listings.resolve(), sections.resolve()}:
        raise ValueError("The feature artifact requires a separate output file.")
    if output.exists():
        raise FileExistsError(f"Output exists: {output.name}. Use a separate path to rebuild.")
    with catalog.open("rb") as snapshot:
        digest = file_digest(snapshot, "sha256").hexdigest()
    with duckdb.connect(config={"threads": "2", "autoinstall_known_extensions": "false",
                                "autoload_known_extensions": "false"}) as db:
        records = _section_assertions(db, sections)
        if not records:
            raise ValueError("No structured section assertions found.")
        db.execute("""CREATE TEMP TABLE assertions (article VARCHAR, section_id VARCHAR, heading VARCHAR,
                   interest VARCHAR, template VARCHAR, lat VARCHAR, lon VARCHAR, content VARCHAR, qid VARCHAR)""")
        db.executemany("INSERT INTO assertions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", records)
        db.execute("CREATE TEMP TABLE rejected (listing_id VARCHAR, interest VARCHAR)")
        db.executemany("INSERT INTO rejected VALUES (?, ?)", REVIEWED_REJECTIONS)
        db.execute(CREATE_MATCHES, [str(listings)])
        db.execute("CREATE TEMP TABLE features AS " + SELECT_FEATURES,
                   [str(catalog), MAPPING_VERSION, SECTION_EVIDENCE_STATUS, digest])
        links, ambiguous = db.execute("""SELECT count(DISTINCT listing_id),
            count(DISTINCT listing_id) FILTER (WHERE section_count > 1) FROM matches""").fetchone()
        feature_count = db.execute("SELECT count(*) FROM features").fetchone()[0]
        if not feature_count:
            raise ValueError("No unique section evidence joined to this catalog.")
        with NamedTemporaryFile(dir=output.parent, suffix=".parquet", delete=False) as scratch:
            scratch_path = Path(scratch.name)
        try:
            db.table("features").write_parquet(str(scratch_path))
            if os.name == "nt":
                scratch_path.rename(output)
            else:
                os.link(scratch_path, output)
        finally:
            scratch_path.unlink(missing_ok=True)
    return {"parsed_assertions": len(records), "linked_listings": links, "ambiguous_listings": ambiguous,
            "feature_rows": feature_count}


def main() -> None:
    settings = Settings()
    wv = settings.pois_path.parent.parent / "wikivoyage"
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=settings.pois_path.with_name(FEATURE_ARTIFACT))
    args = parser.parse_args()
    print(json.dumps(build_artifact(settings.pois_path, wv / "wikivoyage_listings.parquet",
                                   wv / "wikivoyage_sections.parquet", args.output)))


if __name__ == "__main__":
    main()
