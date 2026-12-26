from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import ValidationError

from .db import DuckDBQueryService
from .models import Destination, TripDestination

DESTINATION_QUERY = """
    WITH source AS (
        SELECT * FROM read_parquet(?)
    ), search AS (
        SELECT lower(?::VARCHAR) AS term, ?::VARCHAR AS wanted_country
    ), places AS (
        SELECT trim(geonameid) AS geonameid, trim(name) AS name,
               nullif(upper(trim(country_code)), '') AS country_code,
               nullif(trim(admin1_code), '') AS admin1_code,
               nullif(trim(admin2_code), '') AS admin2_code,
               latitude, longitude, nullif(trim(timezone), '') AS timezone,
               population, nullif(trim(destination_type), '') AS destination_type,
               lower(trim(name)) AS canonical,
               list_transform(list_append(string_split(coalesce(alternatenames, ''), ','),
                               coalesce(asciiname, '')), alias -> lower(trim(alias))) AS aliases,
               term
        FROM source CROSS JOIN search
        WHERE regexp_matches(name, '[^[:space:]]') AND nullif(trim(geonameid), '') IS NOT NULL
          AND (wanted_country IS NULL OR upper(trim(country_code)) = wanted_country)
    ), ranked AS (
        SELECT *, CASE
            WHEN canonical = term THEN 0
            WHEN list_contains(aliases, term) THEN 1
            WHEN starts_with(canonical, term) THEN 2
            WHEN length(list_filter(aliases, alias -> starts_with(alias, term))) > 0 THEN 3
            WHEN contains(canonical, term) THEN 4
            WHEN length(list_filter(aliases, alias -> contains(alias, term))) > 0 THEN 5
        END AS match_rank,
        isfinite(latitude) AND latitude BETWEEN -90 AND 90
        AND isfinite(longitude) AND longitude BETWEEN -180 AND 180 AS valid_coordinates
        FROM places
    )
    SELECT geonameid, name, country_code, admin1_code, admin2_code,
           CASE WHEN valid_coordinates THEN latitude END AS latitude,
           CASE WHEN valid_coordinates THEN longitude END AS longitude,
           timezone, population, destination_type
    FROM ranked
    WHERE match_rank IS NOT NULL
    ORDER BY match_rank, population DESC NULLS LAST, name, geonameid
    LIMIT ?
"""

DESTINATION_BY_ID = """
    SELECT trim(geonameid) AS geonameid, trim(name) AS name,
           nullif(upper(trim(country_code)), '') AS country_code,
           nullif(trim(admin1_code), '') AS admin1_code,
           nullif(trim(admin2_code), '') AS admin2_code,
           latitude, longitude, nullif(trim(timezone), '') AS timezone,
           population, nullif(trim(destination_type), '') AS destination_type
    FROM read_parquet(?)
    WHERE trim(geonameid) = ?
    LIMIT 2
"""


class DestinationSearchService:
    def __init__(self, db: DuckDBQueryService, path: Path) -> None:
        self.db = db
        self.path = path

    def search(self, name: str, country_code: str | None, limit: int) -> list[Destination]:
        country = country_code.upper() if country_code else None
        rows = self.db.query(self.path, DESTINATION_QUERY, name, country, limit)
        return [Destination.model_validate(row) for row in rows]

    def lookup(self, geonameid: str) -> Destination | None:
        """Resolve a unique, usable search center from the local GeoNames snapshot."""
        rows = self.db.query(self.path, DESTINATION_BY_ID, geonameid)
        if len(rows) != 1:
            return None
        result = Destination.model_validate(rows[0])
        lat, lon = result.latitude, result.longitude
        if not result.name or lat is None or lon is None or not (-90 <= lat <= 90 and -180 <= lon <= 180):
            return None
        return result

    def lookup_for_trip(self, geonameid: str) -> TripDestination | None:
        """Project a validated destination snapshot for a newly created trip."""
        try:
            place = self.lookup(geonameid)
            if place is None or place.geonameid != geonameid:
                return None
            if place.timezone is not None:
                ZoneInfo(place.timezone)
            return TripDestination.model_validate(place.model_dump())
        except (ValidationError, ZoneInfoNotFoundError, ValueError):
            return None
