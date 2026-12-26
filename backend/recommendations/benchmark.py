"""Run the fixed, offline recommendation benchmark and score independent annotations."""

import json
import os
import platform
from collections import Counter
from dataclasses import asdict
from hashlib import sha256 as digest
from math import isfinite
from pathlib import Path
from statistics import mean, median
from time import perf_counter
from typing import Annotated, Self

import duckdb
from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..config import Settings
from ..destinations import DestinationSearchService
from ..recommendation_api import CatalogCategory
from .benchmark_catalog import (
    TimedQueries, active_interests, available_evidence, retrieve_pool, review_metadata, review_probes, sha256, snapshot,
)
from .benchmark_metrics import compare_lists
from .benchmark_review import annotation_rows, evaluate_annotations, read_annotations, write_annotation_template
from .catalog import INELIGIBLE_CATEGORIES, SECTION_ONLY_INTERESTS, RecommendationCatalog, read_section_features
from .features import category_key
from .preferences import Interest, ResolvedPreferences, Weight, resolve_preferences
from .ranking import (
    MAX_CANDIDATE_COUNT, MAX_RESULT_COUNT, Constraints, PreparedPool, RankingMethod, rank_candidates, valid_coordinates,
)

ROOT = Path(__file__).resolve().parents[2] / "evaluation" / "recommendations"
MANIFEST_VERSION = 1
MANIFEST_NAME = "manifest.json"
ANNOTATION_NAME = "relevance_annotations.csv"


class Scenario(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
    geonameid: str = Field(strict=True, pattern=r"^[0-9]{1,12}$")
    description: str = Field(min_length=1, max_length=500)
    radius_km: float = Field(default=8, strict=True, gt=0, le=200, allow_inf_nan=False)
    excluded_categories: frozenset[CatalogCategory] = frozenset()
    global_interests: dict[Interest, Weight] = Field(default_factory=dict)
    trip_interests: dict[Interest, Weight] = Field(default_factory=dict)
    review_probes: dict[str, str] = Field(default_factory=dict, max_length=10)

    @property
    def constraints(self) -> Constraints:
        return Constraints(radius_km=self.radius_km, excluded_categories=self.excluded_categories)

    @property
    def scope(self) -> tuple:
        return self.geonameid, self.radius_km, self.excluded_categories


class BenchmarkSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: str = Field(min_length=1)
    candidate_budget: int = Field(strict=True, ge=10, le=MAX_CANDIDATE_COUNT)
    cutoffs: tuple[Annotated[int, Field(strict=True)], ...] = Field(min_length=1, max_length=5)
    scenarios: tuple[Scenario, ...] = Field(min_length=1, max_length=50)
    contrasts: tuple[tuple[str, str], ...] = ()

    @model_validator(mode="after")
    def validate_experiment(self) -> Self:
        by_id = {item.id: item for item in self.scenarios}
        if len(by_id) != len(self.scenarios):
            raise ValueError("Scenario IDs must be unique.")
        if sorted(set(self.cutoffs)) != list(self.cutoffs) or not 1 <= self.cutoffs[0] <= self.cutoffs[-1] <= MAX_RESULT_COUNT:
            raise ValueError("Cutoffs must be unique, ascending, and within the supported result limit.")
        for a, b in self.contrasts:
            if a == b or a not in by_id or b not in by_id or by_id[a].scope != by_id[b].scope:
                raise ValueError("A contrast requires two distinct scenarios with identical geographic constraints.")
        return self


def pipeline_results(
    pool: PreparedPool, preferences: ResolvedPreferences, method: RankingMethod, result_limit: int, candidate_budget: int,
) -> dict:
    start = perf_counter()
    batch = rank_candidates(pool, preferences, method=method, limit=result_limit)
    ranking_ms = (perf_counter() - start) * 1000

    def violations(items) -> dict[str, int]:
        return {
            "radius": sum(not isfinite(item.distance_km) or not 0 <= item.distance_km <= pool.constraints.radius_km
                          for item in items),
            "coordinates": sum(not valid_coordinates(item.latitude, item.longitude) for item in items),
            "category_exclusions": sum(category_key(item.category) in pool.constraints.excluded_categories
                                       and category_key(item.category) not in INELIGIBLE_CATEGORIES for item in items),
            "recommendation_eligibility": sum(
                category_key(item.category) in INELIGIBLE_CATEGORIES or not item.name.strip()
                or not item.poi_id.strip() or item.poi_id.strip().lower().startswith("tm:") for item in items
            ),
        }

    candidates = [item for item, _ in pool.candidates]
    results = batch.results
    checks = violations(results)
    checks["candidate_limit"] = max(len(candidates) - candidate_budget, 0)
    checks["output_limit"] = max(len(results) - result_limit, 0)
    checks["result_not_in_pool"] = len({item.poi_id for item in results} - {item.poi_id for item in candidates})
    checks["duplicate_result_ids"] = len(results) - len({item.poi_id for item in results})
    invalid_results = sum(any(value for value in violations((item,)).values()) for item in results)
    requested = dict(batch.interest_coverage)
    return {
        "pool_sha256": digest("\n".join(item.poi_id for item in candidates).encode()).hexdigest(),
        "requested_method": batch.requested_method,
        "applied_method": batch.method,
        "effective_weights": batch.applied_weights.model_dump(),
        "personalization_available": batch.personalization_available,
        "interest_coverage": requested,
        "unsupported_interests": batch.unsupported_interests,
        "candidate_violations": violations(candidates),
        "constraint_violations": checks,
        "result_violation_rate": invalid_results / len(results) if results else 0,
        "ranking_ms": ranking_ms,
        "results": [
            {
                "poi_id": item.poi_id, "name": item.name, "category": item.category,
                "distance_km": item.distance_km, "interest_score": item.interest_score,
                "distance_score": item.distance_score, "final_score": item.final_score,
                "supporting_interests": [feature.interest for feature in item.feature_profile.features
                                         if feature.interest in requested],
            }
            for item in results
        ],
    }


def evidence_at_cutoffs(pipeline: dict, available: Counter, cutoffs: tuple[int, ...]) -> dict:
    pool = pipeline["interest_coverage"]
    return {
        str(k): {
            interest: {
                "available": available[interest], "retrieved": count, "returned": returned[interest],
                "evidence_recall": count / available[interest] if available[interest] else None,
                "diagnosis": (
                    "no_mapped_evidence_in_scope" if not available[interest] else
                    "omitted_by_retrieval" if not count else
                    "below_cutoff" if not returned[interest] else "returned"
                ),
            }
            for interest, count in pool.items()
        }
        for k in cutoffs
        for returned in [Counter(interest for item in pipeline["results"][:k] for interest in item["supporting_interests"])]
    }


def select_review(
    scenario: Scenario, pipelines: dict, pools: tuple[PreparedPool, PreparedPool],
    probes: dict[str, tuple[bool, float]],
) -> dict[str, dict]:
    candidates = {item.poi_id: (item, features) for pool in pools for item, features in pool.candidates}
    review: dict[str, dict] = {}

    def include(poi_id: str, reason: str, eligible: bool, distance: float) -> None:
        member = review.setdefault(poi_id, {"eligible": eligible, "distance_km": distance, "sources": []})
        member["sources"].append(reason)

    for method, data in pipelines.items():
        for item in data["results"]:
            include(item["poi_id"], method, True, item["distance_km"])
    for poi_id, (eligible, distance) in sorted(probes.items()):
        include(poi_id, scenario.review_probes[poi_id], eligible, distance)

    ordered = sorted(candidates, key=lambda poi_id: (digest(f"{scenario.id}\0{poi_id}".encode()).digest(), poi_id))
    requested = set(active_interests(resolve_preferences(scenario.global_interests, scenario.trip_interests)))
    for label, matches in (
        ("outside_top_with_requested_evidence", lambda profile: any(item.interest in requested for item in profile.features)),
        ("unmapped_or_uncertain", lambda profile: not profile.features or profile.conflicting_sources),
        ("deterministic_eligible_sample", lambda profile: True),
    ):
        for poi_id in ordered:
            item, profile = candidates[poi_id]
            if poi_id not in review and matches(profile):
                include(poi_id, label, True, item.distance_km)
                break
    return review


def comparison(left: dict, right: dict, cutoffs: tuple[int, ...]) -> dict:
    return {str(k): compare_lists(left["results"], right["results"], k) for k in cutoffs}


def summarize_behavior(scenarios: dict, cutoffs: tuple[int, ...]) -> dict:
    aggregate = {}
    for k in map(str, cutoffs):
        rows = {}
        for label in next(iter(scenarios.values()))["pipelines"]:
            pipelines = [scenario["pipelines"][label] for scenario in scenarios.values()]
            requested = [pipeline["evidence_at_k"][k] for pipeline in pipelines if pipeline["evidence_at_k"][k]]
            rows[label] = {
                "scenarios": len(pipelines),
                "scenarios_with_positive_interests": len(requested),
                "scenarios_with_pool_evidence": sum(any(item["retrieved"] for item in cohort.values()) for cohort in requested),
                "scenarios_with_returned_evidence": sum(any(item["returned"] for item in cohort.values()) for cohort in requested),
                "mean_requested_interest_coverage": (
                    mean(sum(item["returned"] > 0 for item in cohort.values()) / len(cohort) for cohort in requested)
                    if requested else None
                ),
                "scenarios_with_violations": sum(any(pipeline["constraint_violations"].values()) for pipeline in pipelines),
            }
        aggregate[k] = rows
    return aggregate


class Benchmark:
    def __init__(self, settings: Settings, scenario_path: Path) -> None:
        self.spec = BenchmarkSpec.model_validate_json(scenario_path.read_bytes())
        self.scenario_sha256 = sha256(scenario_path)
        db = TimedQueries()
        self.catalog = RecommendationCatalog(db, settings.pois_path)
        self.destinations = DestinationSearchService(db, settings.geonames_path)
        self.snapshot = snapshot(self.catalog, settings.geonames_path)

    def run(self, *, prepare_review: bool = False) -> tuple[dict, dict]:
        spec = self.spec
        sections = read_section_features(self.catalog.db, self.catalog.path, self.catalog.features_path)
        evidence = {}
        behavior, review_scenarios = {}, {}
        for scenario in spec.scenarios:
            destination = self.destinations.lookup(scenario.geonameid)
            if destination is None:
                raise ValueError(f"No usable GeoNames center for {scenario.id}.")
            constraints = scenario.constraints
            resolved = resolve_preferences(scenario.global_interests, scenario.trip_interests)
            interests = active_interests(resolved)
            if scenario.scope not in evidence:
                evidence[scenario.scope] = available_evidence(self.catalog, destination, constraints, sections)
            eligible, available = evidence[scenario.scope]
            balanced, balanced_stats = retrieve_pool(self.catalog, destination, constraints, spec.candidate_budget, interests)
            aware, aware_stats = retrieve_pool(self.catalog, destination, constraints, spec.candidate_budget, interests, aware=True)
            if eligible != balanced_stats["eligible"] or eligible != aware_stats["eligible"]:
                raise ValueError(f"Eligible rows differ between the two retrieval methods for {scenario.id}.")
            for interest in set(interests) & set(SECTION_ONLY_INTERESTS):
                if available[interest] != aware_stats["section_available"].get(interest, 0):
                    raise ValueError(f"Section evidence totals differ for {scenario.id}: {interest}.")
            pipelines = {
                f"balanced.{method}": pipeline_results(balanced, resolved, method, spec.cutoffs[-1], spec.candidate_budget)
                for method in RankingMethod
            }
            pipelines["aware.personalized"] = pipeline_results(
                aware, resolved, RankingMethod.PERSONALIZED, spec.cutoffs[-1], spec.candidate_budget,
            )
            for pipeline in pipelines.values():
                pipeline["evidence_at_k"] = evidence_at_cutoffs(pipeline, available, spec.cutoffs)
            base = pipelines["balanced.personalized"]
            aware_personalized = pipelines["aware.personalized"]
            detail = {
                "scenario_id": scenario.id, "destination": destination.model_dump(),
                "description": scenario.description, "radius_km": scenario.radius_km,
                "excluded_categories": sorted(balanced.constraints.excluded_categories),
                "resolved_interests": asdict(resolved)["interests"], "positive_interests": interests,
            }
            behavior[scenario.id] = detail | {
                "pools": {"balanced": balanced_stats, "aware": aware_stats},
                "pipelines": pipelines,
                "rank_only_overlap": {
                    "distance_vs_unweighted": comparison(pipelines["balanced.distance"], pipelines["balanced.unweighted"], spec.cutoffs),
                    "distance_vs_personalized": comparison(pipelines["balanced.distance"], base, spec.cutoffs),
                    "unweighted_vs_personalized": comparison(pipelines["balanced.unweighted"], base, spec.cutoffs),
                },
                "retrieval_only_overlap": comparison(base, aware_personalized, spec.cutoffs),
                "combined_overlap": comparison(pipelines["balanced.distance"], aware_personalized, spec.cutoffs),
            }
            if prepare_review:
                probes = review_probes(self.catalog, destination, constraints, scenario.review_probes)
                review_scenarios[scenario.id] = detail | {
                    "review": select_review(scenario, pipelines, (balanced, aware), probes),
                    "pipelines": {key: [item["poi_id"] for item in value["results"]] for key, value in pipelines.items()},
                    "pool_sha256": {key: value["pool_sha256"] for key, value in pipelines.items()},
                }
        header = {
            "manifest_version": MANIFEST_VERSION, "scenario_version": spec.version,
            "scenario_sha256": self.scenario_sha256, "snapshot": self.snapshot,
            "candidate_budget": spec.candidate_budget, "cutoffs": spec.cutoffs,
            "tracks": {"A": ["balanced.distance", "balanced.unweighted", "balanced.personalized"],
                       "B": ["balanced.distance", "balanced.unweighted", "balanced.personalized", "aware.personalized"]},
        }
        contrasts = []
        for left, right in spec.contrasts:
            a, b = behavior[left], behavior[right]
            contrasts.append({
                "scenarios": [left, right],
                "resolved_interests": [a["resolved_interests"], b["resolved_interests"]],
                "pipelines": {key: comparison(a["pipelines"][key], b["pipelines"][key], spec.cutoffs)
                              for key in a["pipelines"]},
            })
        return (
            header | {"scenarios": behavior, "profile_contrasts": contrasts, "aggregate": summarize_behavior(behavior, spec.cutoffs)},
            header | {"scenarios": review_scenarios},
        )

    def manifest(self, path: Path) -> dict:
        data = json.loads(path.read_text(encoding="utf-8"))
        if (data.get("manifest_version") != MANIFEST_VERSION or data.get("snapshot") != self.snapshot
                or data.get("scenario_sha256") != self.scenario_sha256):
            raise ValueError("Manifest snapshot or scenario definition differs from the active benchmark.")
        return data


def retrieval_comparison(report: dict) -> dict:
    results = {}
    aggregate = {}
    for scenario_id, scenario in report["scenarios"].items():
        views = {}
        for policy in ("balanced", "aware"):
            pipeline = scenario["pipelines"][f"{policy}.personalized"]
            counts = pipeline["evidence_at_k"][str(report["cutoffs"][-1])]
            for interest, coverage in counts.items():
                totals = aggregate.setdefault(interest, {}).setdefault(policy, Counter())
                totals["requested_scenarios"] += 1
                totals["available"] += coverage["available"]
                totals["retrieved"] += coverage["retrieved"]
                totals["returned"] += coverage["returned"]
                totals["scenarios_with_evidence"] += bool(coverage["available"])
                totals["scenarios_retrieved"] += bool(coverage["retrieved"])
                totals["scenarios_returned"] += bool(coverage["returned"])
            views[policy] = {
                **scenario["pools"][policy], "evidence": counts,
                "top_ids": [row["poi_id"] for row in pipeline["results"]],
            }
        results[scenario_id] = {"destination": scenario["destination"], "radius_km": scenario["radius_km"],
                                "top_k_overlap": scenario["retrieval_only_overlap"], "policies": views}
    for methods in aggregate.values():
        for totals in methods.values():
            totals["micro_evidence_recall"] = totals["retrieved"] / totals["available"] if totals["available"] else None
    return {"snapshot": report["snapshot"], "scenario_sha256": report["scenario_sha256"],
            "candidate_budget": report["candidate_budget"], "largest_k": report["cutoffs"][-1],
            "scenarios": results, "per_interest": aggregate}


def performance(benchmark: Benchmark) -> dict:
    cases = (
        ("rome-short", "3169070", 3, 250, Interest.HISTORY_CULTURE),
        ("rome-standard", "3169070", 8, 1000, Interest.HISTORY_CULTURE),
        ("rome-wide", "3169070", 25, 5000, Interest.HISTORY_CULTURE),
        ("bangkok-standard", "1609350", 8, 1000, Interest.MUSEUMS_ART),
        ("bangkok-wide", "1609350", 25, 1000, Interest.MUSEUMS_ART),
        ("paris-short", "2988507", 3, 250, Interest.MUSEUMS_ART),
        ("paris-wide", "2988507", 25, 5000, Interest.MUSEUMS_ART),
        ("rome-stress", "3169070", 50, 5000, Interest.HISTORY_CULTURE),
    )
    results = {}
    for label, geonameid, radius, limit, interest in cases:
        destination = benchmark.destinations.lookup(geonameid)
        if destination is None:
            raise ValueError(f"No usable performance destination: {geonameid}.")
        constraints = Constraints(radius_km=radius)
        preferences = resolve_preferences({interest: 5})
        durations = {"balanced": [], "aware": []}
        for repeat in range(5):
            for policy in ("balanced", "aware") if repeat % 2 == 0 else ("aware", "balanced"):
                pool, info = retrieve_pool(
                    benchmark.catalog, destination, constraints, limit, (interest,), aware=policy == "aware",
                )
                start = perf_counter()
                rank_candidates(pool, preferences, method=RankingMethod.PERSONALIZED, limit=10)
                ranking_ms = (perf_counter() - start) * 1000
                timing = info["timings_ms"]
                if repeat:
                    durations[policy].append(timing | {
                        "enrichment_and_preparation": timing["enrichment_queries"] + timing["adapter_overhead"]
                        + timing["feature_preparation"],
                        "ranking": ranking_ms, "total": timing["retrieve_and_prepare"] + ranking_ms,
                        "retrieved": info["retrieved"], "eligible": info["eligible"], "reserved": info["reserved"],
                    })
        results[label] = {
            "geonameid": geonameid, "destination": destination.name, "radius_km": radius,
            "candidate_budget": limit, "interest": interest, "stress_case": label == "rome-stress",
            "policies": {
                policy: {
                    "raw_samples": samples,
                    "median": {key: median(item[key] for item in samples) for key in samples[0]},
                    "min_total_ms": min(item["total"] for item in samples),
                    "max_total_ms": max(item["total"] for item in samples),
                }
                for policy, samples in durations.items()
            },
        }
    return {
        "snapshot": benchmark.snapshot, "warmups_per_policy": 1, "timed_repetitions_per_policy": 4,
        "environment": {
            "platform": platform.platform(), "python": platform.python_version(), "duckdb": duckdb.__version__,
            "logical_cpus": os.cpu_count(), "duckdb_threads": 2,
        },
        "cases": results,
    }


def _write_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n", encoding="utf-8")


def benchmark_command(action: str, directory: Path, scenario_path: Path) -> dict:
    if action not in {"prepare", "quality", "performance", "behavior", "retrieval"}:
        raise ValueError(f"Unknown benchmark action: {action}.")
    benchmark = Benchmark(Settings(), scenario_path)
    manifest_path = directory / MANIFEST_NAME
    annotation_path = directory / ANNOTATION_NAME
    output = directory / "results"
    if action == "prepare":
        if annotation_path.exists():
            benchmark.manifest(manifest_path)
        _, manifest = benchmark.run(prepare_review=True)
        ids = {poi_id for scenario in manifest["scenarios"].values() for poi_id in scenario["review"]}
        rows = annotation_rows(manifest, review_metadata(benchmark.catalog, ids))
        directory.mkdir(parents=True, exist_ok=True)
        created = write_annotation_template(annotation_path, rows)
        _write_json(manifest_path, manifest)
        return {"scenarios": len(manifest["scenarios"]), "unique_pois": len(ids), "annotation_pairs": len(rows),
                "annotation_created": created, "manifest": str(manifest_path), "annotations": str(annotation_path)}
    if action == "quality":
        manifest = benchmark.manifest(manifest_path)
        expected = {(scenario_id, poi_id) for scenario_id, scenario in manifest["scenarios"].items()
                    for poi_id in scenario["review"]}
        grades, _ = read_annotations(annotation_path, expected)
        result = evaluate_annotations(manifest, grades)
    elif action == "performance":
        result = performance(benchmark)
    else:
        result, _ = benchmark.run()
        if action == "retrieval":
            result = retrieval_comparison(result)
    path = output / f"{action}.json"
    _write_json(path, result)
    return {"output": str(path), **({"quality_status": result["status"], "judged_pairs": result["judged_review_pairs"]}
                                   if action == "quality" else {})}
