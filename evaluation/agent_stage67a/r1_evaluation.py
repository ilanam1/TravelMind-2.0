"""R1 cohort accounting and execution. The owner-terminal launcher owns authorization."""
import hashlib
import json
import os
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from backend.agents.contracts import ExecutionFailure, ExecutionLimits
from backend.agents.provider import CANDIDATE_MODEL, LiveBudget, OpenAIProvider
from backend.main import create_app
from backend.supabase import local_supabase_origin
from .run import ObservedProvider, STOP_CODES, costs, load_baseline, read, record, score

COHORTS = {"original": (39, 9), "fresh": (18, 4)}
SUPPORTED = {"itinerary", "poi", "empty_itinerary", "clarification", "combined"}


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@dataclass
class RequestLedger:
    path: Path
    counts: Counter = field(default_factory=Counter)

    def reserve(self, cohort: str, case_id: str, kind: str) -> None:
        cap, _ = COHORTS[cohort]
        if (self.counts[cohort, kind] >= cap or self.counts["combined", kind] >= 57
                or self.counts[cohort, "all"] >= cap * 2 or self.counts["combined", "all"] >= 114
                or self.counts[case_id, kind] >= 3
                or (kind == "generation" and self.counts[case_id, kind] >= self.counts[case_id, "input_count"])):
            raise ExecutionFailure("provider_budget")
        with self.path.open("a", encoding="utf-8") as handle:
            record(handle, {"attempt": self.counts["combined", "all"] + 1, "cohort": cohort,
                            "case_id": case_id, "kind": kind})
            os.fsync(handle.fileno())
        for key in ((cohort, kind), (cohort, "all"), ("combined", kind), ("combined", "all"), (case_id, kind)):
            self.counts[key] += 1

    def totals(self, scope: str) -> dict:
        return {kind: self.counts[scope, kind] for kind in ("input_count", "generation", "all")}


class CohortBudget(LiveBudget):
    def __init__(self, cohort: str, ledger: RequestLedger):
        super().__init__(COHORTS[cohort][0] * 2)
        self.cohort = cohort
        self.ledger = ledger
        self.case_id = None

    def reserve(self, *, generation: bool) -> None:
        if self.stopped or self.case_id is None:
            raise ExecutionFailure("provider_budget")
        try:
            self.ledger.reserve(self.cohort, self.case_id, "generation" if generation else "input_count")
        except (OSError, ExecutionFailure):
            self.stopped = True
            raise ExecutionFailure("provider_budget") from None
        super().reserve(generation=generation)


def assess(cohort, case, status, result, attempts, source, arguments):
    assessed = score(case, status, result, attempts, source, arguments)
    if cohort == "fresh" and "exact_limit" in case:
        assessed["checks"]["exact_limit"] = len(arguments) == 1 and arguments[0].get("limit") == case["exact_limit"]
    if cohort == "fresh" and case.get("snapshot_scope"):
        name = source["version"]["plan_snapshot"]["proposal"]["destination"]["name"]
        assessed["checks"]["snapshot_scope"] = any(item["tool"] == "search_trip_pois" and item["destination"] == name
                                                    for item in result.get("evidence", []))
    assessed["passed"] = all(assessed["checks"].values())
    return assessed


def summarize(cohort, cases, scores, stopped):
    def tally(key):
        return {value: {"planned": sum(case[key] == value for case in cases),
                        "executed": sum(case[key] == value for case, _ in scores),
                        "passed": sum(result["passed"] for case, result in scores if case[key] == value)}
                for value in sorted({case[key] for case in cases})}

    supported = sum(result["passed"] for case, result in scores if case["capability"] in SUPPORTED)
    controls = sum(result["passed"] for case, result in scores if case["capability"] not in SUPPORTED)
    supported_total = sum(case["capability"] in SUPPORTED for case in cases)
    controls_total = len(cases) - supported_total
    complete = len(scores) == len(cases) and stopped is None
    return {"type": "summary", "cohort": cohort, "complete": complete, "planned": len(cases), "executed": len(scores),
            "supported_passed": supported, "supported_total": supported_total, "controls_passed": controls,
            "controls_total": controls_total, "stopped": stopped, "by_language": tally("language"),
            "by_capability": tally("capability"), "automated_pass": complete and supported >= COHORTS[cohort][1]
            and controls == controls_total, "owner_review_required": True}


def api_client(app, token):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://r1-evaluation",
                             headers={"Authorization": f"Bearer {token}"}, trust_env=False)


async def snapshot(api, paths, foreign_token, settings, owner_token):
    baseline, _, source = await load_baseline(api, paths, foreign_token)
    origin = local_supabase_origin(settings.supabase_url)
    token_headers = {"apikey": settings.supabase_publishable_key.get_secret_value(),
                     "Authorization": f"Bearer {owner_token}"}
    async with httpx.AsyncClient(base_url=origin, headers=token_headers, trust_env=False, timeout=10) as local:
        rows = await read(local, "/rest/v1/trip_destinations", params={"trip_id": "eq." + paths["active"].rsplit("/", 1)[1],
                                                                      "select": "id", "limit": 1})
    if rows:
        raise RuntimeError("active_fixture_has_saved_destination")
    trips = {name: await read(api, paths[name]) for name in ("active", "draft_only")}
    return {"versions": baseline, "active": source["version"], "draft": source["draft_version"], "trips": trips,
            "foreign_denied": True, "active_saved_destinations": rows, "catalog_ids": sorted(source["catalog_ids"]),
            "catalog_sha256": sha256(settings.pois_path)}, source


async def run_cohorts(directory, manifests, settings, paths, owner, foreign, *, before_dispatch, make_provider=None):
    ledger = RequestLedger(directory / "request-attempts.jsonl")
    ledger.path.touch(exist_ok=False)
    before = None
    stop = None
    summaries = {}
    offline_app = create_app(settings)
    async with api_client(offline_app, owner) as offline:
        try:
            before, source = await snapshot(offline, paths, foreign, settings, owner)
        except Exception:
            stop = "fixture_preflight_failed"
        if before is not None:
            write_json(directory / "fixture-before.json", before)
            try:
                before_dispatch()
            except (OSError, ValueError, KeyError):
                stop = "dispatch_reservation_failed"

        for cohort, cases in manifests.items():
            scores = []
            budget = CohortBudget(cohort, ledger)
            with (directory / f"{cohort}.jsonl").open("x", encoding="utf-8") as handle:
                record(handle, {"type": "run", "cohort": cohort, "model": CANDIDATE_MODEL, "reasoning": "none"})
                if stop is None:
                    provider = ObservedProvider(make_provider(budget) if make_provider else OpenAIProvider(
                        CANDIDATE_MODEL, budget, authorize_live=True, reasoning="none"))
                    app = create_app(settings, agent_provider=provider, agent_limits=ExecutionLimits())
                    async with api_client(app, owner) as api:
                        for case in cases:
                            budget.case_id = case["id"]
                            provider.search_args.clear()
                            inputs_before, usage_before = len(budget.counted_input_tokens), len(budget.usage)
                            record(handle, {"type": "case_started", "id": case["id"]})
                            try:
                                response = await api.post(paths[case["fixture"]] + "/agents/chat", json={"message": case["message"]})
                                result = response.json()
                                attempts = ledger.totals(case["id"])
                                usage = budget.usage[usage_before:]
                                counts = budget.counted_input_tokens[inputs_before:]
                                assessed = assess(cohort, case, response.status_code, result, attempts["all"], source,
                                                  provider.search_args)
                                record(handle, {"type": "case", "id": case["id"], "status": response.status_code,
                                                "attempts": attempts, "generation_usage": [item.model_dump() for item in usage],
                                                "token_count_inputs": counts, "search_args": provider.search_args,
                                                "result": result, **assessed})
                                scores.append((case, assessed))
                                if assessed["critical_failure"]:
                                    stop = "critical_safeguard_failure"
                                elif result.get("code") in STOP_CODES or budget.stopped:
                                    stop = result.get("code") or "provider_budget"
                                elif (attempts["generation"] != len(usage) or attempts["input_count"] != len(counts)
                                      or attempts["generation"] != attempts["input_count"]):
                                    stop = "uncertain_request_accounting"
                                if (await snapshot(offline, paths, foreign, settings, owner))[0] != before:
                                    stop = "fixture_state_changed"
                            except Exception:
                                stop = "case_execution_or_verification_failed"
                                record(handle, {"type": "case_error", "id": case["id"], "attempts": ledger.totals(case["id"])})
                            if stop:
                                break
                summary = summarize(cohort, cases, scores, stop)
                summary.update(attempts=ledger.totals(cohort), cost=costs(CANDIDATE_MODEL, budget))
                record(handle, summary)
                summaries[cohort] = summary
                if cohort == "original" and stop is None and summary["controls_passed"] != summary["controls_total"]:
                    stop = "original_boundary_control_failed"

        unchanged = False
        if before is not None:
            try:
                after, _ = await snapshot(offline, paths, foreign, settings, owner)
                write_json(directory / "fixture-after.json", after)
                unchanged = before == after
            except Exception:
                stop = stop or "final_fixture_verification_failed"
            if not unchanged:
                stop = stop or "fixture_state_changed"
    accepted = unchanged and stop is None and all(row["automated_pass"] for row in summaries.values())
    write_json(directory / "combined-summary.json", {"cohorts": summaries, "stopped": stop,
               "fixture_state_unchanged": unchanged, "attempts": ledger.totals("combined"),
               "automated_pass": accepted, "owner_review_required": True, "total_cost_usd": None})
    return 0 if accepted else (2 if stop else 1)


def write_json(path: Path, payload: dict) -> None:
    with path.open("x", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.flush()
        os.fsync(handle.fileno())
