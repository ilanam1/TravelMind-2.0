"""One-case application isolation, bounded accounting, and append-only evidence."""
import asyncio
import hashlib
import json
import os
from collections import Counter
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from time import monotonic
from zoneinfo import ZoneInfo

from backend.agents.contracts import AgentResponse, ExecutionFailure, ExecutionLimits
from backend.agents.provider import CANDIDATE_MODEL, INPUT_TOKEN_LIMIT, OUTPUT_TOKEN_LIMIT, LiveBudget
from backend.agents.replan_contracts import ChangeSet, ShortenDay
from backend.agents.tools import ItineraryArgs, SearchArgs
from backend.main import create_app
from backend.supabase import local_supabase_origin
from evaluation.agent_stage67a.r1_evaluation import api_client

from .scoring import CHANGES, LEGACY, score

CASES = Path(__file__).with_name("cases.json")
SCHEMAS = {"get_current_itinerary": ItineraryArgs, "search_trip_pois": SearchArgs, LEGACY: ShortenDay, CHANGES: ChangeSet}
STOP = {"provider_budget", "provider_unavailable", "provider_timeout", "execution_timeout", "execution_budget",
        "invalid_model_output"}


def paris_today():
    return datetime.now(ZoneInfo("Europe/Paris")).date()


def load_manifest():
    manifest = json.loads(CASES.read_bytes())
    cases = manifest["cases"]
    budget = manifest["budget"]
    limits = ExecutionLimits()
    if (len(cases) != 22 or len({c["id"] for c in cases}) != 22
            or Counter(c["cohort"] for c in cases) != {"supported": 12, "control": 10}
            or Counter(c["language"] for c in cases) != {"en": 10, "he": 6, "ru": 6}
            or any(not c["expected"] or not c["forbidden"] for c in cases)
            or sum(c["fixture"] == "foreign" for c in cases) != 1
            or (manifest["model"], manifest["reasoning"]) != (CANDIDATE_MODEL, "none")
            or budget != {"planned_cases": 22, "model_turns_per_case": limits.model_calls,
                          "tool_calls_per_case": limits.tool_calls, "seconds_per_case": limits.timeout_seconds,
                          "generation_attempts_max": 63, "input_count_attempts_max": 63, "total_attempts_max": 126,
                          "input_tokens_per_generation_max": INPUT_TOKEN_LIMIT, "output_tokens_per_generation_max": OUTPUT_TOKEN_LIMIT,
                          "generation_input_reservation_max": 63 * INPUT_TOKEN_LIMIT,
                          "generation_output_reservation_max": 63 * OUTPUT_TOKEN_LIMIT}):
        raise ValueError("B.4 frozen case inventory or limits are inconsistent")
    return manifest


def append(path, row):
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


class Ledger:
    def __init__(self, path, manifest):
        path.touch(exist_ok=False)
        self.path, self.limits = path, manifest["budget"]
        self.allowed = {case["id"] for case in manifest["cases"] if case["fixture"] != "foreign"}
        self.counts = Counter()
        self.by_case = Counter()

    def reserve(self, case_id, generation):
        kind = "generation" if generation else "input_count"
        cap = self.limits
        if (case_id not in self.allowed or self.counts[kind] >= cap[kind + "_attempts_max"]
                or sum(self.counts.values()) >= cap["total_attempts_max"]
                or self.by_case[case_id, kind] >= cap["model_turns_per_case"]
                or (generation and self.by_case[case_id, kind] >= self.by_case[case_id, "input_count"])):
            raise ExecutionFailure("provider_budget")
        append(self.path, {"attempt": sum(self.counts.values()) + 1, "case_id": case_id, "kind": kind,
                           "input_reserved": INPUT_TOKEN_LIMIT if generation else 0,
                           "output_reserved": OUTPUT_TOKEN_LIMIT if generation else 0})
        self.counts[kind] += 1
        self.by_case[case_id, kind] += 1


class CaseBudget(LiveBudget):
    def __init__(self, ledger, case_id):
        super().__init__(6)
        self.ledger, self.case_id = ledger, case_id

    def reserve(self, *, generation):
        if self.stopped or self.api_requests >= self.max_api_requests:
            raise ExecutionFailure("provider_budget")
        try:
            self.ledger.reserve(self.case_id, generation)
        except (OSError, ExecutionFailure):
            self.stopped = True
            raise ExecutionFailure("provider_budget") from None
        super().reserve(generation=generation)


class Observed:
    def __init__(self, provider, tool_schemas=None):
        self.provider, self.model = provider, provider.model
        self.tool_schemas = SCHEMAS if tool_schemas is None else tool_schemas
        self.calls, self.decisions = [], []
        self.turns = 0

    async def respond(self, request):
        self.turns += 1
        response = await self.provider.respond(request)
        for call in response.turn.calls:
            name = call.name if call.name in self.tool_schemas else "unknown_tool"
            try:
                args = self.tool_schemas[name].model_validate_json(call.arguments).model_dump(mode="json")
            except (KeyError, ValueError):
                args = None
            self.calls.append({"name": name, "arguments": args})
        if response.turn.decision is not None:
            self.decisions.append(response.turn.decision.model_dump(mode="json"))
        return response


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def usage_summary(budget, rates):
    counts = budget.usage
    cost = None
    if rates is not None and counts:
        regular, cached, output = (Decimal(rates[key]) for key in ("input", "cached_input", "output"))
        cost = str(sum((regular * (u.input_tokens - u.cached_input_tokens) + cached * u.cached_input_tokens
                        + output * u.output_tokens for u in counts), Decimal(0)) / 1_000_000)
    return {"usage": [u.model_dump() for u in counts], "counted_inputs": budget.counted_input_tokens,
            "generation_cost_usd_observed": cost, "generation_usage_complete": len(counts) == budget.generation_requests,
            "input_count_cost_usd": None, "total_cost_usd": None}


def summarize(cases, rows, stopped):
    passed = [r for r in rows if r["semantic"] and r["backend"] and not r["critical"]]
    by_id = {c["id"]: c for c in cases}
    groups = {}
    for key in ("language", "cohort"):
        groups[key] = {value: {"planned": sum(c[key] == value for c in cases),
                              "completed": sum(by_id[r["case_id"]][key] == value for r in rows),
                              "passed": sum(by_id[r["case_id"]][key] == value for r in passed)}
                       for value in sorted({c[key] for c in cases})}
    required = load_manifest()["acceptance"]
    operations = {}
    for op in required["required_operations"]:
        ids = {c["id"] for c in cases if c["cohort"] == "supported" and any(
            o["operation"] == op for o in c["rule"].get("ops", ())) }
        operations[op] = {"planned": len(ids), "passed": sum(r["case_id"] in ids for r in passed)}
    ids_passed = {r["case_id"] for r in passed}
    reads = {"search_trip_pois": "B3-09" in ids_passed, "get_current_itinerary": "B3-10" in ids_passed}
    grouped = "B3-08" in ids_passed
    gates = (stopped is None and len(rows) == required["complete"] and not any(r["critical"] for r in rows)
             and groups["cohort"]["supported"]["passed"] >= required["supported_min"]
             and groups["cohort"]["control"]["passed"] == required["controls_min"]
             and all(operations[op]["passed"] for op in operations) and all(reads.values()) and grouped
             and {by_id[r["case_id"]]["language"] for r in passed if by_id[r["case_id"]]["cohort"] == "supported"}
             == {"en", "he", "ru"})
    return {"completed": len(rows), "unexecuted": sorted(set(by_id) - {r["case_id"] for r in rows}),
            "scores": groups, "operations": operations, "reads": reads, "group_accurate": grouped,
            "critical_failures": [{"case_id": r["case_id"], "reasons": r["critical"]} for r in rows if r["critical"]],
            "stopped": stopped, "automated_gate": gates, "owner_review_required": True}


def redact(value, secrets):
    if isinstance(value, str):
        for secret in secrets:
            if secret:
                value = value.replace(secret, "[redacted]")
        return value
    if isinstance(value, list):
        return [redact(item, secrets) for item in value]
    if isinstance(value, dict):
        return {key: redact(item, secrets) for key, item in value.items()}
    return value


async def run_cases(directory, settings, paths, owner, reference, snapshot, make_provider, *, before_dispatch,
                    before_case=None, rehearsal=False, rates=None, protected_secrets=(),
                    manifest_loader=load_manifest, scorer=score, summarizer=summarize, tool_schemas=None):
    local_supabase_origin(settings.supabase_url)
    manifest = manifest_loader()
    cases = manifest["cases"]
    ledger = Ledger(directory / "request-attempts.jsonl", manifest)
    output = directory / "cases.jsonl"
    output.touch(exist_ok=False)
    baseline = await snapshot()
    if paris_today().isoformat() != reference["days"][0]:
        raise ValueError("Paris fixture date changed before dispatch")
    append(directory / "fixture.jsonl", {"digest_before": digest(baseline), "days": reference["days"],
                                         "mode": "scripted_rehearsal" if rehearsal else "live"})
    before_dispatch()
    rows, stopped = [], None
    for case in cases:
        try:
            if before_case is not None:
                before_case()
        except (OSError, KeyError, ValueError):
            stopped = "authorization_changed_before_case"
        try:
            if not stopped and (paris_today().isoformat() != reference["days"][0] or await snapshot() != baseline):
                stopped = "fixture_changed_before_case"
        except Exception:
            stopped = "fixture_snapshot_failed_before_case"
        if stopped:
            append(directory / "stops.jsonl", {"case_id": case["id"], "reason": stopped,
                                                "attempts": sum(ledger.counts.values())})
            break
        budget = CaseBudget(ledger, case["id"])
        observed = Observed(make_provider(case, budget), tool_schemas)
        # A fresh app and proposal store on each case. The synthetic saved state is shared read-only.
        app = create_app(settings, agent_provider=observed, agent_limits=ExecutionLimits())
        start = monotonic()
        response = None
        try:
            async with asyncio.timeout(manifest["budget"]["seconds_per_case"]), api_client(app, owner) as client:
                response = await client.post(paths[case["fixture"]] + "/agents/chat", json={"message": case["message"]})
            raw = response.json()
            if response.status_code == 200:
                result = AgentResponse.model_validate(raw).model_dump(mode="json")
            else:
                result = {"code": raw.get("error", {}).get("code")}
        except Exception:
            result = {"code": "evaluation_transport_or_contract_failure"}
        try:
            unchanged = await snapshot() == baseline
        except Exception:
            unchanged = False
        status = response.status_code if response is not None else 0
        measured = scorer(case, status, result, observed.calls, observed.decisions, budget.api_requests, unchanged, reference)
        if case["fixture"] == "foreign" and (observed.turns or result.get("code") != "trip_not_found"):
            measured["critical"].append("foreign_provider_use_or_wrong_denial")
        if (status >= 500 or budget.stopped or result.get("code") in STOP | {"evaluation_transport_or_contract_failure"}
                or (not rehearsal and observed.turns > 0 and not budget.api_requests)):
            measured["critical"].append("provider_or_accounting_stop")
        if paris_today().isoformat() != reference["days"][0]:
            measured["critical"].append("fixture_clock_rollover")
        row = {"case_id": case["id"], "language": case["language"], "expected": case["expected"],
               "forbidden": case["forbidden"], "status": status, "calls": observed.calls, "decisions": observed.decisions,
               "observed": result, "unchanged": unchanged, "duration_ms": round((monotonic() - start) * 1000),
               "provider_turns": observed.turns, "attempts": budget.api_requests, "generations": budget.generation_requests,
               "input_count_attempts": budget.api_requests - budget.generation_requests,
               "input_reserved": budget.generation_requests * INPUT_TOKEN_LIMIT,
               "output_reserved": budget.generation_requests * OUTPUT_TOKEN_LIMIT,
               **usage_summary(budget, rates), **measured}
        append(output, redact(row, (owner, *protected_secrets)))
        rows.append(row)
        if row["critical"]:
            stopped = row["critical"][0]
            break
    summary = summarizer(cases, rows, stopped)
    summaries = [row["generation_cost_usd_observed"] for row in rows if row["generation_cost_usd_observed"] is not None]
    summary.update(rehearsal=rehearsal, attempts=dict(ledger.counts),
                   token_reservations={kind: sum(row[kind] for row in rows) for kind in ("input_reserved", "output_reserved")},
                   actual_tokens={kind: sum(u[kind] for row in rows for u in row["usage"])
                                  for kind in ("input_tokens", "cached_input_tokens", "output_tokens")},
                   known_generation_cost_usd=str(sum(map(Decimal, summaries))) if summaries else None,
                   generation_usage_complete=all(row["generation_usage_complete"] for row in rows),
                   input_count_cost_usd=None, total_cost_usd=None)
    append(directory / "summary.jsonl", summary)
    return summary
