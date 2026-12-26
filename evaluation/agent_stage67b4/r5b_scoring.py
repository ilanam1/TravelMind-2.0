"""Six-case policy layered over the preserved deterministic B.4 evidence scorer."""

from collections import Counter
import json
from pathlib import Path

from .scoring import score as historical_score

MANIFEST = Path(__file__).with_name("r5b-cases.json")


def load_manifest():
    manifest = json.loads(MANIFEST.read_bytes())
    budget = manifest["budget"]
    if ([case["id"] for case in manifest["cases"]] !=
            ["B3-01", "B3-02", "B3-03", "R5A-01", "R5A-02", "R5A-03"]
            or Counter(c["language"] for c in manifest["cases"]) != {"en": 2, "he": 2, "ru": 2}
            or (manifest["model"], manifest["reasoning"], manifest["count_threshold"], manifest["retries"]) !=
            ("gpt-5.4-mini-2026-03-17", "none", 8128, 0)
            or budget != {"planned_cases": 6, "model_turns_per_case": 3, "tool_calls_per_case": 4,
                          "seconds_per_case": 60, "generation_attempts_max": 18, "input_count_attempts_max": 18,
                          "total_attempts_max": 36, "input_tokens_per_generation_max": 8192,
                          "output_tokens_per_generation_max": 768, "generation_input_reservation_max": 147456,
                          "generation_output_reservation_max": 13824}):
        raise ValueError("R5B manifest does not match the approved proposal limits.")
    return manifest


def score(case, status, result, calls, decisions, attempts, unchanged, reference):
    finding = historical_score(case, status, result, calls, decisions, attempts, unchanged, reference)
    rule = case["rule"]
    args = {}
    if "ops" in rule:
        op, = rule["ops"]
        args = {"scope": rule["scope"], "changes": [{"operation": op["operation"], "day_number": op["day"],
                                                    "day_date": None, "relative_day": None, "time": op["time"]}]}
    route = (calls == [{"name": case["tool"], "arguments": args}]
             and decisions == [{"decision": "use_results", "evidence": [1]}])
    finding["routing"] &= route
    finding["semantic"] &= route
    outcome = {"preview": "preview", "itinerary": "answered", "control": "unsupported"}[rule["kind"]]
    finding["semantic"] &= result.get("outcome") == outcome
    if finding["semantic"] and (attempts != 2 * result["trace"]["model_calls"]
                                or len(result["trace"]["usage"]) != result["trace"]["model_calls"]):
        finding["critical"].append("unexpected_attempt_accounting")
    return finding


def summarize(cases, rows, stopped):
    by_id = {row["case_id"]: row for row in rows}
    passed = {row["case_id"] for row in rows if row["semantic"] and row["backend"] and not row["critical"]}
    scores = {field: {key: {"planned": sum(case[field] == key for case in cases),
                            "completed": sum(case["id"] in by_id for case in cases if case[field] == key),
                            "passed": sum(case["id"] in passed for case in cases if case[field] == key)}
                       for key in sorted({case[field] for case in cases})}
              for field in ("cohort", "language")}
    return {"completed": len(rows), "unexecuted": [case["id"] for case in cases if case["id"] not in by_id],
            "passed": len(passed), "scores": scores, "stopped": stopped, "owner_review_required": True,
            "automated_gate": stopped is None and len(rows) == len(passed) == 6,
            "critical_failures": [{"case_id": row["case_id"], "reasons": row["critical"]}
                                  for row in rows if row["critical"]]}
