import json, sys
from evaluation.final_assistant import analyze as A, scoring as S
run_id, prefix = sys.argv[1], sys.argv[2:]
run, rows, data = A.load(run_id)
scored = A.score_all(run_id)
def short(e):
    t = e.get("tool")
    if t == "get_current_itinerary":
        return {"tool": t, "items": [(i["date"], i["planned_start"][:5], i["name"]) for i in e["items"]],
                "days": [[(v["name"], v.get("mandatory"), v.get("duration_minutes"), v.get("travel_from_previous_minutes")) for v in d.get("visits", [])] + [("load", d.get("load_percent"), d.get("travel_minutes"))] for d in e.get("days", [])]}
    if t == "recommend_trip_pois":
        return {"tool": t, "results": [(p["name"], p.get("category"), round(p["distance_km"], 2), p.get("matched_interests")) for p in (e.get("ranking") or {}).get("results", [])], "constraints": e.get("constraints"), "unavail": e.get("unavailable_facts")}
    if t == "search_trip_pois":
        return {"tool": t, "items": [(p["name"], p.get("category"), round(p["distance_km"], 2)) for p in e.get("items", [])]}
    return e
for sid in sorted(rows, key=lambda s: rows[s]["index"]):
    if not any(sid.startswith(p) for p in prefix): continue
    r, b = rows[sid], rows[sid]["response"]
    print("=" * 100); print(sid, "| PROMPT:", data[sid]["prompt"]); print("calls:", r["calls"])
    print("judge-needed:", [c for c in S.check_ids(data[sid]) if c.startswith("J-")], {k: v["detail"] for k, v in scored[sid].items() if v["status"] == "judge"})
    print("EVIDENCE:", json.dumps([short(e) for e in b.get("evidence", [])], ensure_ascii=False)[:2400])
    if b.get("knowledge"): print("KNOWLEDGE:", json.dumps({k: b["knowledge"].get(k) for k in ("evidence_status", "retrieval_strategy", "degraded", "currency")}), [s["title"] for s in b["knowledge"]["sources"]])
    print("MESSAGE:", b["message"])
