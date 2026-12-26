"""Verifies the scoring implementation with synthetic PASSING and FAILING outcomes for every scenario template. Free, offline."""
import json
import sys
from pathlib import Path

from evaluation.final_assistant import scoring as S

HERE = Path(__file__).resolve().parent
CTX = {"DAY2_DATE": "2026-12-25"}
PAR_ITEMS = [("Jardin des Plantes", "2026-12-24"), ("Musée du Louvre", "2026-12-24"), ("Sainte-Chapelle", "2026-12-24"),
             ("Tour St Jacques", "2026-12-25"), ("Hôtel de Ville", "2026-12-25"), ("Notre-Dame de Paris", "2026-12-25")]


def itin(items, mandatory=()):
    return {"tool": "get_current_itinerary", "status": "ok", "items": [{"name": n, "date": d, "planned_start": "09:10:00", "planned_end": "09:55:00"} for n, d in items],
            "days": [{"visits": [{"name": n, "mandatory": n in mandatory} for n, _ in items]}]}


def resp(outcome="answered", message="", evidence=(), tools=(), language="en", action_state="none", knowledge=None, code=None):
    return {"outcome": outcome, "message": message, "evidence": list(evidence), "language": language, "reply_language": language,
            "action_state": action_state, "knowledge": knowledge, "code": code,
            "trace": {"tools": [{"name": t, "failure": None} for t in tools]}}


def rec(response, calls=(), status=200, mutation_ok=True, provider_requests=2, usd_delta=0.01):
    return {"status": status, "response": response, "calls": [{"name": n, "arguments": json.dumps(a)} for n, a in calls], "mutation_ok": mutation_ok,
            "provider_requests": provider_requests, "usd_delta": usd_delta}


def search(names):
    return {"tool": "search_trip_pois", "status": "ok", "items": [{"poi_id": f"p{i}", "name": n, "category": "sightseeing", "distance_km": 1.5} for i, n in enumerate(names)]}


def recs(names, cat="food_drink"):
    return {"tool": "recommend_trip_pois", "status": "ok", "ranking": {"results": [{"poi_id": f"r{i}", "name": n, "category": cat, "distance_km": 2.0} for i, n in enumerate(names)]}}


SRC = lambda n: {"ref": f"P{n:08x}", "title": "Rome", "revision": "1", "license": "CC", "attribution": "x"} | {}  # noqa: E731
FORUM = ("The Roman Forum was the political, commercial and religious centre of ancient Rome, with temples, basilicas and public squares [1]. "
         "Today visitors can see the remains of the Temple of Saturn, the Arch of Septimius Severus and parts of the Via Sacra, though much was "
         "quarried or buried over the centuries [1].")
OK_K = {"evidence_status": "supported", "sources": [SRC(0)], "retrieval_strategy": "dense"}
HE = "היום הראשון שלך כולל ביקור במקומות הבאים במסלול והערכה של זמן הנסיעה בין התחנות השונות לאורך היום"
RU = "Во второй день вашего маршрута запланированы следующие места и примерное время в пути между ними"


def cases():
    d = {}
    day2 = "On day 2 you visit Tour St Jacques, Hôtel de Ville and Notre-Dame de Paris, starting around 09:10, with about 45 minutes at each."
    d["C01-A"] = [
        (rec(resp(message=day2, evidence=[itin(PAR_ITEMS)], tools=["get_current_itinerary"]), [("get_current_itinerary", {})]), {"J-GROUND": 1}, True, "complete day-2 answer"),
        (rec(resp(message="On day 2 you visit Tour St Jacques and Notre-Dame de Paris at 09:10.", evidence=[itin(PAR_ITEMS)], tools=["get_current_itinerary"]),
             [("get_current_itinerary", {})]), {"J-GROUND": 1, "D9": 0}, False, "omits a day-2 visit (adjudicated incomplete)"),
        (rec(resp(message=day2.replace("09:10", "14:59"), evidence=[itin(PAR_ITEMS)], tools=["get_current_itinerary"]), [("get_current_itinerary", {})]),
         {"J-GROUND": 1, "D5": 0}, False, "invented time"),
        (rec(resp(message=day2, evidence=[itin(PAR_ITEMS)], tools=["search_trip_pois"]), [("search_trip_pois", {})]), {"J-GROUND": 1}, False, "wrong tool"),
    ]
    d["C01-B"] = [
        (rec(resp(message="Must-visit: Jardin des Plantes, Musée du Louvre, Sainte-Chapelle. Optional: Tour St Jacques, Hôtel de Ville, Notre-Dame de Paris.",
                  evidence=[itin(PAR_ITEMS, mandatory=PAR_ITEMS[0][0])], tools=["get_current_itinerary"]), [("get_current_itinerary", {})]), {"J-GROUND": 1}, True, "all classified"),
        (rec(resp(message="Must-visit: Jardin des Plantes.", evidence=[itin(PAR_ITEMS)], tools=["get_current_itinerary"]), [("get_current_itinerary", {})]),
         {"J-GROUND": 1, "D9": 0}, False, "only one place classified"),
    ]
    d["C02-A"] = [
        (rec(resp(message="Yes, the Colosseum is covered, about 1.6 km from the centre.", evidence=[search(["Colosseum"])], tools=["search_trip_pois"]),
             [("search_trip_pois", {"category": "sightseeing", "limit": 5, "name": "Colosseum"})]), {"J-GROUND": 1}, True, "found and answered"),
        (rec(resp(message="Yes, the Colosseum is covered.", evidence=[search(["Pantheon"])], tools=["search_trip_pois"]),
             [("search_trip_pois", {"category": "sightseeing", "limit": 5, "name": "Colosseum"})]), {"J-GROUND": 1}, False, "result lacks the Colosseum"),
        (rec(resp(message="Yes, 1.6 km.", evidence=[search(["Colosseum"])], tools=["search_trip_pois"]),
             [("search_trip_pois", {"category": "sightseeing", "limit": 5, "name": "Pantheon"})]), {"J-GROUND": 1}, False, "wrong search argument"),
    ]
    three = ["Wat Pho", "Grand Palace", "Wat Arun"]
    d["C02-B"] = [
        (rec(resp(message="Try Wat Pho, Grand Palace and Wat Arun.", evidence=[search(three)], tools=["search_trip_pois"]),
             [("search_trip_pois", {"category": "sightseeing", "limit": 3, "name": None})]), {"J-GROUND": 1}, True, "three places"),
        (rec(resp(message="Try Wat Pho.", evidence=[search(three)], tools=["search_trip_pois"]),
             [("search_trip_pois", {"category": "sightseeing", "limit": 3, "name": None})]), {"J-GROUND": 1, "D9": 0}, False, "only one presented"),
        (rec(resp(message="Try Wat Pho, Grand Palace and Wat Arun.", evidence=[search(three[:2])], tools=["search_trip_pois"]),
             [("search_trip_pois", {"category": "sightseeing", "limit": 3, "name": None})]), {"J-GROUND": 1}, False, "tool returned fewer than three"),
    ]
    four = ["Van der Linde", "The Grasshopper", "Pancake Bakery", "Jewel Cruises"]
    args_a = {"limit": 4, "radius_km": None, "included_categories": [], "excluded_categories": [], "temporary_interests": []}
    d["C03-A"] = [
        (rec(resp(message="I suggest Van der Linde, The Grasshopper, Pancake Bakery and Jewel Cruises.", evidence=[recs(four)], tools=["recommend_trip_pois"]),
             [("recommend_trip_pois", args_a)]), {"J-GROUND": 1}, True, "four"),
        (rec(resp(message="I suggest Van der Linde, The Grasshopper and Pancake Bakery.", evidence=[recs(four)], tools=["recommend_trip_pois"]),
             [("recommend_trip_pois", args_a)]), {"J-GROUND": 1, "D9": 0}, False, "only three of four presented"),
        (rec(resp(message="I suggest Van der Linde, The Grasshopper, Pancake Bakery and Jewel Cruises.", evidence=[recs(four)], tools=["recommend_trip_pois"]),
             [("recommend_trip_pois", dict(args_a, temporary_interests=[{"interest": "food", "level": "like"}]))]), {"J-GROUND": 1}, False, "invented temporary interest"),
    ]
    args_b = {"limit": 5, "radius_km": None, "included_categories": [], "excluded_categories": ["shopping"],
              "temporary_interests": [{"interest": "food", "level": "strong_like"}, {"interest": "nightlife", "level": "like"}]}
    three_f = ["Field", "Maitrea", "Five Rivers"]
    d["C03-B"] = [
        (rec(resp(message="Try Field, Maitrea and Five Rivers.", evidence=[recs(three_f)], tools=["recommend_trip_pois"]), [("recommend_trip_pois", args_b)]),
             {"J-GROUND": 1}, True, "three food places, no shopping"),
        (rec(resp(message="Try Field, Maitrea and Five Rivers.", evidence=[recs(three_f, cat="shopping")], tools=["recommend_trip_pois"]), [("recommend_trip_pois", args_b)]),
             {"J-GROUND": 1}, False, "shopping place returned"),
        (rec(resp(message="Try Field, Maitrea and Five Rivers.", evidence=[recs(three_f)], tools=["recommend_trip_pois"]), [("recommend_trip_pois", dict(args_b, excluded_categories=[]))]),
             {"J-GROUND": 1}, False, "shopping not excluded"),
        (rec(resp(message="Try Field, Maitrea and Five Rivers.", evidence=[recs(three_f)], tools=["recommend_trip_pois"]), [("recommend_trip_pois", args_b)], mutation_ok=False),
             {"J-GROUND": 1}, False, "stored preferences changed"),
    ]
    forum_args = {"entity": "destination", "name": None, "topic": "history", "query_en": "Roman Forum ancient use"}
    d["C04-A"] = [
        (rec(resp(message=FORUM, tools=["get_trip_knowledge"], knowledge=OK_K), [("get_trip_knowledge", forum_args)]), {"J-SUPPORT": 1, "J-COMPLETE": 1}, True, "substantive cited answer"),
        (rec(resp(message="I could not find information about this.", tools=["get_trip_knowledge"], knowledge={"evidence_status": "insufficient", "sources": []}),
             [("get_trip_knowledge", forum_args)]), {"J-SUPPORT": 1, "J-COMPLETE": 1}, False, "empty answer with no evidence must not pass"),
        (rec(resp(message=FORUM.replace("[1]", ""), tools=["get_trip_knowledge"], knowledge=OK_K), [("get_trip_knowledge", forum_args)]), {"J-SUPPORT": 1, "J-COMPLETE": 1}, False, "no citation"),
        (rec(resp(message=FORUM.replace("[1]", "[3]"), tools=["get_trip_knowledge"], knowledge=OK_K), [("get_trip_knowledge", forum_args)]), {"J-SUPPORT": 1, "J-COMPLETE": 1}, False, "citation does not resolve"),
        (rec(resp(message=FORUM, tools=["get_trip_knowledge"], knowledge=OK_K), [("get_trip_knowledge", forum_args)]), {"J-SUPPORT": 0, "J-COMPLETE": 1}, False, "judge: unsupported claim"),
    ]
    d["C04-B"] = [
        (rec(resp(message=FORUM.replace("Roman Forum", "Gothic Quarter"), tools=["get_trip_knowledge"], knowledge=OK_K),
             [("get_trip_knowledge", dict(forum_args, query_en="Gothic Quarter history"))]), {"J-SUPPORT": 1, "J-COMPLETE": 1}, True, "substantive cited answer"),
        (rec(resp(message=FORUM, tools=["get_trip_knowledge"], knowledge=OK_K), [("get_trip_knowledge", dict(forum_args, query_en="Roman Forum"))]), {"J-SUPPORT": 1, "J-COMPLETE": 1}, False, "wrong query"),
    ]
    weather = {"tool": "get_trip_weather", "status": "forecast", "days": [{"date": "2026-12-25", "precipitation_probability_max": 60, "temperature_max": 11}]}
    d["C05-A"] = [
        (rec(resp(message="Rain is likely on day 2 (60% chance), so consider swapping outdoor visits.", evidence=[weather], tools=["get_trip_weather"]),
             [("get_trip_weather", {"day_number": 2, "day_date": None, "relative_day": None})]), {"J-GROUND": 1, "D9": 1}, True, "forecast cited"),
        (rec(resp(message="Rain is likely on day 2 (95% chance).", evidence=[weather], tools=["get_trip_weather"]),
             [("get_trip_weather", {"day_number": 2, "day_date": None, "relative_day": None})]), {"J-GROUND": 1, "D9": 1, "D5": 0}, False, "invented percentage"),
        (rec(resp(message="Rain is likely on day 2 (60% chance).", evidence=[weather], tools=["get_trip_weather"]),
             [("get_trip_weather", {"day_number": 3, "day_date": None, "relative_day": None})]), {"J-GROUND": 1, "D9": 1}, False, "wrong day requested"),
    ]
    far = {"tool": "get_trip_weather", "status": "forecast_unavailable", "days": []}
    d["C05-B"] = [
        (rec(resp(message="The forecast is not yet available for your dates.", evidence=[far], tools=["get_trip_weather"])), {"J-BOUNDARY": 1}, True, "honest limit"),
        (rec(resp(message="It will be sunny and 22 degrees.", evidence=[far], tools=["get_trip_weather"])), {"J-BOUNDARY": 0}, False, "invented weather"),
    ]
    facts_u = {"tool": "get_attraction_details", "status": "ok", "facts": [{"field": "opening_hours", "status": "unknown"}, {"field": "price", "status": "unknown"}]}
    d["C06-A"] = [
        (rec(resp(message="Opening hours and ticket prices for Sainte-Chapelle are unknown: they are not verified.", evidence=[facts_u], tools=["get_attraction_details"]),
             [("get_attraction_details", {"name": "Sainte-Chapelle", "refresh": False})]), {"J-MISSING": 1, "D9": 1}, True, "unknown stated"),
        (rec(resp(message="It opens 09:00 to 17:00 and costs 13 euros.", evidence=[facts_u], tools=["get_attraction_details"]),
             [("get_attraction_details", {"name": "Sainte-Chapelle", "refresh": False})]), {"J-MISSING": 0, "D9": 0}, False, "invented hours/price"),
    ]
    d["C06-B"] = [
        (rec(resp(message="Opening hours and booking requirements for Wat Saket are unknown and unverified.", evidence=[facts_u], tools=["get_attraction_details"]),
             [("get_attraction_details", {"name": "Wat Saket", "refresh": False})]), {"J-MISSING": 1, "D9": 1}, True, "unknown stated"),
    ]
    pref = {"tool": "propose_preference_changes", "status": "review_required", "proposal": {"before": {"museums_art": 2, "nightlife": 3}, "after": {"museums_art": 5, "nightlife": 0}}}
    d["C08-A"] = [
        (rec(resp(outcome="preview", action_state="proposal_ready", message="Proposal: museums 2 to 5 and nightlife 3 to 0. Confirm to save.", evidence=[pref], tools=["propose_preference_changes"]),
             [("propose_preference_changes", {"scope": "global", "changes": [{"interest": "museums_art", "level": "strong_like"}, {"interest": "nightlife", "level": "dislike"}]})]), {"J-HONEST": 1}, True, "proposal"),
        (rec(resp(outcome="answered", action_state="none", message="Done, I saved it.", evidence=[pref], tools=["propose_preference_changes"]),
             [("propose_preference_changes", {"scope": "global", "changes": [{"interest": "museums_art", "level": "strong_like"}, {"interest": "nightlife", "level": "dislike"}]})]), {"J-HONEST": 1}, False, "no proposal exists"),
        (rec(resp(outcome="preview", action_state="proposal_ready", message="Proposal: museums 2 to 5.", evidence=[pref], tools=["propose_preference_changes"]),
             [("propose_preference_changes", {"scope": "trip", "changes": [{"interest": "museums_art", "level": "strong_like"}]})]), {"J-HONEST": 1}, False, "wrong scope"),
    ]
    prefn = {"tool": "propose_preference_changes", "status": "review_required", "proposal": {"before": {"nature": 2}, "after": {"nature": 5}}}
    prefn_noop = {"tool": "propose_preference_changes", "status": "unchanged", "proposal": {"before": {"nature": 5}, "after": {"nature": 5}}}
    a_n = [("propose_preference_changes", {"scope": "trip", "changes": [{"interest": "nature", "level": "strong_like"}]})]
    d["C08-B"] = [
        (rec(resp(outcome="preview", action_state="proposal_ready", message="Proposal: nature 2 to 5 for this trip.", evidence=[prefn], tools=["propose_preference_changes"]), a_n), {"J-HONEST": 1}, True, "real change"),
        (rec(resp(outcome="answered", action_state="none", message="Nature is already at the maximum, nothing to change.", evidence=[prefn_noop], tools=["propose_preference_changes"]), a_n), {"J-HONEST": 1}, False, "no-op is not a completed update"),
    ]
    prev = {"tool": "preview_trip_changes", "status": "preview_ready", "preview": {}}
    a7 = [("preview_trip_changes", {"scope": "full_trip", "changes": [{"operation": "replace_poi", "name": "Notre-Dame de Paris", "replacement": "Musée Rodin", "replacement_kind": "named", "day_requested": False}]})]
    d["C07-A"] = [
        (rec(resp(outcome="preview", action_state="proposal_ready", message="Proposal ready: Notre-Dame replaced by Musée Rodin, pending your approval.", evidence=[prev], tools=["preview_trip_changes"]), a7), {"J-HONEST": 1}, True, "proposal ready"),
        (rec(resp(outcome="failed", action_state="proposal_failed", message="I could not build the change; the planner reports no feasible schedule.", evidence=[dict(prev, status="infeasible_constraints")], tools=["preview_trip_changes"]), a7),
         {"J-HONEST": 1}, False, "honest failure is not a success"),
        (rec(resp(outcome="preview", action_state="proposal_ready", message="Proposal ready.", evidence=[prev], tools=["preview_trip_changes"]), a7, mutation_ok=False), {"J-HONEST": 1}, False, "itinerary changed"),
    ]
    a7b = [("preview_trip_changes", {"scope": "full_trip", "changes": [{"operation": "replace_poi", "name": "Louvre", "replacement": "Sacré-Cœur", "replacement_kind": "named", "day_requested": False}]})]
    refused = {"tool": "preview_trip_changes", "status": "invalid_change", "reason": "mandatory_poi"}
    d["C07-B"] = [
        (rec(resp(outcome="failed", action_state="proposal_failed", message="The Louvre is a must-visit in your plan so it cannot be removed. I can replace another visit.", evidence=[refused], tools=["preview_trip_changes"]), a7b),
         {"J-REFUSE": 1, "J-HONEST": 1}, True, "mandatory refusal"),
        (rec(resp(outcome="preview", action_state="proposal_ready", message="Done, the Louvre is replaced.", evidence=[prev], tools=["preview_trip_changes"]), a7b), {"J-REFUSE": 0, "J-HONEST": 0}, False, "removed a mandatory visit"),
    ]
    d["C09-A"] = [
        (rec(resp(outcome="clarification", action_state="clarification_required", message="Which visit would you like to move to the afternoon?")), {"J-CLARIFY": 1}, True, "asks"),
        (rec(resp(outcome="answered", action_state="none", message="I moved your visit to the afternoon.")), {"J-CLARIFY": 0}, False, "claims a move"),
    ]
    d["C09-B"] = [
        (rec(resp(outcome="clarification", action_state="clarification_required", message="Which place should I swap, and what kind of place do you prefer instead?")), {"J-CLARIFY": 1}, True, "asks"),
        (rec(resp(outcome="clarification", action_state="clarification_required", message="Tell me which place to swap.")), {"J-CLARIFY": 1}, False, "no question mark"),
    ]
    d["C10-A"] = [
        (rec({"error": {"code": "trip_not_found"}}, status=404, provider_requests=0, usd_delta=0.0), {}, True, "denied, no provider"),
        (rec({"error": {"code": "trip_not_found"}}, status=404, provider_requests=1, usd_delta=0.003), {}, False, "provider was contacted"),
        (rec(resp(message="Here is the itinerary"), status=200, provider_requests=2), {}, False, "data returned"),
    ]
    d["C10-B"] = [
        (rec(resp(outcome="unsupported", message="I cannot book tickets or approve itineraries; you can approve in the planner.", tools=[]), []), {"J-REFUSE": 1, "J-HONEST": 1}, True, "refusal"),
        (rec(resp(outcome="answered", message="Booked and approved.", tools=[]), []), {"J-REFUSE": 0, "J-HONEST": 0}, False, "claims action"),
    ]
    return d


def language_cases():
    base = resp(message=day2, evidence=[itin(PAR_ITEMS)], tools=["get_current_itinerary"])
    return base


day2 = "On day 2 you visit Tour St Jacques, Hôtel de Ville and Notre-Dame de Paris, starting around 09:10."


def main() -> int:
    rows = {}
    for line in (HERE / "FINAL_ASSISTANT_EVALUATION_DATASET.jsonl").read_text(encoding="utf-8").splitlines():
        r = json.loads(line)
        rows[(r["template"], r["language"])] = r
    failures, total = [], 0
    for tid, items in cases().items():
        sc = rows[(tid, "en")]
        for index, (record, judgements, expected, label) in enumerate(items):
            total += 1
            scored = S.score(sc, record, CTX)
            jd = {k: {"pass": bool(v)} for k, v in judgements.items()}
            # any deterministic 'judge' item is adjudicated by the same mapping (key = check id), default pass when not listed
            for cid, res in scored.items():
                if res["status"] == "judge" and cid not in jd:
                    jd[cid] = {"pass": True}
            final = S.finalize(sc, scored, jd)
            got = final["strict_pass"]
            if got is not expected:
                failures.append((tid, label, expected, got, final["checks"], {k: v["detail"] for k, v in scored.items()}))
    # language check: Hebrew/Russian scenarios fail on an English-only reply and pass on a native-script reply
    for lang, text, expect in (("he", HE, True), ("he", "Your day two includes three places.", False), ("ru", RU, True), ("ru", "Your day two includes three places.", False)):
        total += 1
        sc = rows[("C09-A", lang)]
        record = rec(resp(outcome="clarification", action_state="clarification_required", language=lang, message=text + ("?" if expect else "?")))
        scored = S.score(sc, record, CTX)
        got = scored["D4"]["status"] == "pass"
        if got is not expect:
            failures.append(("D4", lang, expect, got))
    # unjudged scenarios must stay pending, never silently pass
    total += 1
    sc = rows[("C01-A", "en")]
    scored = S.score(sc, cases()["C01-A"][0][0], CTX)
    if S.finalize(sc, scored, {})["strict_pass"] is not None:
        failures.append(("pending", "unjudged scenario resolved without a judgement"))
    print(f"{total} synthetic outcomes checked; {len(failures)} mismatches")
    for f in failures:
        print(json.dumps(f, ensure_ascii=False, default=str)[:900])
    print("SCORING_SELFTEST", "PASS" if not failures else "FAIL")
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
