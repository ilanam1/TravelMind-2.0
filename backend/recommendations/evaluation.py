"""Run offline comparisons with `python -m backend.recommendations.evaluation`."""

import argparse
from collections import Counter
from dataclasses import asdict
from functools import partial
import json
from math import isfinite, log2
from pathlib import Path
from statistics import median
from time import perf_counter

from ..config import Settings
from ..db import DuckDBQueryService
from ..destinations import DestinationSearchService
from .catalog import INELIGIBLE_CATEGORIES, SECTION_RESERVE_DIVISOR, RecommendationCatalog, read_section_features
from .features import (
    FEATURE_ARTIFACT, LEGACY_MAPPING_VERSION, CatalogCandidate, FeatureEvidence, FeatureProfile, FeatureStatus,
    MappedFeature, map_features,
)
from .preferences import Interest, resolve_preferences
from .ranking import Constraints, PreparedPool, RankingMethod, prepare_candidates, rank_candidates


DESTINATIONS = (
    ("Rome", "IT", "3169070"), ("Bangkok", "TH", "1609350"), ("Paris", "FR", "2988507"),
)
REAL_PROFILES = {
    "history": {"history_culture": 5},
    "nature": {"nature": 5},
    "museums": {"museums_art": 5},
    "food": {"food": 5},
    "nightlife": {"nightlife": 5},
    "beaches": {"beaches": 5},
    "adventure": {"adventure": 5},
    "history_first": {"history_culture": 5, "museums_art": 1, "beaches": 1, "adventure": 1, "food": 1},
    "experiences_first": {"history_culture": 1, "museums_art": 5, "beaches": 5, "adventure": 5, "food": 1},
}


def relevance_metrics(ids: list[str], grades: dict[str, int], k: int) -> dict[str, float]:
    """Retain the original fully synthetic example's binary threshold."""
    if type(k) is not int or k < 1:
        raise ValueError("Evaluation cutoff must be a positive integer.")
    actual = [grades.get(poi_id, 0) for poi_id in ids[:k]]
    ideal = sorted(grades.values(), reverse=True)[:k]

    def dcg(values: list[int]) -> float:
        return sum((2 ** grade - 1) / log2(position + 2) for position, grade in enumerate(values))

    best = dcg(ideal)
    return {"precision_at_k": sum(grade > 0 for grade in actual) / k,
            "ndcg_at_k": dcg(actual) / best if best else 0.0}


def coverage(pool: PreparedPool) -> dict:
    return {
        "statuses": dict(Counter(profile.status for _, profile in pool.candidates)),
        "dimensions": dict(Counter(feature.interest for _, profile in pool.candidates for feature in profile.features)),
        "conflicting_sources": sum(profile.conflicting_sources for _, profile in pool.candidates),
        "source_metadata_incomplete": sum(profile.source_metadata_incomplete for _, profile in pool.candidates),
        "categories": dict(Counter(candidate.category or "(missing)" for candidate, _ in pool.candidates)),
        "sources": dict(Counter(candidate.source_type or "(missing)" for candidate, _ in pool.candidates)),
    }


def compare(pool: PreparedPool, preferences: dict[str, int], k: int, grades: dict[str, int] | None = None) -> dict:
    resolved = resolve_preferences(preferences)
    comparisons = {}
    for method in RankingMethod:
        start = perf_counter()
        batch = rank_candidates(pool, resolved, method=method, limit=k)
        results = batch.results
        elapsed_ms = (perf_counter() - start) * 1_000
        ids = [item.poi_id for item in results]
        violations = sum(
            not (isfinite(item.distance_km) and 0 <= item.distance_km <= pool.constraints.radius_km)
            or not (-90 <= item.latitude <= 90 and -180 <= item.longitude <= 180)
            or (item.latitude, item.longitude) == (0, 0)
            or (item.category or "").strip().lower() in pool.constraints.excluded_categories
            for item in results
        )
        first = results[0] if results else None
        row = {
            "ids": ids, "ranking_ms": round(elapsed_ms, 3),
            "interest_coverage": dict(batch.interest_coverage),
            "unsupported_interests": batch.unsupported_interests,
            "personalization_available": batch.personalization_available,
            "constraint_violation_rate": violations / len(results) if results else 0.0,
            "top": None if first is None else {
                "name": first.name, "poi_id": first.poi_id, "distance_km": round(first.distance_km, 4),
                "final": round(first.final_score, 4), "interest": round(first.interest_score, 4),
                "proximity": round(first.distance_score, 4),
            },
        }
        if grades is not None:
            row.update(relevance_metrics(ids, grades, k))
        comparisons[method] = row
    return comparisons


def synthetic_evaluation(k: int = 3) -> dict:
    fixture = (
        ("station", 0.2, "support", ()),
        ("cafe", 0.4, "food_drink", (Interest.FOOD,)),
        ("park", 0.7, "nature", (Interest.NATURE,)),
        ("gallery", 1.4, "sightseeing", (Interest.MUSEUMS_ART,)),
        ("archive", 2.0, "sightseeing", (Interest.HISTORY_CULTURE,)),
        ("heritage_gallery", 3.0, "sightseeing", (Interest.HISTORY_CULTURE, Interest.MUSEUMS_ART)),
        ("outside", 5.1, "nature", (Interest.NATURE,)),
    )
    # Independent task judgments: the archive best serves the history task, the gallery the art task.
    profiles = {
        "history": ({"history_culture": 5, "museums_art": 1}, {"archive": 3, "heritage_gallery": 2, "gallery": 1}),
        "museums": ({"history_culture": 1, "museums_art": 5}, {"gallery": 3, "heritage_gallery": 2, "archive": 1}),
    }
    rows = []
    kinds = {}
    for poi_id, distance, category, interests in fixture:
        rows.append(CatalogCandidate(
            poi_id=poi_id, name=poi_id, category=category, distance_km=distance, latitude=41.9, longitude=12.5,
            country_code=None, source_type=None, osm_source_id=None, wv_source_id=None,
        ))
        kinds[poi_id] = interests

    def reviewed_mapping(candidate: CatalogCandidate) -> FeatureProfile:
        features = tuple(MappedFeature(
            interest=interest, strength=1.0,
            evidence=FeatureEvidence(provider="curated", field="curated_label", value=interest),
        ) for interest in kinds[candidate.poi_id])
        return FeatureProfile(mapping_version="controlled-fixture-v1", features=features,
                              status=FeatureStatus.MAPPED if features else FeatureStatus.UNMAPPED)

    pool = prepare_candidates(rows, Constraints(radius_km=5, excluded_categories={"support"}), mapper=reviewed_mapping)
    return {"filters": asdict(pool.counts), "coverage": coverage(pool),
            "comparisons": {label: compare(pool, weights, k, grades) for label, (weights, grades) in profiles.items()}}


def real_evaluation(
    settings: Settings, limit: int, radius: float, k: int, *,
    destinations_to_test: tuple[tuple[str, str, str], ...] = DESTINATIONS,
) -> dict:
    db = DuckDBQueryService()
    destinations = DestinationSearchService(db, settings.geonames_path)
    catalog = RecommendationCatalog(db, settings.pois_path)
    constraints = Constraints(radius_km=radius)
    reports = {}
    for query, country, geonameid in destinations_to_test:
        destination = next(row for row in destinations.search(query, country, 15) if row.geonameid == geonameid)
        if destination.latitude is None or destination.longitude is None:
            raise ValueError(f"GeoNames has no usable coordinates for {query} ({geonameid}).")
        start = perf_counter()
        found = catalog.retrieve(destination.latitude, destination.longitude, constraints, limit=limit)
        retrieved = perf_counter()
        pool = prepare_candidates(found.candidates, constraints)
        prepared = perf_counter()
        baseline = prepare_candidates(
            found.candidates, constraints, mapper=partial(map_features, mapping_version=LEGACY_MAPPING_VERSION),
        )
        original_pool = catalog.retrieve(destination.latitude, destination.longitude, constraints, limit=limit,
                                         eligible_only=False)
        wider_pool = catalog.retrieve(destination.latitude, destination.longitude, constraints, limit=5_000)
        original_categories = Counter(item.category or "(missing)" for item in original_pool.candidates)
        reports[query] = {
            "destination": destination.model_dump(), "radius_km": radius, "within_radius": found.within_radius,
            "eligible_within_radius": found.eligible_within_radius,
            "original_pool_categories": dict(original_categories),
            "original_ineligible_slots": sum(original_categories[key] for key in INELIGIBLE_CATEGORIES),
            "wider_pool_section_features": dict(Counter(
                feature.interest for item in wider_pool.candidates for feature in item.section_features
            )),
            "filters": asdict(pool.counts), "coverage": coverage(pool),
            "baseline_coverage": coverage(baseline),
            "retrieve_ms": round((retrieved - start) * 1_000, 3), "prepare_ms": round((prepared - retrieved) * 1_000, 3),
            "comparisons": {name: compare(pool, weights, k) for name, weights in REAL_PROFILES.items()},
            "baseline_comparisons": {name: compare(baseline, weights, k) for name, weights in REAL_PROFILES.items()},
        }
    return reports


def retrieval_evaluation(settings: Settings, limit: int, radius: float, k: int) -> dict:
    """Compare bounded retrieval with the same mapper, radius, eligibility and ranking."""
    db = DuckDBQueryService()
    destinations = DestinationSearchService(db, settings.geonames_path)
    catalog = RecommendationCatalog(db, settings.pois_path)
    constraints = Constraints(radius_km=radius)
    cases = {
        "Rome history": ("3169070", {"history_culture": 5}),
        "Rome history and museums": ("3169070", {"history_culture": 5, "museums_art": 3}),
        "Bangkok museums": ("1609350", {"museums_art": 5}),
        "Paris museums": ("2988507", {"museums_art": 5}),
        "Honolulu beaches": ("5856195", {"beaches": 5}),
        "Canon City adventure": ("5416005", {"adventure": 5}),
    }
    status, _ = catalog.enrichment_snapshot()
    if status != "matched" or limit < SECTION_RESERVE_DIVISOR:
        raise ValueError("This comparison requires matching v2 enrichment and at least ten candidates.")
    reports = {}
    for label, (geonameid, weights) in cases.items():
        destination = destinations.lookup(geonameid)
        if destination is None:
            raise ValueError(f"GeoNames has no usable coordinates for {label} ({geonameid}).")
        timings = {"balanced": [], "interest_aware": []}
        pools = {}
        for repetition in range(4):
            order = ("balanced", "interest_aware") if repetition % 2 == 0 else ("interest_aware", "balanced")
            for method in order:
                reserve = limit // SECTION_RESERVE_DIVISOR if method == "interest_aware" else 0
                start = perf_counter()
                pools[method] = catalog.retrieve(
                    destination.latitude, destination.longitude, constraints, limit=limit,
                    requested_interests=tuple(Interest(key) for key in weights), section_reserve=reserve,
                )
                if pools[method].enrichment_status != "matched":
                    raise ValueError("Section enrichment became unavailable during the comparison.")
                if repetition:
                    timings[method].append((perf_counter() - start) * 1_000)
        available = {interest: pools["interest_aware"].section_available.get(interest, 0) for interest in weights}
        methods = {}
        for method, selection in pools.items():
            pool = prepare_candidates(selection.candidates, constraints)
            ranking = compare(pool, weights, k)[RankingMethod.PERSONALIZED]
            methods[method] = {
                "candidate_count": len(pool.candidates), "reserved": selection.reserved_count,
                "excluded_category": selection.excluded_category, "duplicate_rows": selection.duplicate_rows,
                "retrieve_median_ms": round(median(timings[method]), 2), "ranking": ranking,
                "evidence_recall": {
                    interest: ranking["interest_coverage"][interest] / count if count else None
                    for interest, count in available.items()
                },
            }
        reports[label] = {"geonameid": geonameid, "available": available, "methods": methods}
    return {"radius_km": radius, "candidate_limit": limit, "cases": reports}


def catalog_mapping_coverage(settings: Settings) -> dict:
    db = DuckDBQueryService()
    enrichments = read_section_features(db, settings.pois_path, settings.pois_path.with_name(FEATURE_ARTIFACT))
    rows = db.query(settings.pois_path, """
        WITH raw AS (SELECT * FROM read_parquet(?)),
        evidence AS (SELECT unnest(?::VARCHAR[]) AS evidence_id)
        SELECT evidence_id, raw.source_type, nullif(trim(travel_category), '') AS category,
               primary_category, travelmind_categories, listing_type,
               nullif(trim(osm_source_id), '') IS NOT NULL AS osm,
               CASE WHEN evidence_id IS NOT NULL THEN raw.wv_source_id
                    WHEN nullif(trim(raw.wv_source_id), '') IS NOT NULL THEN 'present' END AS wv_source_id,
               coalesce(isfinite(latitude) AND isfinite(longitude) AND latitude BETWEEN -90 AND 90
                   AND longitude BETWEEN -180 AND 180 AND (latitude <> 0 OR longitude <> 0), false) AS geographic,
               coalesce(regexp_matches(name, '[^[:space:]]') AND regexp_matches(poi_id, '[^[:space:]]')
                   AND NOT starts_with(lower(trim(poi_id)), 'tm:') AND
                   NOT coalesce(list_contains(?::VARCHAR[], lower(trim(travel_category))), false), false) AS eligible_label,
               count(*) AS frequency
        FROM raw LEFT JOIN evidence ON raw.poi_id=evidence_id
        GROUP BY ALL
    """, list(enrichments), list(INELIGIBLE_CATEGORIES))
    scopes = ("global", "geographic", "eligible")
    coverage_report = {
        version: {scope: {"statuses": Counter(), "categories": {}, "sources": {}, "dimensions": Counter(),
                          "conflicting_sources": 0} for scope in scopes}
        for version in ("before", "after")
    }
    for row in rows:
        evidence_id = row["evidence_id"]
        candidate = CatalogCandidate(
            poi_id=evidence_id or "coverage", name="coverage", distance_km=0, latitude=1, longitude=1, country_code=None,
            osm_source_id="present" if row["osm"] else None, section_features=enrichments.get(evidence_id, ()),
            **row,
        )
        count = row["frequency"]
        for version, profile in (
            ("before", map_features(candidate, mapping_version=LEGACY_MAPPING_VERSION)),
            ("after", map_features(candidate)),
        ):
            for scope in scopes:
                if (scope != "global" and not row["geographic"]) or (scope == "eligible" and not row["eligible_label"]):
                    continue
                result = coverage_report[version][scope]
                result["statuses"][profile.status] += count
                result["categories"].setdefault(candidate.category or "(missing)", Counter())[profile.status] += count
                result["sources"].setdefault(candidate.source_type or "(missing)", Counter())[profile.status] += count
                result["conflicting_sources"] += count if profile.conflicting_sources else 0
                for feature in profile.features:
                    result["dimensions"][feature.interest] += count
    return coverage_report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidates", type=int, default=1_000)
    parser.add_argument("--radius-km", type=float, default=3)
    parser.add_argument("--top", type=int, default=3)
    parser.add_argument("--catalog-coverage", action="store_true")
    parser.add_argument("--enrichment-cases", action="store_true")
    parser.add_argument("--retrieval-comparison", action="store_true")
    parser.add_argument("--benchmark", choices=("prepare", "behavior", "retrieval", "quality", "performance"))
    parser.add_argument("--benchmark-dir", type=Path)
    parser.add_argument("--scenario-file", type=Path)
    args = parser.parse_args()
    if args.benchmark:
        from .benchmark import ROOT, benchmark_command

        result = benchmark_command(args.benchmark, args.benchmark_dir or ROOT, args.scenario_file or ROOT / "scenarios.json")
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    settings = Settings()
    if args.retrieval_comparison:
        print(json.dumps(retrieval_evaluation(settings, args.candidates, args.radius_km, args.top),
                         ensure_ascii=False, indent=2))
        return
    destinations = DESTINATIONS
    if args.enrichment_cases:
        destinations += (("Honolulu", "US", "5856195"), ("Canon City", "US", "5416005"))
    data = {"synthetic": synthetic_evaluation(args.top),
            "real_smoke": real_evaluation(settings, args.candidates, args.radius_km, args.top,
                                          destinations_to_test=destinations)}
    if args.catalog_coverage:
        data["catalog_mapping_coverage"] = catalog_mapping_coverage(settings)
    print(json.dumps(data, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
