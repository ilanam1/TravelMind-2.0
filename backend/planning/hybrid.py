from time import perf_counter

from .greedy import greedy
from .models import AlgorithmResult, HybridDiagnostics, PlanningProposal
from .optimizer import SolverConfig, optimize
from .prepared import PreparedPlan
from .schedule import proposal
from .validator import validate


def _assessment(plan: PreparedPlan, result: PlanningProposal, seconds: float) -> AlgorithmResult:
    state = "no_schedule"
    if result.outcome == "validation_failed" or any(check.status == "violated" for check in validate(plan, result)):
        state = "rejected"
    elif result.schedules:
        state = "passed"
    return AlgorithmResult(outcome=result.outcome, validation=state, seconds=seconds,
                           objective=result.objective if state == "passed" else None,
                           visits=result.selected_visit_count if state == "passed" else 0,
                           travel_minutes=result.travel_minutes if state == "passed" else 0)


def optimize_hybrid(plan: PreparedPlan, config: SolverConfig = SolverConfig()) -> PlanningProposal:
    start = perf_counter()
    baseline = greedy(plan)
    greedy_stats = _assessment(plan, baseline, perf_counter() - start)
    cp_start = perf_counter()
    incumbent = optimize(plan, config, hint=baseline if greedy_stats.validation == "passed" else None)
    cp_stats = _assessment(plan, incumbent, perf_counter() - cp_start)
    bounds = incumbent.diagnostics
    selected = None
    valid_greedy = greedy_stats.validation == "passed"
    valid_cp = cp_stats.validation == "passed"
    contradictory = valid_greedy and (incumbent.solver_outcome == "infeasible" or (
        incumbent.solver_outcome == "optimal"
        and ((valid_cp and incumbent.objective < baseline.objective)
             or (bounds and bounds.solver_objective is not None and bounds.solver_objective < baseline.objective))
    ))
    if contradictory:
        result = proposal(plan, algorithm="hybrid-v1", outcome="model_inconsistent", solver=incumbent.solver_outcome)
        reason = "solver_contradicts_valid_greedy"
    elif valid_cp and (not valid_greedy or incumbent.objective >= baseline.objective):
        result, selected = incumbent, "cp_sat"
        reason = ("objective_tie_prefers_cp_sat" if valid_greedy and incumbent.objective == baseline.objective
                  else "higher_objective" if valid_greedy else "only_valid_schedule")
    elif valid_greedy:
        result, selected = baseline, "greedy"
        reason = "higher_objective" if valid_cp else "only_valid_schedule"
    elif cp_stats.validation == "rejected":
        result = proposal(plan, algorithm="hybrid-v1", outcome="validation_failed", solver=incumbent.solver_outcome)
        reason = "no_valid_schedule"
    else:
        result, reason = incumbent, "no_valid_schedule"
    return result.model_copy(update={
        "diagnostics": bounds,
        "solver_outcome": incumbent.solver_outcome,
        "hybrid": HybridDiagnostics(
            selected_algorithm=selected, selection_reason=reason,
            modeled_optimality=selected == "cp_sat" and incumbent.solver_outcome == "optimal",
            greedy=greedy_stats, cp_sat=cp_stats, computation_seconds=perf_counter() - start,
        ),
    })
