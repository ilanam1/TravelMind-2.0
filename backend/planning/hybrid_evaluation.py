"""Read-only 6.5C comparison, leaving the 6.5B artifacts in place."""
import json
from pathlib import Path
import platform
from time import perf_counter

import ortools

from ..config import Settings
from .evaluation import compare, real_cases, summary
from .evaluation_fixtures import size_case, synthetic_cases
from .hybrid import optimize_hybrid
from .optimizer import SolverConfig
from .service import PlanningService


def cases():
    start = perf_counter()
    name, plan = next(synthetic_cases())
    yield name, plan, perf_counter() - start
    for name, plan, seconds in real_cases(PlanningService(Settings())):
        if name != "paris_strict":
            yield name, plan, seconds
    for days, count in ((3, 36), (5, 36), (14, 60)):
        start = perf_counter()
        plan = size_case(days, count)
        yield f"size_{days}x{count}", plan, perf_counter() - start


def main():
    results = []
    config = SolverConfig()
    for name, plan, preparation in cases():
        standalone, _, _ = compare(name, plan, preparation, config)
        start = perf_counter()
        result = optimize_hybrid(plan, config)
        computation = perf_counter() - start
        chosen = summary(result, plan, computation)
        hybrid = result.hybrid
        if hybrid.greedy.validation == "passed" and result.outcome != "model_inconsistent":
            assert chosen["validation"] == "passed" and chosen["objective"] >= hybrid.greedy.objective
        chosen.update(hybrid=hybrid.model_dump(mode="json"), total_seconds=preparation + computation)
        results.append(standalone | {"hybrid": chosen})
        print(f"{name}: standalone {standalone['greedy']['objective']}/{standalone['cp_sat']['objective']}, "
              f"hybrid {hybrid.selected_algorithm} {result.objective} ({result.solver_outcome})", flush=True)
    artifact = {"ortools": ortools.__version__, "environment": platform.platform(), "cases": results}
    Path("evaluation/planning/results/hybrid_6_5c.json").write_text(
        json.dumps(artifact, indent=2, ensure_ascii=False) + "\n", encoding="utf-8",
    )


if __name__ == "__main__":
    main()
