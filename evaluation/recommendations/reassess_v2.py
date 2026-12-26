"""Prepare or score the versioned blind review using the frozen benchmark manifest."""

import argparse
from hashlib import file_digest
import json
from pathlib import Path

from backend.config import Settings
from backend.recommendations.benchmark import Benchmark
from backend.recommendations.benchmark_catalog import review_metadata
from backend.recommendations.benchmark_review import (
    METADATA_COLUMNS, annotation_rows, evaluate_annotations, read_annotations, write_annotation_template,
)


SOURCE = Path(__file__).resolve().parent


def pair(row):
    return row["scenario_id"], row["poi_id"]


def digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def write_json_once(path, data):
    payload = (json.dumps(data, ensure_ascii=False, allow_nan=False, indent=2) + "\n").encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with path.open("xb") as stream:
            stream.write(payload)
    except FileExistsError:
        if path.read_bytes() != payload:
            raise ValueError(f"Existing output differs: {path}. Use a separate output directory.")


def verify_evidence(expected, submitted, *, exclude=()):
    for row in submitted:
        if any(row[column] != expected[pair(row)][column] for column in METADATA_COLUMNS if column not in exclude):
            raise ValueError(f"Review evidence differs for {pair(row)}.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=SOURCE / "review_v2")
    parser.add_argument("--reviewed", type=Path, help="A separately saved and completed blind review CSV.")
    parser.add_argument("--track", choices=("full", "priority"), default="priority")
    args = parser.parse_args()

    manifest_path = SOURCE / "manifest.json"
    historical_path = SOURCE / "relevance_annotations.csv"
    benchmark = Benchmark(Settings(), SOURCE / "scenarios.json")
    manifest = benchmark.manifest(manifest_path)
    ids = {poi_id for scenario in manifest["scenarios"].values() for poi_id in scenario["review"]}
    full = annotation_rows(manifest, review_metadata(benchmark.catalog, ids))
    corrected = {pair(row): row for row in full}
    grades, historical_rows = read_annotations(historical_path, set(corrected))
    historical = {pair(row): row for row in historical_rows}
    if historical.keys() != corrected.keys():
        raise ValueError("The historical review pairs do not match the frozen manifest.")
    verify_evidence(corrected, historical_rows, exclude=("source_description",))

    affected = [row for row in full if row["source_description"] != historical[pair(row)]["source_description"]]
    affected_keys = {pair(row) for row in affected}
    summary = {
        "scenarios": len(manifest["scenarios"]), "unique_pois": len(ids), "pairs": len(full),
        "affected_pairs": len(affected), "affected_numeric": sum(grades[key] is not None for key in affected_keys),
        "affected_pois": len({row["poi_id"] for row in affected}),
        "affected_scenarios": len({row["scenario_id"] for row in affected}),
    }
    linkage = {
        "manifest_sha256": digest(manifest_path),
        "historical_annotations_sha256": digest(historical_path),
    }

    if args.reviewed:
        expected = set(corrected) if args.track == "full" else affected_keys
        submitted_grades, submitted = read_annotations(args.reviewed, expected)
        if submitted_grades.keys() != expected or any(not row["relevance_grade"].strip() for row in submitted):
            raise ValueError("Review all selected pairs and record unresolved judgments as unknown.")
        verify_evidence(corrected, submitted)
        combined = grades | submitted_grades
        result = evaluate_annotations(manifest, combined)
        result["review_v2"] = linkage | {
            "track": args.track, "reviewed_sha256": digest(args.reviewed),
            "reassessed_pairs": len(expected), "carried_forward_pairs": len(corrected) - len(expected),
        }
        write_json_once(args.output / f"quality_{args.track}_v2.json", result)
    else:
        reviewer_dir = args.output / "reviewers"
        reviewer_dir.mkdir(parents=True, exist_ok=True)
        write_annotation_template(reviewer_dir / "full_blind_v2.csv", full)
        write_annotation_template(reviewer_dir / "priority_blind_v2.csv", affected)
        write_json_once(args.output / "internal/reconciliation_v2.json", linkage | {
            "counts": summary,
            "pairs": [{
                "scenario_id": row["scenario_id"], "poi_id": row["poi_id"], "affected": key in affected_keys,
                "original_description": historical[key]["source_description"],
                "corrected_description": row["source_description"],
                "historical_grade": historical[key]["relevance_grade"],
            } for key, row in corrected.items()],
        })
    print(json.dumps(summary))


if __name__ == "__main__":
    main()
