from collections import defaultdict
import re

import streamlit as st

from frontend.presentation import day_label

from frontend.planning_map import coordinates, show_map
from frontend.preferences import INTERESTS, interest_label


OUTCOMES = {
    "feasible": "Feasible for the planning inputs",
    "feasible_under_assumptions": "Feasible under assumptions",
    "provisional": "Provisional itinerary",
    "infeasible": "The planner could not fit a schedule within these constraints.",
    "missing_required_information": "Required visits are missing information.",
    "no_eligible_candidates": "No eligible attractions were found for these inputs.",
    "unsupported_constraints": "A requested constraint is unavailable for this destination or date.",
    "timeout_without_solution": "The planner reached its time limit without a schedule.",
    "solver_unresolved": "The optimizer ended without a usable schedule.",
    "model_invalid": "The optimizer could not use these planning inputs.",
    "model_inconsistent": "The planning methods disagreed on feasibility or optimality.",
    "validation_failed": "The resulting itinerary did not pass validation.",
    "greedy_failed": "The planning heuristic did not produce a usable schedule.",
}
OPENING = {
    "verified": "Verified in the planning evidence", "source_reported": "Source-reported",
    "unknown": "Unknown", "stale": "Evidence is stale", "conflicting": "Sources disagree",
}
BASIS = {"estimated": "Estimated", "verified": "Verified in the planning evidence",
         "source_reported": "Source-reported", "user": "Your duration override"}
ISSUES = {
    "identity_unresolved": "Catalog identity could not be resolved.",
    "identity_conflict": "Catalog identity requires review.",
    "duplicate_identity": "The catalog resolved this to a duplicate place.",
    "mandatory_excluded": "Conflicts with an attraction or category exclusion.",
    "outside_scope": "Outside the requested radius.",
    "hours_unknown": "Opening hours are unknown for the planned dates.",
    "hours_closed": "Available evidence indicates closure.",
    "hours_unverified": "Opening evidence does not meet the selected verification level.",
    "hours_outside_day": "Opening intervals do not fit in the planning window.",
    "hours_stale": "Opening evidence is stale.",
    "hours_conflicting": "Available opening evidence conflicts.",
    "duration_unknown": "A visit duration could not be determined.",
    "unreachable": "A required travel leg is unavailable.",
    "travel_unknown": "Travel evidence is missing for a required connection.",
    "insufficient_time": "Insufficient time within the requested window.",
    "timezone_unavailable": "The destination time zone is unsupported for this date.",
    "unsupported_constraint": "The requested constraint is unavailable.",
    "solver_unresolved": "The optimizer could not establish a route.",
    "not_selected": "Did not appear in the returned schedule.",
}
VALID_ROUTES = {"feasible", "feasible_under_assumptions", "provisional"}


def clock(value) -> str:
    return f"{value // 60:02d}:{value % 60:02d}" if type(value) is int and 0 <= value <= 1440 else "Time unavailable"


def duration(minutes) -> str:
    if type(minutes) is not int or minutes < 0:
        return "Duration unavailable"
    hours, remainder = divmod(minutes, 60)
    return f"{hours} h {remainder} min" if hours and remainder else f"{hours} h" if hours else f"{remainder} min"


def day_segments(day: dict) -> list[tuple[int, int, str, dict]]:
    events = [(leg["depart"], leg["arrive"], "Travel", leg) for leg in day.get("legs", [])]
    events.extend((item["visit"]["start"], item["visit"]["end"], "Visit", item) for item in day.get("visits", []))
    for kind, key in (("Waiting", "waiting"), ("Fixed break", "breaks")):
        events.extend((item["start"], item["end"], kind, item) for item in day.get(key, []))
    rank = {"Travel": 0, "Visit": 1, "Fixed break": 2, "Waiting": 3}
    return sorted(events, key=lambda event: (event[0], event[1], rank[event[2]]))


def _anchor(value: dict | None) -> str:
    point = coordinates(value)
    return f"{point[1]:.5f}, {point[0]:.5f}" if point else "Coordinates unavailable"


def _interest_labels(values) -> str:
    return ", ".join(interest_label(item) for item in sorted(set(values) & INTERESTS.keys()))


def _render_day(day: dict, places: dict, categories: dict) -> None:
    def name(ref):
        if ref == day.get("start_ref") == day.get("end_ref"):
            return "Shared day anchor"
        if ref == day.get("start_ref"):
            return "Start anchor"
        if ref == day.get("end_ref"):
            return "End anchor"
        return places.get(ref, {}).get("name") or "Attraction"

    with st.container(border=True):
        st.subheader(day_label(day["date"]))
        st.text(f'{clock(day["elapsed"]["start"])} · Start · {_anchor(day.get("start_location"))}')
        if not day.get("visits"):
            st.caption("No attraction visits are scheduled for this day.")
        # Place the anchor arrival among fixed breaks that may occur afterward.
        events = day_segments(day)
        events.append((day["end_arrival"], day["end_arrival"], "End", {}))
        for start, end, kind, item in sorted(events, key=lambda event: (event[0], event[1], event[2] == "End")):
            if kind == "End":
                st.text(f'{clock(start)} · End anchor arrival · {_anchor(day.get("end_location"))}')
                continue
            times = f"{clock(start)}–{clock(end)}"
            if kind == "Visit":
                poi = places.get(item["poi_id"], {})
                st.text(f'{times} · {item["order"]}. {poi.get("name") or "Attraction"}')
                category = categories.get(poi.get("category"), poi.get("category") or "Uncategorized")
                st.caption(f'{category} · Arrive {clock(item["arrival"])} · {duration(end - start)} '
                           f'({BASIS.get(item.get("duration_basis"), "Basis unavailable")}) · Opening hours '
                           f'{OPENING.get(item.get("opening_status"), "Unknown")}')
                matches = _interest_labels(poi.get("matched_interests") or [])
                score = poi.get("recommendation_score")
                details = [f"Algorithmic match score {score:.1f}/100"] if type(score) in (int, float) else []
                if matches:
                    details.append(f"Matches {matches}")
                if details:
                    st.caption(" · ".join(details))
            elif kind == "Travel":
                st.text(f'{times} · Travel · {name(item["origin"])} → {name(item["destination"])}')
                st.caption(f'{duration(end - start)} · {BASIS.get(item.get("basis"), "Basis unavailable")}')
            else:
                st.text(f"{times} · {kind} · {duration(end - start)}")
        st.caption(f'{duration(day.get("unused_minutes"))} unused at the end of the planning day.')


def show_route(proposal: dict, categories: dict, names: dict, key: str, *, interests=(), saved=False) -> None:
    outcome = proposal.get("outcome")
    schedules = proposal.get("schedules") or []
    for message in dict.fromkeys(proposal.get("warnings", [])):
        st.warning(message)
    if outcome not in VALID_ROUTES or not schedules:
        st.warning(OUTCOMES.get(outcome, "No usable itinerary was returned."))
        st.caption("Review mandatory stops, evidence requirements and daily windows before generating again.")
    else:
        destination = proposal.get("destination") or {}
        st.subheader(OUTCOMES[outcome])
        st.text(f'{destination.get("name", "Destination")} · {destination.get("timezone", "Local time zone unavailable")}')
        cols = st.columns(3)
        cols[0].metric("Planning days", len(schedules))
        cols[1].metric("Scheduled visits", proposal.get("selected_visit_count", 0))
        cols[2].metric("Travel", duration(proposal.get("travel_minutes")))
        st.caption(" · ".join(f"{label} {duration(proposal.get(field))}" for label, field in
                              (("Visits", "visit_minutes"), ("Waiting", "waiting_minutes"), ("Breaks", "break_minutes"))))
    mandatory = proposal.get("mandatory_poi_ids") or []
    if mandatory:
        st.caption(f'{len(proposal.get("mandatory_satisfied", []))} of {len(mandatory)} must-visit attractions scheduled.')
    issues = [item for item in proposal.get("omitted", [])
              if item.get("poi_id") in mandatory or item.get("code") != "not_selected"]
    if issues:
        with st.expander("Planning issues", expanded=not schedules):
            for item in issues:
                poi_id = item.get("poi_id")
                label = names.get(poi_id) or (poi_id if poi_id else "Route")
                st.text(f'{label} · {ISSUES.get(item.get("code"), "Unavailable for these planning inputs.")}')
    if not schedules or outcome not in VALID_ROUTES:
        return
    places = {item["poi_id"]: item for item in proposal.get("selected", [])}
    covered = _interest_labels(value for poi in places.values() for value in poi.get("matched_interests", []))
    requested = _interest_labels(interests)
    if requested and not saved:
        st.caption(f"Requested interests · {requested}")
    if covered:
        st.caption(f"Interests matched by scheduled attractions · {covered}")
    for message in dict.fromkeys(proposal.get("assumptions", [])):
        st.caption(message)
    hybrid = proposal.get("hybrid") or {}
    algorithms = {"cp_sat": "CP-SAT", "greedy": "Greedy fallback"}
    if hybrid.get("selected_algorithm") in algorithms:
        st.caption(f'Hybrid optimization · {algorithms[hybrid["selected_algorithm"]]}')
    with st.expander("Optimizer details"):
        if hybrid.get("modeled_optimality"):
            st.caption("Optimal for the modeled inputs.")
        st.text(f'Optimization objective · {proposal.get("objective", "Unavailable")} points')
        for engine, label in (("greedy", "Greedy"), ("cp_sat", "CP-SAT")):
            if hybrid.get(engine, {}).get("objective") is not None:
                st.text(f'{label} objective · {hybrid[engine]["objective"]} points')
        raw = proposal.get("diagnostics") or {}
        if raw:
            st.text(f'CP-SAT status · {raw.get("status", "Unavailable")}')
            if raw.get("best_bound") is not None:
                st.text(f'Best bound · {raw["best_bound"]}')
            st.text(f'Greedy hint supplied · {"Yes" if raw.get("hint_supplied") else "No"}')
        if type(hybrid.get("computation_seconds")) in (float, int):
            st.text(f'Computation · {hybrid["computation_seconds"]:.2f} s')
    show_map(proposal, key)
    for day in schedules:
        _render_day(day, places, categories)


def saved_clock(value: str | None) -> str:
    return value[:5] if isinstance(value, str) and re.fullmatch(r"[0-2]\d:[0-5]\d(?::[0-5]\d(?:\.\d+)?)?", value) else ""


def show_version(version: dict, categories: dict, key: str) -> None:
    st.subheader(f'Version {version["version_number"]} · {version["status"].title()}')
    snapshot = version.get("plan_snapshot")
    if isinstance(snapshot, dict) and isinstance(snapshot.get("proposal"), dict):
        st.caption("Saved route and operational assumptions at approval. Review venue hours before travel.")
        show_route(snapshot["proposal"], categories, {}, key, saved=True)
        return
    if snapshot is not None:
        st.info("This snapshot format is unavailable. Saved attraction items are listed below.")
    else:
        st.caption("Manual itinerary · Timing appears when it exists in the saved record.")
    days = defaultdict(list)
    for item in version.get("items", []):
        days[item.get("day", {}).get("trip_date") or "Date unavailable"].append(item)
    if not days:
        st.info("This version has no saved attractions.")
    for day, items in days.items():
        st.text(day_label(day))
        for item in items:
            start, end = saved_clock(item.get("planned_start")), saved_clock(item.get("planned_end"))
            timing = f" · {start}–{end}" if start and end else ""
            st.text(f'{item["position"]}. {item.get("poi", {}).get("name") or "Attraction"}{timing}')
