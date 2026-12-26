import csv
import json
from dataclasses import replace
from math import log2

import duckdb
import pytest
from pydantic import ValidationError

from backend.config import Settings
from backend.db import DuckDBQueryService
from backend.recommendations.benchmark import ROOT, Benchmark, BenchmarkSpec, evidence_at_cutoffs
from backend.recommendations.benchmark_catalog import review_metadata, sha256
from backend.recommendations.catalog import RecommendationCatalog
from backend.recommendations.benchmark_metrics import judged_metrics, summarize_quality
from backend.recommendations.benchmark_review import (
    REVIEW_COLUMNS, annotation_rows, evaluate_annotations, read_annotations, write_annotation_template,
)


def test_review_metadata_normalizes_whitespace_without_changing_text(tmp_path):
    path = tmp_path / "catalog.parquet"
    phrases = {
        "a": (" \tCome see  amazing fossils of dinosaurs.\r\n", "Come see amazing fossils of dinosaurs."),
        "b": ("Honolulu's beautiful beaches and attractions.\n Sassy Swiss",
              "Honolulu's beautiful beaches and attractions. Sassy Swiss"),
        "c": ("São Paulo\t東京  القدس", "São Paulo 東京 القدس"),
        "d": ("", ""),
        "e": (None, ""),
        "f": ("  " + "é" * 598 + "\tsss", "é" * 598 + " s"),
        "g": ("\t =SUM(1,2)  ", "=SUM(1,2)"),
    }
    with duckdb.connect() as db:
        db.execute("""CREATE TABLE fixture (
            poi_id VARCHAR, name VARCHAR, travel_category VARCHAR, source_type VARCHAR,
            listing_type VARCHAR, description VARCHAR
        )""")
        db.executemany("INSERT INTO fixture VALUES (?, 'Café 東京', 'sightseeing', 'wikivoyage_only', 'see', ?)",
                       [(key, original) for key, (original, _) in phrases.items()])
        db.table("fixture").write_parquet(str(path))

    metadata = review_metadata(RecommendationCatalog(DuckDBQueryService(), path), set(phrases))
    assert {key: row["source_description"] for key, row in metadata.items()} == {
        key: expected for key, (_, expected) in phrases.items()
    }
    manifest = {"scenarios": {"case": {"destination": {"name": "São Paulo"}, "description": "City sights",
                                      "review": {"g": {"distance_km": 1}}}}}
    row, = annotation_rows(manifest, metadata)
    assert row["poi_name"] == "Café 東京"
    assert row["source_description"] == "'=SUM(1,2)"


def test_independently_graded_perfect_and_reversed_order():
    grades = {"archive": 3, "museum": 2, "park": 0}
    perfect = judged_metrics(["archive", "museum", "park"], grades, 3)
    reversed_order = judged_metrics(["park", "museum", "archive"], grades, 3)
    assert perfect["precision_at_k"] == reversed_order["precision_at_k"] == pytest.approx(2 / 3)
    assert perfect["ndcg_at_k"] == 1
    assert reversed_order["ndcg_at_k"] == pytest.approx((3 / log2(3) + 7 / 2) / (7 + 3 / log2(3)))
    assert perfect["judged_pool_recall_at_k"] == reversed_order["judged_pool_recall_at_k"] == 1


def test_mixed_relevance_threshold_short_list_and_explicit_recall_pool():
    grades = {"weak": 1, "relevant": 2, "omitted": 3, "unrelated": 0}
    result = judged_metrics(["weak", "relevant"], grades, 5)
    assert result["returned_at_k"] == 2
    assert result["precision_at_k"] == 1 / 5
    assert result["judged_pool_recall_at_k"] == 1 / 2
    assert result["ndcg_at_k"] == pytest.approx((1 + 3 / log2(3)) / (7 + 3 / log2(3) + 1 / 2))


@pytest.mark.parametrize("ids", [[], ["known"]])
def test_no_relevant_and_empty_results_have_safe_denominators(ids):
    result = judged_metrics(ids, {"known": 0}, 5)
    assert result["precision_at_k"] == result["ndcg_at_k"] == 0
    assert result["judged_pool_recall_at_k"] is None


def test_missing_top_judgments_suppress_metrics_and_missing_pool_judgments_suppress_ndcg():
    grades = {"relevant": 2, "unknown": None, "blank": None}
    missing = judged_metrics(["relevant", "unknown"], grades, 2)
    assert missing["judged_results"] == missing["unjudged_results"] == 1
    assert missing["precision_at_k"] is None and missing["ndcg_at_k"] is None
    assert missing["judged_pool_recall_at_k"] is None
    partial = judged_metrics(["relevant"], grades, 1)
    assert partial["precision_at_k"] == partial["judged_pool_recall_at_k"] == 1
    assert partial["ndcg_at_k"] is None and not partial["judged_pool_complete"]
    assert judged_metrics([], {}, 5)["precision_at_k"] is None


@pytest.mark.parametrize(("ids", "grades", "k"), [
    (["a", "a"], {"a": 3}, 1), (["not-in-review"], {}, 5), (["a"], {"a": 4}, 1),
    (["a"], {"a": True}, 1), (["a"], {"a": 2}, True),
])
def test_invalid_metric_inputs_fail_instead_of_biasing_the_score(ids, grades, k):
    with pytest.raises(ValueError):
        judged_metrics(ids, grades, k)


def synthetic_manifest():
    return {
        "snapshot": {"catalog_sha256": "synthetic"}, "scenario_sha256": "synthetic", "cutoffs": [1, 2],
        "scenarios": {
            "museum-visit": {
                "description": "A visitor seeking an art collection.", "destination": {"name": "München"},
                "positive_interests": ["museums_art"],
                "review": {
                    "venue-c": {"eligible": False, "distance_km": 0.21},
                    "venue-b": {"eligible": True, "distance_km": 1.23},
                    "venue-a": {"eligible": True, "distance_km": 3.45},
                },
                "pipelines": {"aware.personalized": ["venue-b", "venue-a"],
                              "balanced.distance": ["venue-a", "venue-b"]},
            },
        },
    }


def test_quality_can_show_a_personalized_loss_on_independent_synthetic_judgments():
    manifest = synthetic_manifest()
    blank = evaluate_annotations(manifest, {})
    assert blank["status"] == "NOT EVALUATED" and blank["review_pairs"] == 3
    partial = evaluate_annotations(manifest, {("museum-visit", "venue-a"): 3})
    assert partial["status"] == "PARTIALLY EVALUATED"
    full = evaluate_annotations(manifest, {
        ("museum-visit", "venue-a"): 3, ("museum-visit", "venue-b"): 1, ("museum-visit", "venue-c"): 0,
    })
    assert full["status"] == "EVALUATED" and full["context_only_pairs"] == 1
    baseline = full["macro"]["all"]["balanced.distance"]["1"]
    personalized = full["macro"]["museums_art"]["aware.personalized"]["1"]
    assert baseline["precision_at_k"] == {"mean": 1, "valid_scenarios": 1}
    assert personalized["precision_at_k"] == {"mean": 0, "valid_scenarios": 1}
    assert personalized["ndcg_at_k"]["mean"] == pytest.approx(1 / 7)
    assert full["macro"] == summarize_quality(list(reversed(full["per_scenario_pipeline_k"])))


def test_scenario_inventory_and_invalid_duplicate_or_mismatched_contrast():
    spec = BenchmarkSpec.model_validate_json((ROOT / "scenarios.json").read_bytes())
    assert len(spec.scenarios) == 18
    assert {scenario.geonameid for scenario in spec.scenarios} == {"3169070", "1609350", "2988507", "5856195", "5416005"}
    assert {interest for case in spec.scenarios for interest in case.global_interests} == {
        "nature", "beaches", "history_culture", "museums_art", "food", "nightlife", "adventure", "shopping",
    }
    data = spec.model_dump()
    invalid_sets = [
        data | {"scenarios": [data["scenarios"][0], data["scenarios"][0]]},
        data | {"contrasts": [("rome-history", "paris-shopping")]},
        data | {"cutoffs": [10, 5]},
        data | {"cutoffs": ["5", 10]},
        data | {"scenarios": [data["scenarios"][0] | {"trip_interests": {"food": True}}]},
        data | {"scenarios": [data["scenarios"][0] | {"global_interests": {"unknown": 1}}]},
        data | {"scenarios": [data["scenarios"][0] | {"excluded_categories": ["invalid"]}]},
        data | {"scenarios": [data["scenarios"][0] | {"radius_km": 201}]},
    ]
    for invalid in invalid_sets:
        with pytest.raises(ValidationError):
            BenchmarkSpec.model_validate(invalid)


def test_blind_unicode_annotations_preserve_labels_notes_and_bytes(tmp_path):
    file = tmp_path / "review.csv"
    metadata = {key: {"poi_name": "Café musée", "source_description": '=text, with "quotes"'}
                for key in ("venue-a", "venue-b", "venue-c")}
    rows = annotation_rows(synthetic_manifest(), metadata)
    assert [row["poi_id"] for row in rows] == ["venue-a", "venue-b", "venue-c"]
    assert tuple(rows[0]) == REVIEW_COLUMNS
    assert rows[0]["source_description"].startswith("'=")
    assert write_annotation_template(file, rows)
    assert file.read_bytes().startswith(b"\xef\xbb\xbf")
    expected = {(row["scenario_id"], row["poi_id"]) for row in rows}
    assert set(read_annotations(file, expected)[0].values()) == {None}
    edited = [row.copy() for row in rows]
    edited[0].update(relevance_grade="3", reviewer_notes="Évaluation indépendante")
    edited[1]["relevance_grade"] = "UNKNOWN"
    with file.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=REVIEW_COLUMNS)
        writer.writeheader()
        writer.writerows(reversed(edited))
    before = file.read_bytes()
    assert not write_annotation_template(file, rows)
    assert file.read_bytes() == before
    grades, read = read_annotations(file, expected)
    assert grades["museum-visit", "venue-a"] == 3 and grades["museum-visit", "venue-b"] is None
    assert read[-1]["reviewer_notes"] == "Évaluation indépendante"
    with pytest.raises(ValueError, match="Existing review rows differ"):
        write_annotation_template(file, rows[:-1] + [rows[-1] | {"poi_name": "Different"}])
    assert file.read_bytes() == before


@pytest.mark.parametrize(("kind", "error"), [
    ("duplicate", "duplicate annotation"), ("unknown", "Unknown or duplicate"), ("grade", "must be 0"),
])
def test_annotation_rejects_duplicate_unknown_and_invalid_labels(tmp_path, kind, error):
    file = tmp_path / "review.csv"
    row = dict.fromkeys(REVIEW_COLUMNS, "") | {"scenario_id": "toy", "poi_id": "a"}
    other = {"duplicate": row, "unknown": row | {"poi_id": "different"},
             "grade": row | {"poi_id": "b", "relevance_grade": "2.0"}}[kind]
    with file.open("x", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=REVIEW_COLUMNS)
        writer.writeheader()
        writer.writerows([row, other])
    with pytest.raises(ValueError, match=error):
        read_annotations(file, {("toy", "a"), ("toy", "b")})


def test_evidence_diagnostics_distinguish_absent_omitted_and_below_cutoff():
    pipeline = {
        "interest_coverage": {"beaches": 0, "history_culture": 0, "food": 2, "nature": 1},
        "results": [{"supporting_interests": ["nature"]}, {"supporting_interests": ["food"]}],
    }
    counts = evidence_at_cutoffs(pipeline, {"beaches": 0, "history_culture": 8, "food": 3, "nature": 4}, (1, 2))
    assert counts["1"]["beaches"]["diagnosis"] == "no_mapped_evidence_in_scope"
    assert counts["1"]["beaches"]["evidence_recall"] is None
    assert counts["1"]["history_culture"]["diagnosis"] == "omitted_by_retrieval"
    assert counts["1"]["food"]["diagnosis"] == "below_cutoff"
    assert counts["2"]["food"]["diagnosis"] == "returned"
    assert counts["1"]["nature"]["evidence_recall"] == 0.25


def test_real_benchmark_pool_equivalence_determinism_and_read_only_execution(tmp_path, monkeypatch):
    settings = replace(Settings(), poi_registry_path=tmp_path / "registry.duckdb")
    scenario_file = tmp_path / "scenarios.json"
    original = json.loads((ROOT / "scenarios.json").read_text(encoding="utf-8"))
    original["scenarios"] = [next(row for row in original["scenarios"] if row["id"] == "rome-history")]
    original["contrasts"] = []
    scenario_file.write_text(json.dumps(original), encoding="utf-8")
    inputs = (settings.geonames_path, settings.pois_path, settings.pois_path.with_name("poi_interest_features_v2.parquet"))
    before = tuple(sha256(path) for path in inputs)

    def offline_only(*args, **kwargs):
        pytest.fail("The offline benchmark attempted a network request or a POI reservation.")

    monkeypatch.setattr("httpx.Client.request", offline_only)
    monkeypatch.setattr("httpx.AsyncClient.request", offline_only)
    monkeypatch.setattr("backend.poi_registry.POIIdentityRegistry.reserve", offline_only)
    benchmark = Benchmark(settings, scenario_file)
    out, manifest = benchmark.run(prepare_review=True)
    assert manifest == benchmark.run(prepare_review=True)[1]
    values = out["scenarios"]["rome-history"]["pipelines"]
    track_a = out["tracks"]["A"]
    assert len({values[key]["pool_sha256"] for key in track_a}) == 1
    balanced = values["balanced.personalized"]
    aware = values["aware.personalized"]
    assert balanced["pool_sha256"] != aware["pool_sha256"]
    assert balanced["unsupported_interests"] == ("history_culture",)
    assert aware["interest_coverage"] == {"history_culture": 8}
    assert aware["results"][0]["poi_id"] == "wv:wv_0231741"
    assert aware["evidence_at_k"]["5"]["history_culture"]["evidence_recall"] == 1
    assert not any(value for pipeline in values.values() for value in pipeline["constraint_violations"].values())
    assert tuple(sha256(path) for path in inputs) == before
    assert sorted(path.name for path in tmp_path.iterdir()) == ["scenarios.json"]

    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(manifest | {"scenario_sha256": "different"}), encoding="utf-8")
    with pytest.raises(ValueError, match="Manifest snapshot or scenario"):
        benchmark.manifest(manifest_path)


def test_benchmark_refuses_missing_enrichment(fixture_settings):
    with pytest.raises(ValueError, match="requires compatible enrichment"):
        Benchmark(fixture_settings, ROOT / "scenarios.json")
