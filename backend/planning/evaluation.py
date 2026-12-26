"""Read-only local benchmark for the pinned planning model."""
from argparse import ArgumentParser
import json
from pathlib import Path
import platform
from time import perf_counter

import ortools

from ..config import Settings
from ..recommendations.preferences import Interest, resolve_preferences
from .evaluation_fixtures import AS_OF, days_for, size_case, synthetic_cases, trip_for
from .greedy import greedy
from .models import MinuteWindow, PlanningRequest
from .optimizer import SolverConfig, optimize
from .service import PlanningService

OUTPUT = Path("evaluation/planning/results")


def summary(result, plan, seconds):
    status = [check.constraint for check in result.checks if check.status == "violated"]
    selected = {item.poi_id for item in result.selected}
    requested = {interest for interest, weight in zip(Interest, plan.preferences, strict=True) if weight}
    covered = set().union(*(item.matched_interests for item in plan.candidates if item.poi_id in selected))
    input_days = {day.date: day for day in plan.days}
    return {
        "outcome": result.outcome, "solver": result.solver_outcome,
        "validation": "violated" if status else "passed" if result.schedules else "no_schedule",
        "violations": status, "mandatory_satisfied": list(result.mandatory_satisfied),
        "mandatory_requested": list(result.mandatory_poi_ids),
        "selected_visits": result.selected_visit_count, "utility": result.utility_points,
        "base_reward": result.base_reward, "interest_bonus": result.interest_bonus, "travel_penalty": result.travel_penalty,
        "objective": result.objective, "travel": result.travel_minutes, "visit": result.visit_minutes,
        "waiting": result.waiting_minutes, "break": result.break_minutes,
        "requested_interests": sorted(requested), "covered_interests": sorted(requested & covered),
        "daily": [{
            "date": day.date.isoformat(), "visits": len(day.visits),
            "elapsed_minutes": day.elapsed.end - day.elapsed.start, "unused_minutes": day.unused_minutes,
            "elapsed_fraction": round((day.elapsed.end - day.elapsed.start) /
                                      (input_days[day.date].window.end - input_days[day.date].window.start), 4),
            "poi_ids": [visit.poi_id for visit in day.visits],
        } for day in result.schedules],
        "issues": [issue.model_dump(mode="json", exclude_none=True)
                   for issue in result.omitted if issue.code != "not_selected"],
        "computation_seconds": seconds,
        "diagnostics": result.diagnostics.model_dump(mode="json") if result.diagnostics else None,
    }


def compare(case_id, plan, prepare_seconds, config):
    start = perf_counter()
    optimized = optimize(plan, config)
    cp_seconds = perf_counter() - start
    start = perf_counter()
    baseline = greedy(plan)
    greedy_seconds = perf_counter() - start
    cp_stats, greedy_stats = summary(optimized, plan, cp_seconds), summary(baseline, plan, greedy_seconds)
    comparable = cp_stats["validation"] == greedy_stats["validation"] == "passed"
    cp_stats["total_seconds"] = prepare_seconds + cp_seconds
    greedy_stats["total_seconds"] = prepare_seconds + greedy_seconds
    return ({
        "case": case_id, "days": len(plan.request.days), "candidate_count": len(plan.candidates),
        "input_sha256": plan.digest(), "destination": plan.destination.model_dump(mode="json"),
        "mode": plan.request.mode, "transport": plan.request.transport, "radius_km": plan.request.radius_km,
        "opening_policy": plan.request.opening_policy, "preparation_seconds": prepare_seconds,
        "matrix_provider": plan.matrix.provider if plan.matrix else None,
        "snapshots": dict(zip(("catalog", "geonames", "enrichment"), plan.snapshot, strict=True)) if plan.snapshot else {},
        "cp_sat": cp_stats, "greedy": greedy_stats,
        "objective_delta": optimized.objective - baseline.objective if comparable else None,
    }, optimized, baseline)


def real_cases(service):
    cities = (
        ("rome", "3169070", 3, {"history_culture": 5, "museums_art": 4}, "walking", (), "allow_unknown"),
        ("bangkok", "1609350", 2, {"food": 5, "museums_art": 4}, "car", (), "allow_unknown"),
        ("paris", "2988507", 2, {"shopping": 5, "nature": 3}, "walking", ("wv:wv_0206834",), "allow_unknown"),
        ("paris_strict", "2988507", 2, {"shopping": 5, "nature": 3}, "walking", ("wv:wv_0206834",), "require_verified"),
    )
    for name, geonameid, count, interests, transport, mandatory, policy in cities:
        days = days_for(count, breaks=(MinuteWindow(start=630, end=645),))
        request = PlanningRequest(geonameid=geonameid, days=days, candidate_limit=12, radius_km=8,
                                  transport=transport, mandatory_poi_ids=mandatory, opening_policy=policy,
                                  mode="selected_visits" if policy == "require_verified" else "new_proposal")
        start = perf_counter()
        plan = service.prepare(trip_for(days), request, resolve_preferences(interests, {}), as_of=AS_OF)
        yield name, plan, perf_counter() - start


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--suite", choices=("all", "synthetic", "catalog", "performance"), default="all")
    parser.add_argument("--output", type=Path, default=OUTPUT)
    parser.add_argument("--time-limit-seconds", type=float, default=5.0)
    args = parser.parse_args()
    config = SolverConfig(args.time_limit_seconds)
    args.output.mkdir(parents=True, exist_ok=True)
    metadata = {"python": platform.python_version(), "system": platform.platform(), "ortools": ortools.__version__,
                "evidence_as_of": AS_OF.isoformat(),
                "solver_time_limit_seconds": config.time_limit_seconds, "workers": config.workers, "seed": config.seed}

    def save(filename, value):
        (args.output / filename).write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def emit(name, plan, seconds):
        row, cp_sat, baseline = compare(name, plan, seconds, config)
        print(f"{name}: {cp_sat.outcome}/{cp_sat.solver_outcome} {cp_sat.objective}; "
              f"greedy {baseline.outcome} {baseline.objective}; prep {seconds:.3f}s", flush=True)
        return row, cp_sat, baseline

    stress = None
    if args.suite in {"all", "synthetic"}:
        cases = iter(synthetic_cases())
        rows = []
        while True:
            start = perf_counter()
            case = next(cases, None)
            if case is None:
                break
            row, _, _ = emit(*case, perf_counter() - start)
            rows.append(row)
            if case[0] == "max_days_candidates":
                stress = row
        save("synthetic.json", {"metadata": metadata, "cases": rows})
    if args.suite in {"all", "catalog"}:
        rows, proposals = [], {}
        for case, plan, seconds in real_cases(PlanningService(Settings())):
            row, cp_sat, baseline = emit(case, plan, seconds)
            rows.append(row)
            proposals[case] = {"cp_sat": cp_sat.model_dump(mode="json"), "greedy": baseline.model_dump(mode="json")}
        save("catalog.json", {"metadata": metadata, "cases": rows})
        save("proposals.json", proposals)
    if args.suite in {"all", "performance"}:
        rows = []
        for days, candidates in ((2, 20), (3, 36), (5, 36), (14, 60)):
            if days == 14 and stress is not None:
                rows.append(stress)
                continue
            start = perf_counter()
            plan = size_case(days, candidates)
            row, _, _ = emit(f"size_{days}x{candidates}", plan, perf_counter() - start)
            rows.append(row)
        save("performance.json", {"metadata": metadata, "cases": rows})


if __name__ == "__main__":
    main()
