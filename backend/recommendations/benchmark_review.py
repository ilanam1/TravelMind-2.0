import csv
from collections.abc import Mapping
from pathlib import Path

from .benchmark_metrics import QUALITY_METRICS, judged_metrics, summarize_quality

REVIEW_COLUMNS = (
    "scenario_id", "destination_name", "user_profile_description", "poi_id", "poi_name",
    "source_category", "source_type", "listing_type", "distance_km", "source_description",
    "relevance_grade", "reviewer_notes",
)
METADATA_COLUMNS = REVIEW_COLUMNS[:-2]


def _spreadsheet_text(value: str) -> str:
    if value.lstrip().startswith(("=", "+", "-", "@")) or value.startswith(("\t", "\r", "\n")):
        return "'" + value
    return value


def annotation_rows(manifest: dict, metadata: dict[str, dict]) -> list[dict]:
    rows = []
    for scenario_id, scenario in sorted(manifest["scenarios"].items()):
        for poi_id, member in sorted(scenario["review"].items()):
            row = metadata[poi_id] | {
                "scenario_id": scenario_id,
                "poi_id": poi_id,
                "destination_name": scenario["destination"]["name"],
                "user_profile_description": scenario["description"],
                "distance_km": f"{member['distance_km']:.3f}",
            }
            rows.append({key: _spreadsheet_text(str(row.get(key) or "")) for key in REVIEW_COLUMNS})
    return rows


def read_annotations(path: Path, expected: set[tuple[str, str]]) -> tuple[dict, list[dict]]:
    grades = {}
    rows = []
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        if (not reader.fieldnames or len(reader.fieldnames) != len(REVIEW_COLUMNS)
                or set(reader.fieldnames) != set(REVIEW_COLUMNS)):
            raise ValueError("Annotation CSV columns do not match the review template.")
        for row in reader:
            if None in row or None in row.values():
                raise ValueError(f"Annotation CSV row {reader.line_num} does not match the header.")
            key = (row["scenario_id"], row["poi_id"])
            if key not in expected or key in grades:
                raise ValueError(f"Unknown or duplicate annotation pair: {key}.")
            grade = row["relevance_grade"].strip().lower()
            if grade not in {"", "unknown", "0", "1", "2", "3"}:
                raise ValueError(f"Annotation for {key} must be 0, 1, 2, 3, blank, or unknown.")
            grades[key] = int(grade) if grade in {"0", "1", "2", "3"} else None
            rows.append(row)
    return grades, rows


def write_annotation_template(path: Path, rows: list[dict]) -> bool:
    """Create a blind template or verify an existing file without rewriting any bytes."""
    expected = {(row["scenario_id"], row["poi_id"]): row for row in rows}
    try:
        stream = path.open("x", encoding="utf-8-sig", newline="")
    except FileExistsError:
        _, existing = read_annotations(path, set(expected))
        if len(existing) != len(expected) or any(
            any(row[key] != expected[row["scenario_id"], row["poi_id"]][key] for key in METADATA_COLUMNS)
            for row in existing
        ):
            raise ValueError("Existing review rows differ. Use a separate benchmark directory to keep manual grades.")
        return False
    with stream:
        writer = csv.DictWriter(stream, fieldnames=REVIEW_COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
    return True


def evaluate_annotations(manifest: dict, annotations: Mapping[tuple[str, str], int | None]) -> dict:
    rows = []
    context_only = judged_total = total = 0
    for scenario_id, scenario in sorted(manifest["scenarios"].items()):
        review = scenario["review"]
        context_only += sum(not member["eligible"] for member in review.values())
        total += len(review)
        judged_total += sum(annotations.get((scenario_id, poi_id)) is not None for poi_id in review)
        grades = {poi_id: annotations.get((scenario_id, poi_id)) for poi_id, member in review.items()
                  if member["eligible"]}
        for pipeline, ids in scenario["pipelines"].items():
            for k in manifest["cutoffs"]:
                rows.append({
                    "scenario_id": scenario_id, "interests": scenario["positive_interests"],
                    "pipeline": pipeline, "k": k, **judged_metrics(ids, grades, k),
                })
    scored = any(row[metric] is not None for row in rows for metric in QUALITY_METRICS)
    complete = bool(rows) and all(row["judged_pool_complete"] and not row["unjudged_results"] for row in rows)
    return {
        "status": "EVALUATED" if complete else "PARTIALLY EVALUATED" if scored else "NOT EVALUATED",
        "snapshot": manifest["snapshot"], "scenario_sha256": manifest["scenario_sha256"],
        "review_pairs": total, "judged_review_pairs": judged_total, "context_only_pairs": context_only,
        "per_scenario_pipeline_k": rows, "macro": summarize_quality(rows),
    }
