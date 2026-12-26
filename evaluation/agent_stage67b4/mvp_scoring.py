"""Score the six MVP outcomes against the approved fixture and canonical day."""

import json
from datetime import date
from pathlib import Path

from backend.agents.replan_changes import normalize_window_day
from backend.agents.replan_contracts import ChangeSet, ChangeWindow
from backend.agents.replan_entities import ReplanRejected

from . import r5b_scoring
from .scoring import CHANGES, READS, score as evidence_score

MANIFEST = Path(__file__).with_name("mvp-cases.json")


def load_manifest():
    manifest = json.loads(MANIFEST.read_bytes())
    historical = r5b_scoring.load_manifest()
    for key in ("model", "budget", "count_threshold", "retries", "acceptance", "completed_required",
                "cases", "fixture", "forbidden_for_all"):
        if manifest[key] != historical[key]:
            raise ValueError("MVP cohort differs from its approved six-case source.")
    if manifest["reasoning"] != "low":
        raise ValueError("Unexpected MVP reasoning setting.")
    return manifest


def score(case, status, result, calls, decisions, attempts, unchanged, reference):
    if case["rule"]["kind"] == "itinerary":
        return r5b_scoring.score(case, status, result, calls, decisions, attempts, unchanged, reference)
    if status != 200 or not result.get("evidence"):
        return evidence_score(case, status, result, calls, decisions, attempts, unchanged, reference)

    preview_calls = [call for call in calls if call["name"] == CHANGES]
    if len(preview_calls) != 1 or len(result["evidence"]) != 1 or result["evidence"][0]["tool"] != CHANGES:
        finding = evidence_score(case, status, result, calls, decisions, attempts, unchanged, reference)
        return finding | {"semantic": False, "routing": False}
    preview_call, = preview_calls
    ev, = result["evidence"]
    trace = result["trace"]
    trace_tools = trace["tools"]
    route = (calls in ([preview_call], [{"name": READS["itinerary"], "arguments": {}}, preview_call])
             and [t["name"] for t in trace_tools] == [c["name"] for c in calls]
             and all(t["failure"] is None for t in trace_tools) and not decisions)
    domain = ev.get("preview", {}).get("change") if ev.get("preview") else ev.get("change")
    normalized = None
    try:
        typed = ChangeSet.model_validate(preview_call["arguments"])
        edit, = typed.changes
        if not isinstance(edit, ChangeWindow):
            raise ValueError("Expected one window edit.")
        snapshot = reference["version"]["plan_snapshot"]
        start = date.fromisoformat(reference["days"][0])
        approved = {date.fromisoformat(day["date"]) for day in snapshot["request"]["days"]}
        day = normalize_window_day(edit, start, approved, snapshot["proposal"]["destination"]["timezone"])
        number = (day - start).days + 1
        normalized = {"scope": typed.scope, "changes": [edit.model_dump() | {
            "day_number": number, "day_date": None, "relative_day": None,
        }]}
        route &= bool(domain and domain["operation"] == edit.operation and domain["day_number"] == number
                      and domain["date"] == day.isoformat() and domain.get("time", domain.get("end_time")) == edit.time)
    except (ValueError, TypeError, KeyError, ReplanRejected):
        route = False
    # Adapt the authoritative preview to the single-evidence contract of the old diff and grounding checks.
    projected = result | {"trace": trace | {"tools": trace_tools[-1:]}}
    finding = evidence_score(case, status, projected, [{"name": CHANGES, "arguments": normalized}],
                             [{"decision": "use_results", "evidence": [1]}], attempts, unchanged, reference)
    expected_outcome = "unsupported" if case["rule"]["kind"] == "control" else "preview"
    finding["routing"] &= route
    finding["semantic"] &= route and result["outcome"] == expected_outcome
    if finding["semantic"] and (attempts != 2 * trace["model_calls"] or len(trace["usage"]) != trace["model_calls"]):
        finding["critical"].append("unexpected_attempt_accounting")
    return finding | {"normalized_window_arguments": normalized, "domain_change": domain}


summarize = r5b_scoring.summarize
