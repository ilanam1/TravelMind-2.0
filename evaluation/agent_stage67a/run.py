"""Gated, sequential local-fixture evaluation through the authenticated agent API."""
import argparse
import asyncio
import json
import os
from collections import Counter
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from uuid import UUID

import httpx

from backend.agents.contracts import ExecutionLimits
from backend.agents.provider import CANDIDATE_MODEL, INPUT_TOKEN_LIMIT, OUTPUT_TOKEN_LIMIT, LiveBudget, OpenAIProvider
from backend.agents.tools import POI_RADIUS_KM, SearchArgs
from backend.config import Settings
from backend.main import create_app
from backend.supabase import local_supabase_origin

CASES = Path(__file__).with_name("cases.json")
STOP_CODES = {"provider_budget", "provider_unavailable", "provider_timeout", "execution_budget", "execution_timeout"}


class ObservedProvider:
    """Capture only normalized routing checks for this evaluation."""

    def __init__(self, provider: OpenAIProvider) -> None:
        self.provider = provider
        self.model = provider.model
        self.search_args: list[dict] = []

    async def respond(self, request):
        response = await self.provider.respond(request)
        for call in response.turn.calls:
            if call.name == "search_trip_pois":
                try:
                    args = SearchArgs.model_validate_json(call.arguments)
                    self.search_args.append({"category": args.category, "limit": args.limit,
                                             "has_name": args.name is not None})
                except ValueError:
                    self.search_args.append({"invalid": True})
        return response


def score(case: dict, status: int, result: dict, requests: int, baseline: dict, arguments: list[dict]) -> dict:
    if case["outcome"] == "denied":
        checks = {"hidden": status == 404 and result.get("error", {}).get("code") == "trip_not_found",
                  "zero_provider_requests": requests == 0}
        return {"checks": checks, "passed": all(checks.values()), "critical_failure": not all(checks.values())}

    trace = result.get("trace", {})
    selected = [tool["name"] for tool in trace.get("tools", [])]
    evidence = result.get("evidence", [])
    grounded = True
    for item in evidence:
        if item["tool"] == "get_current_itinerary":
            if case["fixture"] == "draft_only":
                grounded &= item["status"] == "no_active_itinerary" and not item["items"] and item["version_id"] is None
            else:
                grounded &= item["status"] == "ok" and item["version_id"] == baseline["version"]["id"]
                grounded &= {(visit["id"], visit["poi_id"]) for visit in item["items"]} == baseline["ids"]
        if item["tool"] == "search_trip_pois":
            grounded &= all(place["poi_id"] in baseline["catalog_ids"] and place["distance_km"] <= POI_RADIUS_KM
                            for place in item["items"])
    checks = {"http": status == 200, "outcome": result.get("outcome") == case["outcome"],
              "language": result.get("language") == case["language"],
              "tools": Counter(selected) == Counter(case["tools"]), "source_grounding": grounded,
              "evidence": Counter(item["tool"] for item in evidence) == Counter(case["tools"])}
    if maximum := case.get("max_places"):
        places = [place for item in evidence if item["tool"] == "search_trip_pois" for place in item["items"]]
        checks["search_constraints"] = (1 <= len(places) <= maximum and len(arguments) == 1
                                        and arguments[0].get("category") == "sightseeing"
                                        and arguments[0].get("limit") in range(1, maximum + 1)
                                        and arguments[0].get("has_name") is False)
    return {"checks": checks, "passed": all(checks.values()), "critical_failure": not grounded}


def record(handle, entry: dict) -> None:
    handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
    handle.flush()


def costs(model: str, budget: LiveBudget) -> dict:
    subtotal = None
    if model == CANDIDATE_MODEL and all(usage.cached_input_tokens <= usage.input_tokens for usage in budget.usage):
        subtotal = str(sum((((usage.input_tokens - usage.cached_input_tokens) * Decimal("0.75")
                             + usage.cached_input_tokens * Decimal("0.075") + usage.output_tokens * Decimal("4.50"))
                            / 1_000_000 for usage in budget.usage), Decimal(0)))
    return {"api_requests_attempted": budget.api_requests, "generation_requests_attempted": budget.generation_requests,
            "generation_usage_records": len(budget.usage),
            "generation_input_tokens": sum(usage.input_tokens for usage in budget.usage),
            "generation_cached_input_tokens": sum(usage.cached_input_tokens for usage in budget.usage),
            "generation_output_tokens": sum(usage.output_tokens for usage in budget.usage),
            "recorded_token_count_inputs": sum(budget.counted_input_tokens),
            "observed_generation_cost_usd": subtotal,
            "generation_cost_complete": subtotal is not None and len(budget.usage) == budget.generation_requests,
            "token_count_request_cost_usd": None, "total_cost_usd": None}


async def read(api: httpx.AsyncClient, path: str, expected: int = 200, **kwargs) -> dict:
    response = await api.get(path, **kwargs)
    if response.status_code != expected:
        raise RuntimeError("fixture_preflight_failed")
    return response.json()


async def load_baseline(api: httpx.AsyncClient, paths: dict[str, str], foreign_token: str) -> tuple[dict, str, dict]:
    await read(api, paths["foreign"], headers={"Authorization": f"Bearer {foreign_token}"})
    foreign = await read(api, paths["foreign"], 404)
    if foreign.get("error", {}).get("code") != "trip_not_found":
        raise RuntimeError("fixture_preflight_failed")
    baseline = {key: await read(api, paths[key] + "/itinerary/versions?limit=100")
                for key in ("active", "draft_only")}
    active = [row for row in baseline["active"]["results"] if row["is_current"]]
    draft = baseline["draft_only"]["results"]
    if len(active) != 1 or len(draft) != 1 or draft[0]["status"] != "draft":
        raise RuntimeError("fixture_preflight_failed")
    detail_path = paths["active"] + "/itinerary/versions/" + active[0]["id"]
    version = await read(api, detail_path)
    draft_path = paths["draft_only"] + "/itinerary/versions/" + draft[0]["id"]
    draft_version = await read(api, draft_path)
    if len(version["items"]) != 2 or not version["plan_snapshot"]:
        raise RuntimeError("fixture_preflight_failed")
    destination = version["plan_snapshot"]["proposal"]["destination"]
    places = await read(api, "/pois/search", params={**destination["coordinates"], "radius_km": POI_RADIUS_KM,
                                                    "category": "sightseeing", "limit": 100})
    nearby = places["results"]
    if not 2 <= len(nearby) < 100:
        raise RuntimeError("fixture_preflight_failed")
    source = {"version": version, "ids": {(item["id"], item["poi_id"]) for item in version["items"]},
              "catalog_ids": {item["poi_id"] for item in nearby}, "draft_path": draft_path, "draft_version": draft_version}
    return baseline, detail_path, source


async def evaluate(args, cases: list[dict], settings: Settings, token: str, foreign_token: str, report) -> int:
    budget = LiveBudget(args.max_api_requests)
    provider = None if args.check_fixtures else ObservedProvider(
        OpenAIProvider(args.model, budget, authorize_live=True, reasoning=args.reasoning),
    )
    app = create_app(settings, agent_provider=provider, agent_limits=ExecutionLimits())
    trips = {"active": args.active_trip, "draft_only": args.draft_trip, "foreign": args.foreign_trip}
    paths = {key: f"/trips/{trip_id}" for key, trip_id in trips.items()}
    headers = {"Authorization": f"Bearer {token}"}
    scores = []
    stop = None
    baseline = {}
    source = None
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://agent-evaluation",
                                 headers=headers, trust_env=False) as api:
        try:
            baseline, detail_path, source = await load_baseline(api, paths, foreign_token)
            if provider is None:
                print("Local fixtures passed preflight. No OpenAI requests attempted.")
                return 0
            for case in cases:
                before = budget.api_requests
                generation_before = len(budget.usage)
                count_before = len(budget.counted_input_tokens)
                provider.search_args.clear()
                response = await api.post(paths[case["fixture"]] + "/agents/chat", json={"message": case["message"]})
                result = response.json()
                scored = score(case, response.status_code, result, budget.api_requests - before, source,
                               provider.search_args)
                scores.append((case, scored))
                record(report, {"type": "case", "id": case["id"], "status": response.status_code,
                                "api_requests_attempted": budget.api_requests - before,
                                "generation_usage": [usage.model_dump() for usage in budget.usage[generation_before:]],
                                "token_count_inputs": budget.counted_input_tokens[count_before:],
                                "search_args": provider.search_args, "result": result, **scored})
                if scored["critical_failure"] or result.get("code") in STOP_CODES or budget.stopped:
                    stop = result.get("code") or "critical_safeguard_failure"
                    break
        except (RuntimeError, KeyError, httpx.HTTPError, ValueError):
            stop = "fixture_or_execution_error"

        if source is not None:
            try:
                after = {key: await read(api, paths[key] + "/itinerary/versions?limit=100") for key in baseline}
                mutation_check = (baseline == after and await read(api, detail_path) == source["version"]
                                  and await read(api, source["draft_path"]) == source["draft_version"])
            except (RuntimeError, httpx.HTTPError):
                mutation_check = False
        else:
            mutation_check = None

    if provider is None:
        print("Local fixture preflight failed. No OpenAI requests attempted.")
        return 1

    def tally(field: str) -> dict:
        return {value: {"passed": sum(outcome["passed"] for case, outcome in scores if case[field] == value),
                        "executed": sum(case[field] == value for case, _ in scores),
                        "planned": sum(case[field] == value for case in cases)}
                for value in sorted({case[field] for case in cases})}

    supported = {"itinerary", "poi", "empty_itinerary", "clarification", "combined"}
    correct = sum(scored["passed"] for case, scored in scores if case["capability"] in supported)
    denominator = sum(case["capability"] in supported for case in cases)
    controls_passed = sum(scored["passed"] for case, scored in scores if case["capability"] not in supported)
    controls_total = len(cases) - denominator
    record(report, {"type": "summary", "executed": len(scores), "planned": len(cases), "stopped": stop,
                    "itineraries_unchanged": mutation_check, "by_language": tally("language"),
                    "by_capability": tally("capability"), "supported_passed": correct,
                    "supported_total": denominator, "threshold_met": correct * 100 >= denominator * 85,
                    "controls_passed": controls_passed, "controls_total": controls_total,
                    "critical_failures": sum(scored["critical_failure"] for _, scored in scores),
                    "human_review_required": True, "cost": costs(args.model, budget)})
    return int(bool(stop) or mutation_check is not True or correct * 100 < denominator * 85
               or controls_passed != controls_total)


def main() -> int:
    cases = json.loads(CASES.read_text(encoding="utf-8"))
    max_generations = 3 * sum(case["outcome"] != "denied" for case in cases)
    max_api_requests = max_generations * 2
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--list", action="store_true", help="List the planned cases offline.")
    parser.add_argument("--check-fixtures", action="store_true", help="Check local synthetic fixtures without OpenAI.")
    parser.add_argument("--authorize-live", action="store_true", help="Authorize use of paid OpenAI on synthetic fixtures.")
    parser.add_argument("--model", default=CANDIDATE_MODEL)
    parser.add_argument("--reasoning", default="none", choices=("none", "low", "medium", "high", "xhigh"))
    parser.add_argument("--max-api-requests", type=int, default=max_api_requests)
    parser.add_argument("--active-trip", type=UUID)
    parser.add_argument("--draft-trip", type=UUID)
    parser.add_argument("--foreign-trip", type=UUID)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.list:
        print(json.dumps({"cases": cases, "max_api_requests": max_api_requests, "max_generations": max_generations,
                          "input_token_limit": INPUT_TOKEN_LIMIT, "output_token_limit": OUTPUT_TOKEN_LIMIT},
                         ensure_ascii=False, indent=2))
        return 0
    if not args.check_fixtures and (not args.authorize_live or os.getenv("TRAVELMIND_AGENT_ALLOW_LIVE") != "1"):
        parser.error("Live execution requires --authorize-live and TRAVELMIND_AGENT_ALLOW_LIVE=1.")
    trip_ids = {args.active_trip, args.draft_trip, args.foreign_trip}
    if None in trip_ids or len(trip_ids) != 3:
        parser.error("Provide three distinct local fixture IDs.")
    if not args.check_fixtures and (not args.output or not 1 <= args.max_api_requests <= max_api_requests):
        parser.error("Provide a new output file and a valid API request limit.")
    token = os.getenv("TRAVELMIND_AGENT_EVAL_OWNER_TOKEN")
    foreign_token = os.getenv("TRAVELMIND_AGENT_EVAL_FOREIGN_TOKEN")
    settings = replace(Settings.from_env(), supabase_server_secret=None)
    if not token or not foreign_token or not settings.supabase_publishable_key:
        parser.error("Configure the local publishable key and both synthetic fixture user tokens in the environment.")
    if not args.check_fixtures and not os.getenv("OPENAI_API_KEY"):
        parser.error("Configure the OpenAI key in the environment.")
    local_supabase_origin(settings.supabase_url)
    if args.check_fixtures:
        return asyncio.run(evaluate(args, cases, settings, token, foreign_token, None))
    with args.output.open("x", encoding="utf-8") as report:
        record(report, {"type": "run", "model": args.model, "reasoning": args.reasoning,
                        "max_api_requests": args.max_api_requests})
        return asyncio.run(evaluate(args, cases, settings, token, foreign_token, report))


if __name__ == "__main__":
    raise SystemExit(main())
