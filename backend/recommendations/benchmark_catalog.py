from collections import Counter
from hashlib import file_digest
from pathlib import Path
from time import perf_counter

from ..db import DuckDBQueryService
from ..models import Destination
from ..pois import nearby_query
from .catalog import (
    FEATURE_COLUMNS, INELIGIBLE_CATEGORIES, POOL_INPUT, SECTION_RESERVE_DIVISOR, RecommendationCatalog,
    read_section_features,
)
from .features import MAPPING_VERSION, CatalogCandidate, category_key, map_features
from .preferences import Interest, ResolvedPreferences
from .ranking import SCORING_VERSION, ComponentWeights, Constraints, PreparedPool, prepare_candidates


def sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def snapshot(catalog: RecommendationCatalog, destinations_path: Path) -> dict:
    status, digest = catalog.enrichment_snapshot()
    if status != "matched" or digest is None:
        raise ValueError(f"The benchmark requires compatible enrichment. Snapshot status is {status}.")
    return {
        "catalog_sha256": digest,
        "enrichment_sha256": sha256(catalog.features_path),
        "geonames_sha256": sha256(destinations_path),
        "mapping_version": MAPPING_VERSION,
        "scoring_version": SCORING_VERSION,
        "scoring_weights": ComponentWeights().model_dump(),
        "section_reserve_divisor": SECTION_RESERVE_DIVISOR,
    }


def active_interests(preferences: ResolvedPreferences) -> tuple[Interest, ...]:
    return tuple(item.interest for item in preferences.interests if item.weight > 0)


class TimedQueries(DuckDBQueryService):
    """Attribute existing catalog queries without instrumenting production requests."""

    def __init__(self) -> None:
        self.elapsed: Counter[Path] = Counter()

    def query(self, path: Path, statement: str, *parameters: object) -> list[dict]:
        start = perf_counter()
        try:
            return super().query(path, statement, *parameters)
        finally:
            self.elapsed[path] += perf_counter() - start


def retrieve_pool(
    catalog: RecommendationCatalog, destination: Destination, constraints: Constraints, limit: int,
    interests: tuple[Interest, ...] = (), *, aware: bool = False,
) -> tuple[PreparedPool, dict]:
    db = catalog.db
    db.elapsed.clear()
    start = perf_counter()
    selection = catalog.retrieve(
        destination.latitude, destination.longitude, constraints, limit=limit,
        requested_interests=interests, section_reserve=limit // SECTION_RESERVE_DIVISOR if aware else 0,
    )
    retrieved = perf_counter()
    if selection.enrichment_status != "matched":
        raise ValueError(f"Benchmark enrichment changed during retrieval: {selection.enrichment_status}.")
    strict_constraints = constraints.model_copy(update={
        "excluded_categories": constraints.excluded_categories | set(INELIGIBLE_CATEGORIES),
    })
    pool = prepare_candidates(selection.candidates, strict_constraints)
    prepared = perf_counter()
    return pool, {
        "within_radius": selection.within_radius,
        "eligible": selection.eligible_within_radius,
        "excluded": selection.excluded_category,
        "invalid": selection.invalid,
        "duplicate_rows": selection.duplicate_rows,
        "conflicting_ids": selection.conflicting_ids,
        "reserved": selection.reserved_count,
        "section_available": selection.section_available,
        "retrieved": len(selection.candidates),
        "prepared": len(pool.candidates),
        "timings_ms": {
            "geographic_query": db.elapsed[catalog.path] * 1000,
            "enrichment_queries": db.elapsed[catalog.features_path] * 1000,
            "adapter_overhead": max(0.0, retrieved - start - sum(db.elapsed.values())) * 1000,
            "feature_preparation": (prepared - retrieved) * 1000,
            "retrieve_and_prepare": (prepared - start) * 1000,
        },
    }


def available_evidence(
    catalog: RecommendationCatalog, destination: Destination, constraints: Constraints, sections: dict,
) -> tuple[int, Counter[Interest]]:
    """Map unique eligible rows with the current mapper and aggregate exact in-radius evidence."""
    statement, params = nearby_query(
        destination.latitude, destination.longitude, constraints.radius_km, extra_columns=FEATURE_COLUMNS,
    )
    excluded = sorted(set(INELIGIBLE_CATEGORIES) | constraints.excluded_categories)
    groups = catalog.db.query(catalog.path, statement + POOL_INPUT + """
        SELECT section_id, n.source_type, category, primary_category, travelmind_categories, listing_type,
               nullif(trim(osm_source_id), '') IS NOT NULL AS has_osm,
               CASE WHEN section_id IS NOT NULL THEN wv_source_id
                    WHEN nullif(trim(wv_source_id), '') IS NOT NULL THEN 'present' END AS wv_source_id,
               count(*) AS frequency
        FROM nearest n
        LEFT JOIN (SELECT unnest(?::VARCHAR[]) AS section_id) s
          ON n.poi_id = s.section_id AND n.source_type='wikivoyage_only'
        GROUP BY ALL
    """, *params[:-1], excluded, params[-1], 1, 1, sorted(sections))
    counts: Counter[Interest] = Counter()
    for group in groups:
        poi_id = group["section_id"]
        candidate = CatalogCandidate(
            poi_id=poi_id or "benchmark-aggregate", name="benchmark-aggregate", latitude=1, longitude=1,
            distance_km=0, country_code=None, osm_source_id="present" if group["has_osm"] else None,
            section_features=sections.get(poi_id, ()), **group,
        )
        for feature in map_features(candidate).features:
            counts[feature.interest] += group["frequency"]
    return sum(group["frequency"] for group in groups), counts


def review_probes(
    catalog: RecommendationCatalog, destination: Destination, constraints: Constraints, probes: dict[str, str],
) -> dict[str, tuple[bool, float]]:
    if not probes:
        return {}
    statement, params = nearby_query(destination.latitude, destination.longitude, constraints.radius_km)
    rows = catalog.db.query(catalog.path, statement + """
        SELECT poi_id, category, distance_km FROM measured WHERE distance_km <= ?
          AND list_contains(?::VARCHAR[], poi_id)
    """, *params, sorted(probes))
    if len(rows) != len(probes) or {row["poi_id"] for row in rows} != probes.keys():
        raise ValueError("A review probe is missing, ambiguous, or outside its scenario radius.")
    excluded = set(INELIGIBLE_CATEGORIES) | constraints.excluded_categories
    return {row["poi_id"]: (category_key(row["category"]) not in excluded, row["distance_km"]) for row in rows}


def review_metadata(catalog: RecommendationCatalog, ids: set[str]) -> dict[str, dict]:
    rows = catalog.db.query(catalog.path, r"""
        SELECT poi_id, trim(name) AS poi_name, travel_category AS source_category, source_type, listing_type,
               left(trim(regexp_replace(coalesce(description, ''), '\s+', ' ', 'g')), 600) AS source_description
        FROM read_parquet(?) WHERE list_contains(?::VARCHAR[], poi_id)
    """, sorted(ids))
    if len(rows) != len(ids) or {row["poi_id"] for row in rows} != ids:
        raise ValueError("Review metadata is missing or ambiguous for a selected catalog ID.")
    return {row["poi_id"]: row for row in rows}
