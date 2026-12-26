from collections import defaultdict
import sqlite3
from dataclasses import dataclass
from functools import lru_cache
from hashlib import file_digest
from pathlib import Path
from typing import Literal

from pydantic import ValidationError

from ..accommodation import external_is_accommodation
from ..catalog_identity import AcceptedCatalogPOI, SelectionError
from ..db import DatasetUnavailable, DuckDBQueryService
from ..discovery_store import DiscoveryOffer, DiscoveryOverlay, km_between
from ..pois import _identity_columns, identity_labels, nearby_query
from .features import (
    FEATURE_ARTIFACT, MAPPING_VERSION, SECTION_EVIDENCE_STATUS, CatalogCandidate, FeatureEvidence, FeatureProfile,
    MappedFeature, category_key, map_features,
)
from .preferences import Interest
from .ranking import Constraints, DEFAULT_CANDIDATE_COUNT, MAX_CANDIDATE_COUNT, valid_coordinates


FEATURE_COLUMNS = ", primary_category, travelmind_categories, listing_type"
WIKIDATA_COLUMN = ", coalesce(trim(wikidata), '') AS wikidata"


def feature_columns(columns: frozenset[str] | None) -> str:
    """Feature columns, plus the prominence evidence (Wikidata identifier, listed hours or price) this snapshot has."""
    extra = WIKIDATA_COLUMN if columns and "wikidata" in columns else ""
    if columns and {"hours", "price"} <= columns:
        extra += ", (coalesce(trim(hours), '') <> '' OR coalesce(trim(price), '') <> '') AS visit_info"
    return FEATURE_COLUMNS + extra
INELIGIBLE_CATEGORIES = ("accommodation", "support")
SECTION_ONLY_INTERESTS = (
    Interest.BEACHES, Interest.HISTORY_CULTURE, Interest.MUSEUMS_ART, Interest.ADVENTURE,
)
SECTION_RESERVE_DIVISOR = 10
EnrichmentStatus = Literal["matched", "missing", "stale", "empty", "unavailable"]

POOL_INPUT = """
    , radius_rows AS MATERIALIZED (
        SELECT *, NOT coalesce(list_contains(?::VARCHAR[], lower(category)), false) AS is_eligible,
               NOT starts_with(lower(trim(poi_id)), 'tm:') AS is_public
        FROM measured
        WHERE distance_km <= ? AND (? IS NULL OR country_code = ?)
    ), variants AS (
        SELECT DISTINCT * EXCLUDE (is_eligible, is_public)
        FROM radius_rows WHERE is_eligible AND is_public
    ), unique_rows AS (
        SELECT *, count(*) OVER (PARTITION BY poi_id) AS variants FROM variants
    ), radius_counts AS (
        SELECT count(*) AS within_radius,
               count(*) FILTER (WHERE NOT is_eligible) AS excluded_category,
               count(*) FILTER (WHERE is_eligible AND NOT is_public) AS invalid,
               count(*) FILTER (WHERE is_eligible AND is_public) AS eligible_rows
        FROM radius_rows
    ), id_counts AS (
        SELECT count(*) FILTER (WHERE variants = 1) AS eligible_within_radius,
               count(DISTINCT poi_id) FILTER (WHERE variants > 1) AS conflicting_ids
        FROM unique_rows
    ), counts AS (
        SELECT * EXCLUDE (eligible_rows), eligible_rows - eligible_within_radius AS duplicate_rows
        FROM radius_counts CROSS JOIN id_counts
    ), nearest AS (
        SELECT * EXCLUDE (variants),
            row_number() OVER (ORDER BY distance_km, poi_id) AS proximity_rank
        FROM unique_rows WHERE variants = 1
    ), eligible AS (
        SELECT *, row_number() OVER (PARTITION BY lower(category) ORDER BY proximity_rank) AS category_rank
        FROM nearest
    ), balanced AS MATERIALIZED (
        SELECT *, row_number() OVER (ORDER BY proximity_rank > ?, category_rank, proximity_rank) AS pool_rank
        FROM eligible
        ORDER BY pool_rank LIMIT ?
    )
"""

SECTION_ROWS = """
    SELECT DISTINCT poi_id, interest, strength, matched_value, evidence_ref
    FROM read_parquet(?)
    WHERE mapping_version=? AND evidence_status=? AND catalog_sha256=?
      AND source_field='section_title' AND poi_id='wv:' || wv_source_id
      AND starts_with(evidence_ref, 'enwikivoyage:' || article_id || ':' || wv_source_id || ':')
      AND regexp_full_match(evidence_ref, 'enwikivoyage:[0-9]+:wv_[0-9]+:wv_section_[0-9]+')
      AND isfinite(strength) AND strength > 0 AND strength <= 1
      AND length(matched_value) BETWEEN 1 AND 100
"""

SECTION_RESERVE = """
    , section_rows AS MATERIALIZED ({section_rows}),
    section_matches AS MATERIALIZED (
        SELECT poi_id, interest
        FROM section_rows
        WHERE poi_id IN (
            SELECT poi_id FROM section_rows GROUP BY poi_id HAVING count(DISTINCT evidence_ref) = 1
        )
          AND list_contains(?::VARCHAR[], interest)
        GROUP BY poi_id, interest HAVING count(*) = 1
    ), available_sections AS MATERIALIZED (
        SELECT m.*, e.proximity_rank
        FROM section_matches m JOIN eligible e USING (poi_id)
        WHERE e.source_type = 'wikivoyage_only' AND e.poi_id = 'wv:' || trim(e.wv_source_id)
    ), new_sections AS (
        SELECT *, row_number() OVER (PARTITION BY interest ORDER BY proximity_rank) AS interest_rank
        FROM available_sections ANTI JOIN balanced USING (poi_id)
    ), reserved AS MATERIALIZED (
        SELECT poi_id, min(interest_rank) AS interest_rank, min(proximity_rank) AS proximity_rank
        FROM new_sections GROUP BY poi_id
        ORDER BY interest_rank, proximity_rank LIMIT ?
    ), combined AS (
        SELECT * FROM balanced WHERE pool_rank <= (? - (SELECT count(*) FROM reserved))
        UNION ALL
        SELECT eligible.*, ? + row_number() OVER (ORDER BY interest_rank, reserved.proximity_rank) AS pool_rank
        FROM reserved JOIN eligible USING (poi_id)
    )
    SELECT * EXCLUDE (pool_rank, proximity_rank, category_rank),
        (SELECT count(*) FROM reserved) AS reserved_count,
        (SELECT map_from_entries(list((interest, total))) FROM
            (SELECT interest, count(*) AS total FROM available_sections GROUP BY interest)
        ) AS section_available
    FROM counts LEFT JOIN combined ON true
    ORDER BY pool_rank
"""

BALANCED_RESULT = """
    SELECT * EXCLUDE (pool_rank, proximity_rank, category_rank)
    FROM counts LEFT JOIN balanced ON true
    ORDER BY pool_rank
"""


@dataclass(frozen=True)
class CatalogPool:
    candidates: tuple[CatalogCandidate, ...]
    within_radius: int
    eligible_within_radius: int
    excluded_category: int
    invalid: int
    duplicate_rows: int
    conflicting_ids: int
    enrichment_status: EnrichmentStatus
    reserved_count: int
    section_available: dict[Interest, int]


@lru_cache(maxsize=8)
def _snapshot_digest(path: Path, stamp: tuple[int, int, int, int, int]) -> str:
    with path.open("rb") as source:
        return file_digest(source, "sha256").hexdigest()


def _catalog_digest(catalog: Path) -> str:
    stat = catalog.stat()
    return _snapshot_digest(catalog.resolve(), (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns))


def read_section_features(
    db: DuckDBQueryService, catalog: Path, artifact: Path, candidate_ids: list[str] | None = None,
) -> dict[str, tuple[MappedFeature, ...]]:
    if not artifact.is_file() or candidate_ids == []:
        return {}
    rows = db.query(artifact, SECTION_ROWS + """
        AND (? OR poi_id IN (SELECT unnest(?::VARCHAR[])))
        ORDER BY poi_id, interest, evidence_ref, matched_value, strength
    """, MAPPING_VERSION, SECTION_EVIDENCE_STATUS, _catalog_digest(catalog), candidate_ids is None, candidate_ids or [])
    grouped = defaultdict(list)
    for row in rows:
        grouped[row["poi_id"]].append(MappedFeature(
            interest=row["interest"], strength=row["strength"],
            evidence=FeatureEvidence(provider="wikivoyage", field="section_title", value=row["matched_value"],
                                     reference=row["evidence_ref"]),
        ))
    return {poi_id: tuple(features) for poi_id, features in grouped.items()}


class RecommendationCatalog:
    def __init__(self, db: DuckDBQueryService, path: Path, *, features_path: Path | None = None,
                 overlay: DiscoveryOverlay | None = None) -> None:
        self.db = db
        self.path = path
        self.features_path = features_path if features_path is not None else path.with_name(FEATURE_ARTIFACT)
        self.overlay = overlay

    def discovery_offers(self, geonameid: str) -> list[DiscoveryOffer]:
        try:
            offers = self.overlay.offers(geonameid) if self.overlay else []
        except (OSError, sqlite3.Error, ValidationError):
            return []
        return offers

    def result_identity_labels(self, ids: list[str]) -> dict[str, dict]:
        try:
            return identity_labels(self.db, self.path, ids)
        except (DatasetUnavailable, OSError):
            return {}

    def discovery_candidates(
        self, offers: list[DiscoveryOffer], latitude: float, longitude: float, constraints: Constraints,
        present: set[str],
    ) -> tuple[CatalogCandidate, ...]:
        candidates = []
        missing_local = []
        for offer in offers:
            if offer.catalog_id in present:
                continue
            place = offer.external_place
            if place is None:
                missing_local.append(offer.catalog_id)
                continue
            if external_is_accommodation(place.name, place.category):
                continue  # offers cached before Stage 6.20 may still contain lodging
            candidates.append(CatalogCandidate(
                poi_id=offer.catalog_id, name=place.name, latitude=place.latitude, longitude=place.longitude,
                distance_km=km_between(latitude, longitude, place.latitude, place.longitude),
                country_code=place.country_code, category=place.category, source_type="verified_external",
                osm_source_id=None, wv_source_id=None,
            ))
        if missing_local:
            statement, parameters = nearby_query(latitude, longitude, constraints.radius_km, extra_columns=feature_columns(self._columns()),
                                                 columns=self._columns())
            try:
                # `parameters` ends with the radius, which this suffix binds first, then the identifiers.
                rows = self.db.query(self.path, statement + """
                    SELECT * FROM measured WHERE distance_km <= ? AND list_contains(?::VARCHAR[], poi_id)
                    QUALIFY count(*) OVER (PARTITION BY poi_id) = 1
                """, *parameters, missing_local)
                candidates.extend(CatalogCandidate.model_validate(row) for row in rows
                                  if category_key(row["category"]) not in INELIGIBLE_CATEGORIES)
            except (DatasetUnavailable, ValidationError):
                pass
        return tuple(candidates)

    def _columns(self) -> frozenset[str] | None:
        """Columns of the catalog file, so the shared accommodation rule can use the evidence this snapshot has."""
        try:
            stamp = self.path.stat()
            return _identity_columns(self.path, stamp.st_mtime_ns, stamp.st_size)
        except (OSError, DatasetUnavailable):
            return None

    def enrichment_snapshot(self) -> tuple[EnrichmentStatus, str | None]:
        if not self.features_path.is_file():
            return "missing", None
        try:
            digest = _catalog_digest(self.path)
            counts, = self.db.query(self.features_path, """
                SELECT count(*) AS total, count(*) FILTER (
                    WHERE catalog_sha256=$2 AND mapping_version=$3 AND evidence_status=$4
                ) AS matching FROM read_parquet($1)
            """, digest, MAPPING_VERSION, SECTION_EVIDENCE_STATUS)
        except (DatasetUnavailable, OSError):
            return "unavailable", None
        if not counts["total"]:
            return "empty", None
        if counts["matching"] != counts["total"]:
            return "stale", None
        return "matched", digest

    def feedback_features(self, poi: AcceptedCatalogPOI) -> FeatureProfile:
        """Read the recommendation features for one verified source identity in the same snapshot."""
        if poi.catalog_id.startswith("ext:"):
            return map_features(CatalogCandidate(
                poi_id=poi.catalog_id, name=poi.name, latitude=poi.latitude, longitude=poi.longitude, distance_km=0,
                category=poi.provenance.get("category"), country_code=poi.provenance.get("country_code"),
                source_type="verified_external", osm_source_id=None, wv_source_id=None,
            ))
        statement, parameters = nearby_query(poi.latitude, poi.longitude, 0.01, extra_columns=FEATURE_COLUMNS,
                                             columns=self._columns())
        try:
            if _catalog_digest(self.path) != poi.snapshot_sha256:
                raise DatasetUnavailable
            rows = self.db.query(self.path, statement + " SELECT * FROM measured WHERE poi_id = ? LIMIT 2",
                                 *parameters[:-1], poi.catalog_id)
            if len(rows) != 1:
                raise DatasetUnavailable
            row, = rows
            if category_key(row["category"]) in INELIGIBLE_CATEGORIES:
                raise SelectionError(422, "feedback_poi_ineligible", "This catalog category is ineligible for feedback.")
            features = {}
            if row["source_type"] == "wikivoyage_only" and self.enrichment_snapshot()[0] == "matched":
                try:
                    features = read_section_features(self.db, self.path, self.features_path, [poi.catalog_id])
                except (DatasetUnavailable, OSError, ValidationError):
                    features = {}
            candidate = CatalogCandidate.model_validate(row | {"section_features": features.get(poi.catalog_id, ())})
            if _catalog_digest(self.path) != poi.snapshot_sha256:
                raise DatasetUnavailable
        except OSError:
            raise DatasetUnavailable from None
        return map_features(candidate)

    def retrieve(
        self, latitude: float, longitude: float, constraints: Constraints, *, limit: int = DEFAULT_CANDIDATE_COUNT,
        eligible_only: bool = True, requested_interests: tuple[Interest, ...] = (), section_reserve: int = 0,
    ) -> CatalogPool:
        if type(limit) is not int or not 1 <= limit <= MAX_CANDIDATE_COUNT:
            raise ValueError(f"Retrieve between 1 and {MAX_CANDIDATE_COUNT} candidates.")
        # Null Island is a POI sentinel, and is still a valid geographic search center.
        if not valid_coordinates(latitude, longitude) and (latitude, longitude) != (0, 0):
            raise ValueError("Use valid search coordinates.")
        if type(section_reserve) is not int or not 0 <= section_reserve <= limit // 2:
            raise ValueError("The section reserve must fit within half the candidate budget.")
        statement, parameters = nearby_query(
            latitude, longitude, constraints.radius_km,
            categories=sorted(constraints.included_categories), extra_columns=feature_columns(self._columns()), columns=self._columns(),
        )
        exclusions = set(INELIGIBLE_CATEGORIES if eligible_only else ()) | constraints.excluded_categories
        statement += POOL_INPUT
        args = [*parameters[:-1], sorted(exclusions), parameters[-1],
                constraints.country_code, constraints.country_code, (limit + 1) // 2, limit]
        status, digest = self.enrichment_snapshot()
        section_interests = [interest for interest in SECTION_ONLY_INTERESTS if interest in requested_interests]
        section_features = {}
        try:
            if status == "matched" and section_interests and section_reserve:
                rows = self.db.query(
                    self.path, statement + SECTION_RESERVE.format(section_rows=SECTION_ROWS), *args,
                    str(self.features_path), MAPPING_VERSION, SECTION_EVIDENCE_STATUS, digest, section_interests,
                    section_reserve, limit, limit,
                )
            else:
                rows = self.db.query(self.path, statement + BALANCED_RESULT, *args)
            if status == "matched":
                section_features = read_section_features(
                    self.db, self.path, self.features_path,
                    [row["poi_id"] for row in rows if row["source_type"] == "wikivoyage_only"],
                )
        except (DatasetUnavailable, OSError, ValidationError):
            if status != "matched":
                raise
            status = "unavailable"
            rows = self.db.query(self.path, statement + BALANCED_RESULT, *args)
        candidates = tuple(
            CatalogCandidate.model_validate(row | {"section_features": section_features.get(row["poi_id"], ())})
            for row in rows if row["poi_id"] is not None
        )
        counts = rows[0]
        return CatalogPool(
            candidates, counts["within_radius"], counts["eligible_within_radius"], counts["excluded_category"],
            counts["invalid"], counts["duplicate_rows"], counts["conflicting_ids"], status,
            counts.get("reserved_count", 0),
            {Interest(key): value for key, value in (counts.get("section_available") or {}).items()},
        )
