from math import asin, cos, degrees, radians, sin
from pathlib import Path
from functools import lru_cache
from unicodedata import category, normalize

from .accommodation import lodging_sql
from .db import DuckDBQueryService
from .models import POI

EARTH_RADIUS_KM = 6371.0088

POI_DISTANCE_CTE = """
    WITH nearby AS MATERIALIZED (
        SELECT poi_id, trim(name) AS name, latitude, longitude,
               {category_expr} AS category,
               nullif(upper(trim(country_iso2_for_use)), '') AS country_code,
               nullif(trim(source_type), '') AS source_type,
               nullif(osm_source_id, '') AS osm_source_id,
               nullif(wv_source_id, '') AS wv_source_id
               {extra_columns}
        FROM read_parquet(?)
        WHERE latitude BETWEEN ? AND ? AND longitude BETWEEN -180 AND 180
          {longitude_filter}
          AND isfinite(latitude) AND isfinite(longitude)
          AND (latitude <> 0 OR longitude <> 0)
          AND regexp_matches(name, '[^[:space:]]')
          AND regexp_matches(poi_id, '[^[:space:]]')
          {category_filter}
          {lodging_filter}
    ), measured AS (
        SELECT *, 2 * ? * asin(sqrt(least(1.0, greatest(0.0,
            pow(sin(radians(latitude - ?) / 2), 2)
            + cos(radians(?)) * cos(radians(latitude))
              * pow(sin(radians(longitude - ?) / 2), 2)
        )))) AS distance_km
        FROM nearby
    )
"""
NEAREST_POIS = """
    SELECT * FROM measured
    WHERE distance_km <= ?
      AND (? IS NULL OR contains(lower(nfc_normalize(name)), lower(nfc_normalize(?))))
      AND (? IS NULL OR country_code = ?)
    ORDER BY distance_km, poi_id
    LIMIT ?
"""
NEAREST_POIS_EN = """
    SELECT * FROM measured
    WHERE distance_km <= ?
      AND (? IS NULL OR contains(lower(nfc_normalize(name)), lower(nfc_normalize(?)))
           OR contains(lower(nfc_normalize(coalesce(english_name, ''))), lower(nfc_normalize(?))))
      AND (? IS NULL OR country_code = ?)
    ORDER BY distance_km, poi_id
    LIMIT ?
"""
NAMED_POIS = r"""
    , labeled AS (
        SELECT *, trim(regexp_replace(strip_accents(lower(nfc_normalize(name))), '[^\p{L}\p{N}]+', ' ', 'g')) AS label
        FROM measured WHERE distance_km <= ? AND (? IS NULL OR country_code = ?)
    )
    SELECT * EXCLUDE (label), label = ? AS exact FROM labeled
    WHERE contains(label, ?) ORDER BY exact DESC, distance_km, poi_id LIMIT ?
"""


def normalized_poi_name(value: str) -> str:
    folded = normalize("NFD", value.lower())
    return " ".join("".join(char if category(char)[0] in "LN" else " " for char in folded
                            if category(char)[0] != "M").split())


@lru_cache(maxsize=16)
def _identity_columns(path: Path, modified: int, size: int) -> frozenset[str]:
    rows = DuckDBQueryService().query(path, "DESCRIBE SELECT * FROM read_parquet(?)")
    return frozenset(row["column_name"] for row in rows)


def identity_labels(db: DuckDBQueryService, path: Path, ids: list[str]) -> dict[str, dict]:
    if not ids:
        return {}
    stamp = path.stat()
    columns = _identity_columns(path, stamp.st_mtime_ns, stamp.st_size)
    known = [name for name in ("name_en", "osm_name_raw", "wv_name", "wikidata", "wikidata_osm", "wikidata_wv")
             if name in columns]
    if not known:
        return {}
    rows = db.query(path, f"""SELECT poi_id, {', '.join(known)} FROM read_parquet(?)
        WHERE list_contains(?::VARCHAR[], poi_id) QUALIFY count(*) OVER (PARTITION BY poi_id) = 1""", ids)
    return {row["poi_id"]: row for row in rows}


def _longitude_bounds(latitude: float, longitude: float, angular_radius: float) -> tuple[float, float] | None:
    if abs(latitude) + degrees(angular_radius) + 1e-10 >= 90:
        return None

    # The longitude span of a spherical cap is widest away from its center latitude.
    half_width = degrees(asin(min(1.0, sin(angular_radius) / cos(radians(latitude))))) + 1e-10
    west, east = longitude - half_width, longitude + half_width
    if west <= -180:
        return west + 360, east
    if east >= 180:
        return west, east - 360
    return west, east


def nearby_query(
    latitude: float, longitude: float, radius_km: float, *,
    categories: list[str] | None = None, extra_columns: str = "", columns: frozenset[str] | None = None,
    exclude_accommodation: bool = False,
) -> tuple[str, list[object]]:
    """Build the shared distance CTE. Additional SQL columns must be static at the call site.

    With `columns` (the catalog file's columns) every record the shared accommodation rule identifies is *labelled*
    `accommodation` in `category`, so the existing ineligible-category checks (recommendations, planning, validator) exclude it.
    `exclude_accommodation` additionally drops such records before ranking and limits (search paths)."""
    angular_radius = radius_km / EARTH_RADIUS_KM
    latitude_span = degrees(angular_radius) + 1e-10
    parameters: list[object] = [max(-90, latitude - latitude_span), min(90, latitude + latitude_span)]

    longitude_filter = ""
    longitude_bounds = _longitude_bounds(latitude, longitude, angular_radius)
    if longitude_bounds is not None:
        west, east = longitude_bounds
        if west > east:
            longitude_filter = "AND (longitude >= ? OR longitude <= ?)"
        else:
            longitude_filter = "AND longitude BETWEEN ? AND ?"
        parameters.extend((west, east))

    category_filter = ""
    if categories:
        category_filter = "AND list_contains(?::VARCHAR[], lower(trim(travel_category)))"
        parameters.append([category.lower() for category in categories])

    plain = "nullif(trim(travel_category), '')"
    predicate = lodging_sql(columns) if columns else None
    category_expr = f"CASE WHEN {predicate} THEN 'accommodation' ELSE {plain} END" if predicate else plain
    lodging_filter = f"AND NOT {predicate}" if predicate and exclude_accommodation else ""
    statement = POI_DISTANCE_CTE.format(longitude_filter=longitude_filter, category_filter=category_filter,
                                        extra_columns=extra_columns, category_expr=category_expr,
                                        lodging_filter=lodging_filter)
    parameters.extend((EARTH_RADIUS_KM, latitude, latitude, longitude, radius_km))
    return statement, parameters


class POISearchService:
    def __init__(self, db: DuckDBQueryService, path: Path) -> None:
        self.db = db
        self.path = path

    def search(
        self, latitude: float, longitude: float, radius_km: float, categories: list[str] | None, limit: int,
        *, name: str | None = None, country_code: str | None = None,
    ) -> list[POI]:
        stamp = self.path.stat()
        # A name search also matches the catalog's English name when it exists (Thai-only records stay findable
        # by their English names and vice versa).
        columns = _identity_columns(self.path, stamp.st_mtime_ns, stamp.st_size)
        english = name is not None and "name_en" in columns
        statement, parameters = nearby_query(
            latitude, longitude, radius_km, categories=categories,
            extra_columns=", nullif(trim(name_en), '') AS english_name" if english else "",
            columns=columns, exclude_accommodation=True,
        )
        if english:
            rows = self.db.query(self.path, statement + NEAREST_POIS_EN, *parameters, name, name, name,
                                 country_code, country_code, limit)
        else:
            rows = self.db.query(
                self.path, statement + NEAREST_POIS, *parameters, name, name, country_code, country_code, limit
            )
        return [POI.model_validate(row) for row in rows]

    def named_matches(self, latitude: float, longitude: float, radius_km: float, name: str,
                      country_code: str | None, limit: int) -> list[POI]:
        """Find exact normalized labels first, then bounded literal partial matches."""
        query = normalized_poi_name(name)
        if not query:
            return []
        stamp = self.path.stat()
        statement, parameters = nearby_query(latitude, longitude, radius_km, columns=_identity_columns(
            self.path, stamp.st_mtime_ns, stamp.st_size), exclude_accommodation=True)
        rows = self.db.query(self.path, statement + NAMED_POIS, *parameters,
                             country_code, country_code, query, query, limit)
        exact = any(row["exact"] for row in rows)
        return [POI.model_validate(row) for row in rows if row["exact"] or not exact]

    def entity_candidates(self, latitude: float, longitude: float, radius_km: float, tokens: tuple[str, ...],
                          country_code: str | None, limit: int, *, fuzzy_query: str | None = None) -> list[dict]:
        """Nearby records whose name or alias labels contain every token (or, as a fallback, resemble the query).

        Rows keep every catalog label (local, English, Wikivoyage and OSM names) so callers can score and cluster them.
        """
        if not tokens and not fuzzy_query:
            return []
        stamp = self.path.stat()
        columns = _identity_columns(self.path, stamp.st_mtime_ns, stamp.st_size)
        aliases = [column for column in ("name_en", "wv_name", "osm_name_raw") if column in columns]
        extra = "".join(f", {column}" for column in aliases)
        # Entity resolution (information questions, removing a saved visit) may still resolve a named lodging record;
        # it is labelled `accommodation` so it can never be offered or scheduled as a new attraction.
        statement, parameters = nearby_query(latitude, longitude, radius_km, extra_columns=extra, columns=columns)

        def label(column: str) -> str:
            return ("trim(regexp_replace(strip_accents(lower(nfc_normalize(coalesce(" + column
                    + ", '')))), '[^\\p{L}\\p{N}]+', ' ', 'g'))")
        labels = ", ".join(label(column) for column in ("name", *aliases))
        if fuzzy_query:
            condition = "jaro_winkler_similarity(x, ?) >= 0.9"
            values: list[object] = [fuzzy_query]
        else:
            condition = " AND ".join("contains(x, ?)" for _ in tokens)
            values = list(tokens)
        rows = self.db.query(self.path, statement + f"""
            , labeled AS (
                SELECT *, list_filter([{labels}], x -> x <> '') AS labels FROM measured
                WHERE distance_km <= ? AND (? IS NULL OR country_code = ?)
            )
            SELECT * FROM labeled WHERE len(list_filter(labels, x -> {condition})) > 0
            ORDER BY distance_km, poi_id LIMIT ?
        """, *parameters, country_code, country_code, *values, limit)
        return rows

    def guide_matches(self, latitude: float, longitude: float, name: str, country: str,
                      city: str) -> list[dict]:
        """Resolve search leads only to independently listed, scoped catalog records."""
        stamp = self.path.stat()
        columns = _identity_columns(self.path, stamp.st_mtime_ns, stamp.st_size)
        required = {"name_en", "osm_name_raw", "wv_name", "article_title", "listing_type"}
        if not required <= columns:
            return []
        query = normalized_poi_name(name).replace(" ", "")
        statement, parameters = nearby_query(latitude, longitude, 15, extra_columns=
            ", name_en, osm_name_raw, wv_name, article_title, listing_type", columns=columns, exclude_accommodation=True)
        return self.db.query(self.path, statement + r"""
            SELECT * FROM measured WHERE distance_km <= ? AND country_code=?
              AND (lower(article_title)=lower(?) OR starts_with(lower(article_title),lower(?) || '/'))
              AND list_contains(['see','do','buy','eat','drink'], lower(listing_type))
              AND list_contains(list_transform([name,name_en,osm_name_raw,wv_name],
                  item -> regexp_replace(strip_accents(lower(nfc_normalize(item))), '[^\p{L}\p{N}]+', '', 'g')), ?)
            ORDER BY lower(article_title)=lower(?) DESC, distance_km, poi_id LIMIT 12
        """, *parameters, country, city, city, query, city)
