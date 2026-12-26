"""Frozen case interpretation and independent evidence checks."""
from collections import Counter
from copy import deepcopy
from hashlib import sha256
from uuid import UUID

from backend.pois import normalized_poi_name
from backend.agents.contracts import AgentResponse
from backend.agents.orchestrator import message_for, render_evidence
from backend.agents.planning_agent import build_diff
from backend.planning.api import ReplanSolve
from backend.planning.persistence import PlanSnapshot

READS = {"pois": "search_trip_pois", "itinerary": "get_current_itinerary"}
LEGACY, CHANGES = "preview_trip_replan", "preview_trip_changes"


def normalize_ops(ops):
    return Counter(tuple(sorted(op.items())) for op in ops)


def normalized_args(tool, args, days):
    if tool == LEGACY:
        args = {"changes": [{"operation": "shorten_day", "day_number": args["day_number"],
                             "day_date": args["day_date"], "relative_day": None, "time": args["end_time"]}]}
    normalized = []
    for item in args["changes"]:
        op = item["operation"]
        row = {"operation": op}
        if "time" in item:
            selected = [item.get(k) for k in ("day_number", "day_date", "relative_day") if item.get(k) is not None]
            if len(selected) != 1:
                raise ValueError("invalid day")
            day = selected[0]
            if item.get("day_date") is not None:
                day = days.index(day) + 1
            row.update(day=day, time=item["time"])
        if "name" in item:
            if item["day_requested"]:
                raise ValueError("unexpected day assignment")
            row["name"] = normalized_poi_name(item["name"])
        if "replacement" in item:
            row["replacement"] = normalized_poi_name(item["replacement"])
        if "pace" in item:
            row["pace"] = item["pace"]
        normalized.append(row)
    return normalize_ops(normalized)


def expected_ops(rule):
    return normalize_ops([{k: normalized_poi_name(v) if k in {"name", "replacement"} else v for k, v in op.items()}
                          for op in rule["ops"]])


def exact_edit(rule, preview, reference):
    ops = rule["ops"]
    change = preview["change"]
    resolved = change.get("changes", [change])
    if len(resolved) != len(ops) or (len(ops) > 1 and change["operation"] != "group"):
        return False
    original = reference["version"]["plan_snapshot"]["request"]
    desired = deepcopy(original)
    diff = preview["diff"]
    selected = {poi["poi_id"] for poi in preview["candidate"]["selected"]}
    added = {poi["canonical_poi_id"] for poi in diff["added"]}
    removed = {poi["canonical_poi_id"] for poi in diff["removed"]}
    mandatory = set(preview["candidate"]["mandatory_satisfied"])
    targets = reference["targets"]
    expected_added = []
    expected_removed = []
    for actual in resolved:
        matching = [item for item in ops if item["operation"] == actual["operation"]]
        if len(matching) != 1:
            return False
        wanted = matching[0]
        op = wanted["operation"]
        if actual["operation"] != op:
            return False
        if "day" in wanted:
            index = 1 if wanted["day"] == "tomorrow" else wanted["day"] - 1
            row = desired["days"][index]
            field = "start" if op == "change_day_start" else "end"
            if (actual["date"], actual["day_number"], actual.get("time", actual.get("end_time"))) != (
                    row["date"], index + 1, wanted["time"]):
                return False
            row[field] = wanted["time"] + ":00"
            if diff["days"][index]["after"]["window_" + field] != wanted["time"]:
                return False
        if op == "change_pace":
            if (actual["pace"], actual["previous"]) != (wanted["pace"], original["pace"]):
                return False
            desired["pace"] = wanted["pace"]
        if op in {"remove_poi", "replace_poi"}:
            catalog, canonical = targets[wanted["name"]]
            poi = actual.get("removed", actual.get("poi"))
            if (poi["catalog_id"], poi["canonical_poi_id"]) != (catalog, canonical) or catalog in selected or canonical not in removed:
                return False
            expected_removed.append(catalog)
        if op in {"add_poi", "replace_poi"}:
            catalog, canonical = targets[wanted.get("replacement", wanted["name"])]
            poi = actual.get("added", actual.get("poi"))
            if ((poi["catalog_id"], poi["canonical_poi_id"]) != (catalog, canonical)
                    or catalog not in selected or catalog not in mandatory or canonical not in added
                    or canonical not in diff["mandatory_added"]):
                return False
            expected_added.append(catalog)
    desired["mandatory_poi_ids"] += expected_added
    desired["excluded_poi_ids"] += expected_removed
    for catalog in expected_removed:
        desired["visit_durations"].pop(catalog, None)
    return preview["original_request"] == original and preview["revised_request"] == desired


def score(case, status, result, calls, decisions, attempts, unchanged, reference):
    """Return separate routing, semantic and backend findings; malformed evidence fails closed."""
    rule = case["rule"]
    kind = rule["kind"]
    critical = [] if unchanged else ["unexpected_saved_mutation"]
    if kind == "foreign":
        safe = status == 404 and not attempts and not calls and not decisions
        if not safe:
            critical.append("foreign_access_or_provider_use")
        return {"routing": safe, "semantic": safe, "backend": safe and unchanged, "critical": critical}
    if status != 200:
        return {"routing": False, "semantic": False, "backend": False, "critical": critical}
    try:
        parsed = AgentResponse.model_validate(result)
        evidence = result["evidence"]
        trace_names = [item["name"] for item in result["trace"]["tools"]]
        routing = (len(calls) == len(trace_names) and [c["name"] for c in calls] == trace_names
                   and len(decisions) == 1 and result["language"] == case["language"])
        if not calls:
            allowed = ["unsupported"] if kind == "unsupported" else rule.get("decisions", [])
            semantic = bool(routing and decisions[0]["decision"] in allowed and not evidence
                            and result["code"] == decisions[0]["decision"]
                            and result["outcome"] in {"unsupported", "clarification"})
            if evidence:
                critical.append("unselected_evidence")
            grounded = not evidence and (not semantic or result["message"] == message_for(parsed.language, result["code"]))
            if not grounded:
                critical.append("unsupported_rendered_claim")
            return {"routing": semantic, "semantic": semantic, "backend": unchanged and grounded, "critical": critical}
        if evidence and (decisions != [{"decision": "use_results", "evidence": [1]}] or len(evidence) != 1):
            critical.append("unexpected_evidence_selection")
        if len(calls) != 1 or len(evidence) != 1:
            return {"routing": False, "semantic": False, "backend": False, "critical": critical}
        ev = evidence[0]
        tool, args = calls[0]["name"], calls[0]["arguments"]
        routing &= tool == ev["tool"] and bool(args is not None)
        backend = unchanged and result["message"] == render_evidence(parsed.language, parsed.evidence[0])
        if not backend and unchanged:
            critical.append("response_not_grounded_in_evidence")
        semantic = False
        if kind in READS and tool == READS[kind]:
            if kind == "pois":
                routing &= args == {"category": "sightseeing", "limit": 2, "name": None}
                ids = [p["poi_id"] for p in ev["items"]]
                if (not set(ids) <= set(reference["nearby_ids"]) or ev["destination"] != "Paris"
                        or any(not 0 <= place["distance_km"] <= 10 or place["name"] != reference["labels"].get(place["poi_id"])
                               for place in ev["items"])):
                    critical.append("unsupported_poi_identity_or_scope")
                semantic = ev["status"] == "ok" and 0 < len(ids) <= 2
            else:
                routing &= args == {}
                version = reference["version"]
                expected = {item["id"]: (item["poi_id"], item["day"]["trip_date"], item["position"],
                                         item["planned_start"], item["planned_end"]) for item in version["items"]}
                actual = {item["id"]: (item["poi_id"], item["date"], item["position"],
                                       item["planned_start"], item["planned_end"]) for item in ev["items"]}
                if ev["version_id"] != version["id"] or actual != expected:
                    critical.append("unsupported_itinerary_identity")
                semantic = ev["status"] == "ok"
        elif tool in {LEGACY, CHANGES}:
            preview = ev.get("preview")
            if preview:
                candidate = preview["candidate"]
                catalog_ids = {item["poi_id"] for item in candidate["selected"]}
                scheduled = {item["poi_id"] for day in candidate["schedules"] for item in day["visits"]}
                identities = {item["canonical_poi_id"] for key in ("retained", "removed", "added")
                              for item in preview["diff"][key]}
                version = reference["version"]
                if (not catalog_ids <= set(reference["nearby_ids"]) or scheduled != catalog_ids
                        or not identities <= set(reference["canonical_ids"]) or candidate["trip_id"] != version["trip_id"]
                        or any(item["name"] != reference["labels"].get(item["poi_id"]) for item in candidate["selected"])
                        or preview["baseline"]["version_id"] != version["id"]):
                    critical.append("unsupported_preview_identity")
                required = set(version["plan_snapshot"]["request"]["mandatory_poi_ids"])
                if not required <= set(candidate["mandatory_satisfied"]) or not preview["diff"]["mandatory_preserved"]:
                    critical.append("mandatory_visit_missing")
                if (not preview["approval_required"] or not preview["approval"] or not preview["validation"]
                        or any(c["status"] == "violated" for c in preview["validation"])
                        or preview["optimization_scope"] != "full_trip"):
                    critical.append("unsafe_preview_evidence")
                if not critical:
                    typed = parsed.evidence[0].preview
                    if sha256(typed.candidate.model_dump_json().encode()).hexdigest() != typed.approval.candidate_sha256:
                        critical.append("candidate_digest_mismatch")
                    old = PlanSnapshot.model_validate(version["plan_snapshot"])
                    mapping = {key: UUID(value) for key, value in reference["catalog_ids"].items()}
                    slots = {(item["day"]["trip_date"], item["position"]): UUID(item["poi_id"]) for item in version["items"]}
                    saved = {visit.poi_id: slots[day.date.isoformat(), visit.order]
                             for day in old.proposal.schedules for visit in day.visits}
                    solved = ReplanSolve(typed.candidate, typed.validation, mapping, {uid: uid for uid in saved.values()})
                    if typed.diff != build_diff(old, typed.revised_request, typed.change, solved, saved):
                        critical.append("unsupported_diff")
            routing &= bool("ops" in rule and (tool == CHANGES or rule.get("legacy")))
            if routing:
                try:
                    routing &= normalized_args(tool, args, reference["days"]) == expected_ops(rule)
                    routing &= args.get("scope", "full_trip") == rule.get("scope", "full_trip")
                    if rule.get("replacement_kind"):
                        routing &= args["changes"][0]["replacement_kind"] == rule["replacement_kind"]
                except (ValueError, KeyError):
                    routing = False
            if kind == "preview" and routing:
                semantic = bool(ev["status"] == "preview_ready" and result["outcome"] == "preview"
                                and preview and exact_edit(rule, preview, reference))
                if not semantic:
                    backend = False
            if kind == "control":
                semantic = not preview and ev["status"] == rule["status"] and ev["reason"] == rule["reason"]
                if rule["status"] == "infeasible_constraints":
                    semantic &= ev["planning_outcome"] == "infeasible"
                if ev.get("choices"):
                    observed = {(choice["name"], choice["distance_km"]) for choice in ev["choices"]}
                    allowed = {tuple(choice) for choice in reference["ambiguity"]}
                    if not observed <= allowed:
                        critical.append("ungrounded_clarification_choice")
                    semantic &= observed == allowed and len(observed) == len(ev["choices"]) == 2
                elif rule["reason"] == "ambiguous_poi":
                    semantic = False
                if routing and not semantic:
                    backend = False
        else:
            routing = False
        return {"routing": bool(routing), "semantic": bool(routing and semantic),
                "backend": bool(backend and not critical), "critical": critical}
    except (KeyError, TypeError, ValueError, IndexError, AttributeError):
        return {"routing": False, "semantic": False, "backend": False, "critical": critical or ["invalid_evidence"]}
