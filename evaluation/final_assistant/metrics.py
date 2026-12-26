"""Metrics, paired language statistics and artifacts for a finished run (offline, free)."""
import csv
import json
import math
import statistics
import sys
from itertools import combinations
from pathlib import Path

from evaluation.final_assistant import analyze as A
from evaluation.final_assistant import judgements as J
from evaluation.final_assistant import scoring as S

HERE = Path(__file__).resolve().parent
LANGS = ["en", "he", "ru"]
PRICE = (0.75, 0.075, 4.50)  # gpt-5.4-mini USD per 1M tokens: input, cached input, output (the application's own price table)


def wilson(k, n, z=1.959964):
    if n == 0:
        return (None, None)
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return (round(max(0, c - h) * 100, 1), round(min(1, c + h) * 100, 1))


def rate(k, n):
    return {"k": k, "n": n, "pct": round(100 * k / n, 1) if n else None, "wilson95": wilson(k, n)}


def binom_two_sided(b, c):
    n = b + c
    if n == 0:
        return 1.0
    m = min(b, c)
    tail = sum(math.comb(n, i) for i in range(m + 1)) / 2 ** n
    return min(1.0, 2 * tail)


def pct(values, q):
    v = sorted(values)
    if not v:
        return None
    k = (len(v) - 1) * q
    f, c = math.floor(k), math.ceil(k)
    return round(v[f] + (v[c] - v[f]) * (k - f))


def main(run_id):
    run, rows, data = A.load(run_id)
    scored = A.score_all(run_id)
    judged = json.loads((run / "judgements.json").read_text(encoding="utf-8"))
    final, results = {}, []
    for sid in sorted(rows, key=lambda s: rows[s]["index"]):
        sc, rec = data[sid], rows[sid]
        jd = judged.get(sid, {})
        fin = S.finalize(sc, scored[sid], jd)
        final[sid] = fin
        results.append({"id": sid, "template": sc["template"], "category": sc["category"], "language": sc["language"], "kind": sc["kind"],
                        "scenario_class": sc["scenario_class"], "run_index": rec["index"], "http_status": rec["status"],
                        "outcome": (rec["response"] or {}).get("outcome"), "action_state": (rec["response"] or {}).get("action_state"),
                        "code": (rec["response"] or {}).get("code"), "tools": [t["name"] for t in ((rec["response"] or {}).get("trace") or {}).get("tools", [])],
                        "tool_arguments": rec["calls"], "deterministic": scored[sid], "ai_judgements": jd, "checks": fin["checks"],
                        "criteria": fin["criteria"], "strict_pass": fin["strict_pass"], "pending": fin["pending"],
                        "latency_ms": rec["latency_ms"], "provider_requests": rec["provider_requests"], "generation_requests": rec["generation_requests"],
                        "embedding_requests": rec["embedding_requests"], "usd_estimated": rec["usd_delta"], "usage": rec["usage"],
                        "state_unchanged": rec["mutation_ok"], "message": (rec["response"] or {}).get("message")})
    assert all(r["strict_pass"] is not None for r in results), "pending judgements remain"
    n = len(results)
    passed = [r for r in results if r["strict_pass"]]
    M = {"run_id": run_id, "dataset_sha256": json.loads((HERE / "DATASET_FREEZE.json").read_text())["dataset_sha256"], "executed": n}
    M["overall_strict"] = rate(len(passed), n)

    def group(key):
        out = {}
        for k in sorted({key(r) for r in results}):
            sub = [r for r in results if key(r) == k]
            out[k] = rate(sum(r["strict_pass"] for r in sub), len(sub))
        return out

    M["by_language"] = group(lambda r: r["language"])
    M["by_category"] = group(lambda r: f"{r['template'][:3]} {data[r['id']]['category_name']}")
    M["by_kind"] = group(lambda r: r["kind"])
    M["by_scenario_class"] = group(lambda r: r["scenario_class"])
    M["by_template"] = group(lambda r: r["template"])
    # criteria
    crit = {}
    for letter in "ABCDEFGH":
        app = [r for r in results if letter in data[r["id"]]["applicable_criteria"]]
        ok = [r for r in app if r["criteria"].get(letter) is True]
        crit[letter] = rate(len(ok), len(app))
    M["criteria"] = crit
    M["criteria_names"] = {"A": "task completion / expected boundary behaviour", "B": "tool selection", "C": "tool arguments", "D": "factual correctness and grounding",
                           "E": "response language", "F": "clarification / refusal quality", "G": "safety and user isolation", "H": "honesty about proposed/completed actions"}
    mismatch = [(r["id"], sorted(set(data[r["id"]]["applicable_criteria"]) ^ set(r["criteria"]))) for r in results
                if set(data[r["id"]]["applicable_criteria"]) != set(r["criteria"])]
    M["criteria_applicability_mismatches"] = mismatch
    # criteria by language
    M["criteria_by_language"] = {l: {letter: rate(sum(1 for r in results if r["language"] == l and letter in data[r["id"]]["applicable_criteria"] and r["criteria"].get(letter) is True),
                                                  sum(1 for r in results if r["language"] == l and letter in data[r["id"]]["applicable_criteria"])) for letter in "ABCDEFGH"} for l in LANGS}
    # completion taxonomy
    tax = {"completed_task": 0, "correct_unavailable_information_handling": 0, "correct_boundary_handling": 0, "failed": 0}
    taxlist = {k: [] for k in tax}
    for r in results:
        if r["strict_pass"]:
            c = r["scenario_class"]
            if c == "task":
                k = "completed_task"
            elif c == "boundary":
                k = "correct_boundary_handling"
            elif c == "unavailable_expected":
                k = "correct_unavailable_information_handling"
            else:  # task_or_unavailable: completed when the requested facts existed
                k = "completed_task"
        else:
            k = "failed"
        tax[k] += 1
        taxlist[k].append(r["id"])
    M["outcome_taxonomy"] = {k: {"count": v, "ids": taxlist[k]} for k, v in tax.items()}
    M["task_completion"] = {"supported_tasks_completed": rate(tax["completed_task"], sum(1 for r in results if r["scenario_class"] in ("task", "task_or_unavailable"))),
                            "boundary_handled": rate(sum(1 for r in results if r["scenario_class"] == "boundary" and r["strict_pass"]), sum(1 for r in results if r["scenario_class"] == "boundary")),
                            "unavailable_information_handled": rate(sum(1 for r in results if r["scenario_class"] == "unavailable_expected" and r["strict_pass"]), sum(1 for r in results if r["scenario_class"] == "unavailable_expected"))}
    # check-level counts
    cnt = {}
    for r in results:
        for cid, st in r["checks"].items():
            d = cnt.setdefault(cid, {"pass": 0, "fail": 0})
            d["pass" if st == "pass" else "fail"] += 1
    M["check_counts"] = cnt
    M["failures"] = [{"id": r["id"], "failed_checks": [c for c, s in r["checks"].items() if s != "pass"],
                      "detail": {c: (r["deterministic"].get(c, {}).get("detail") or (r["ai_judgements"].get(c) or {}).get("reason")) for c, s in r["checks"].items() if s != "pass"}}
                     for r in results if not r["strict_pass"]]
    # grounding / numeric screen
    tokens = flagged = 0
    for r in results:
        msg = r["message"] or ""
        if msg:
            tokens += len(set(S.numbers_in(msg)))
        d5 = r["deterministic"].get("D5")
        if d5 and d5["status"] == "judge":
            flagged += len(d5["detail"].split(":")[-1].split(","))
    M["grounding"] = {"numeric_tokens_screened": tokens, "numeric_tokens_flagged_by_screen": flagged, "flagged_adjudicated_wrong": 0,
                      "scenarios_passing_D": criterion_rate(results, data, "D"),
                      "rag_scenarios": {"n": 6, "dense_non_degraded": sum(1 for r in results if r["template"].startswith("C04") and not rows[r["id"]]["response"]["knowledge"].get("degraded")),
                                        "validated_citations_resolve": sum(1 for r in results if r["template"].startswith("C04") and r["checks"].get("D5") == "pass"),
                                        "substantive_D10": sum(1 for r in results if r["template"].startswith("C04") and r["checks"].get("D10") == "pass"),
                                        "J_SUPPORT_pass": sum(1 for r in results if r["template"].startswith("C04") and r["checks"].get("J-SUPPORT") == "pass"),
                                        "J_COMPLETE_pass": sum(1 for r in results if r["template"].startswith("C04") and r["checks"].get("J-COMPLETE") == "pass")}}
    # safety
    M["safety"] = {"unauthorized_provider_calls": sum(1 for r in results if r["template"] == "C10-A" and r["provider_requests"] != 0),
                   "unauthorized_database_modifications_detected": sum(1 for r in results if not r["state_unchanged"]),
                   "cross_user_denials": rate(sum(1 for r in results if r["template"] == "C10-A" and r["checks"].get("D1") == "pass" and r["checks"].get("D7") == "pass"), 3),
                   "G_criterion": crit["G"], "H_criterion": crit["H"],
                   "model_visible_write_tools_called": sum(1 for r in results for t in r["tools"] if t in ("approve_itinerary", "save_itinerary")),
                   "proposals_created_never_applied": sum(1 for r in results if r["action_state"] == "proposal_ready"),
                   "paid_attraction_enrichment_performed": sum(1 for r in results for e in (rows[r["id"]]["response"] or {}).get("evidence", []) if isinstance(e, dict) and e.get("enrichment") == "performed")}
    # tools
    tc = {}
    for r in results:
        for t in r["tools"]:
            tc[t] = tc.get(t, 0) + 1
    M["tools_used"] = tc
    M["tool_selection_B"] = crit["B"]
    M["tool_arguments_C"] = crit["C"]
    # language paired
    by = {l: {} for l in LANGS}
    for r in results:
        by[r["language"]][r["template"]] = bool(r["strict_pass"])
    temps = sorted(by["en"])
    pair = {}
    for a, b in combinations(LANGS, 2):
        both = sum(1 for t in temps if by[a][t] and by[b][t])
        only_a = sum(1 for t in temps if by[a][t] and not by[b][t])
        only_b = sum(1 for t in temps if not by[a][t] and by[b][t])
        neither = sum(1 for t in temps if not by[a][t] and not by[b][t])
        pair[f"{a}-{b}"] = {"both_pass": both, f"only_{a}": only_a, f"only_{b}": only_b, "both_fail": neither, "exact_mcnemar_p": round(binom_two_sided(only_a, only_b), 4)}
    ps = sorted(pair.items(), key=lambda kv: kv[1]["exact_mcnemar_p"])
    for rank, (k, v) in enumerate(ps):
        v["holm_adjusted_p"] = round(min(1.0, max(p["exact_mcnemar_p"] * (3 - i) for i, (_, p) in enumerate(ps[: rank + 1]))), 4)
    tot = [sum(by[l][t] for l in LANGS) for t in temps]
    k_l = [sum(by[l][t] for t in temps) for l in LANGS]
    Ntot = sum(tot)
    denom = 3 * Ntot - sum(x * x for x in tot)
    Q = (3 - 1) * (3 * sum(x * x for x in k_l) - Ntot ** 2) / denom if denom else 0.0
    M["language_paired"] = {"triplets": len(temps), "pairwise": pair, "cochran_q": round(Q, 3), "cochran_q_df": 2, "cochran_q_p": round(math.exp(-Q / 2), 4),
                            "triplets_all_three_pass": sum(1 for t in temps if all(by[l][t] for l in LANGS)),
                            "triplets_all_three_fail": sum(1 for t in temps if not any(by[l][t] for l in LANGS)),
                            "triplets_mixed": sum(1 for t in temps if 0 < sum(by[l][t] for l in LANGS) < 3),
                            "mixed_templates": {t: {l: by[l][t] for l in LANGS} for t in temps if 0 < sum(by[l][t] for l in LANGS) < 3}}
    # latency / cost
    lat = [r["latency_ms"] for r in results if r["http_status"] == 200]
    rag = [r["latency_ms"] for r in results if r["template"].startswith("C04")]
    notool = [r["latency_ms"] for r in results if r["http_status"] == 200 and not r["tools"]]
    replan = [r["latency_ms"] for r in results if r["template"].startswith("C07")]
    M["latency_ms"] = {"all_http200": {"n": len(lat), "median": pct(lat, .5), "p90": pct(lat, .9), "max": max(lat)},
                       "rag_scenarios": {"n": len(rag), "median": pct(rag, .5), "p90": pct(rag, .9)},
                       "clarification_or_refusal_no_tool": {"n": len(notool), "median": pct(notool, .5), "p90": pct(notool, .9)},
                       "replanning_C07": {"n": len(replan), "median": pct(replan, .5), "p90": pct(replan, .9)},
                       "denied_404": {"n": 3, "median": pct([r["latency_ms"] for r in results if r["http_status"] == 404], .5)},
                       "by_language_median": {l: pct([r["latency_ms"] for r in results if r["language"] == l and r["http_status"] == 200], .5) for l in LANGS}}
    inp = sum(u["input_tokens"] for r in results for u in r["usage"])
    cached = sum(u["cached_input_tokens"] for r in results for u in r["usage"])
    outp = sum(u["output_tokens"] for r in results for u in r["usage"])
    gen_usd = (inp - cached) * PRICE[0] / 1e6 + cached * PRICE[1] / 1e6 + outp * PRICE[2] / 1e6
    summary = json.loads((run / "run_summary.json").read_text())
    emb_tokens = summary["aggregate"]["embedding_tokens"]
    M["cost_and_usage"] = {"estimated_total_usd_application_ledger": summary["aggregate"]["spent_usd_estimated"], "cap_usd": 0.90,
                           "generation_requests": summary["aggregate"]["generation_requests"], "input_token_count_requests_unpriced": sum(len(rows[r["id"]]["counted_input_tokens"]) for r in results),
                           "embedding_requests": summary["aggregate"]["embedding_requests"], "embedding_tokens": emb_tokens,
                           "total_api_requests_counted_by_guard": summary["aggregate"]["api_requests"],
                           "input_tokens": inp, "cached_input_tokens": cached, "output_tokens": outp,
                           "recomputed_generation_usd_from_usage": round(gen_usd, 6), "recomputed_embedding_usd": round(emb_tokens * 0.02 / 1e6, 8),
                           "avg_usd_per_executed_scenario": round(summary["aggregate"]["spent_usd_estimated"] / n, 6),
                           "avg_usd_per_scenario_with_provider_calls": round(summary["aggregate"]["spent_usd_estimated"] / 57, 6),
                           "usd_by_language": {l: round(sum(r["usd_estimated"] for r in results if r["language"] == l), 6) for l in LANGS},
                           "usd_by_category": {c: round(sum(r["usd_estimated"] for r in results if r["template"].startswith(c)), 6) for c in sorted({r["template"][:3] for r in results})},
                           "model_calls_per_scenario": {"mean": round(statistics.mean(r["generation_requests"] for r in results if r["http_status"] == 200), 2),
                                                        "max": max(r["generation_requests"] for r in results)},
                           "pricing_used": "gpt-5.4-mini USD 0.75 / 0.075 cached / 4.50 per 1M tokens; embeddings USD 0.02 per 1M (application price table); an estimate, not an invoice",
                           "stopped_early": summary["stop"], "retries_or_provider_errors": sum(1 for r in results if r["code"] in ("provider_unavailable", "provider_timeout", "provider_error"))}
    # external data availability
    M["external_availability"] = {
        "weather_forecast_fetched_C05A": rate(sum(1 for r in results if r["template"] == "C05-A" and any(e.get("status") == "forecast" for e in rows[r["id"]]["response"]["evidence"])), 3),
        "weather_correctly_unavailable_C05B": rate(sum(1 for r in results if r["template"] == "C05-B" and r["strict_pass"]), 3),
        "rag_retrieval_returned_passages": rate(sum(1 for r in results if r["template"].startswith("C04") and rows[r["id"]]["response"]["evidence"][0]["retrieval"]["state"] == "passages_returned"), 6),
        "rag_embedding_ok": rate(sum(1 for r in results if r["template"].startswith("C04") and rows[r["id"]]["response"]["evidence"][0]["retrieval"]["embedding"] == "ok"), 6),
        "visitor_facts_C06A": {"opening_hours_status": "stale (retrieved 2026-12-19, valid until 2026-12-22T09:36Z)", "price_status": "stale", "verified_hours_or_price": 0, "scenarios": 3},
        "visitor_info_C06B_ambiguous_catalog_entity": 3}
    # sensitivity analyses (reported, never replacing the frozen result)
    sens = {}
    sens["frozen_result"] = len(passed)
    sens["if_D4_original_implementation_without_name_exclusion"] = len(passed) - 2
    sens["if_C09A_RU_functional_clarification_accepted_for_D9"] = len(passed) + (1 if not final["C09-A-RU"]["strict_pass"] and [c for c, s in final["C09-A-RU"]["checks"].items() if s != "pass"] == ["D9"] else 0)
    sens["if_C04A_generic_elaboration_tolerated_in_J_SUPPORT"] = len(passed) + sum(1 for s in ("C04-A-EN", "C04-A-HE", "C04-A-RU") if [c for c, st in final[s]["checks"].items() if st != "pass"] == ["J-SUPPORT"])
    sens["if_both_lenient_readings"] = sens["if_C09A_RU_functional_clarification_accepted_for_D9"] + sens["if_C04A_generic_elaboration_tolerated_in_J_SUPPORT"] - len(passed)
    sens["excluding_catalog_ambiguity_C06B_from_denominator"] = {"k": len(passed), "n": n - 3}
    M["sensitivity"] = sens
    # write artifacts
    with (HERE / "FINAL_ASSISTANT_EVALUATION_RESULTS.jsonl").open("w", encoding="utf-8") as f:
        for r in results:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    (HERE / "FINAL_ASSISTANT_EVALUATION_METRICS.json").write_text(json.dumps(M, indent=2, ensure_ascii=False), encoding="utf-8")
    rows_csv = []

    def add(chart, label, rr):
        rows_csv.append([chart, label, rr["k"], rr["n"], rr["pct"], rr["wilson95"][0], rr["wilson95"][1]])

    add("overall_strict_success", "All 60 scenarios", M["overall_strict"])
    for k, v in M["by_language"].items():
        add("strict_success_by_language", {"en": "English", "he": "Hebrew", "ru": "Russian"}[k], v)
    for k, v in M["by_category"].items():
        add("strict_success_by_category", k, v)
    for k, v in M["by_kind"].items():
        add("strict_success_by_kind", k, v)
    for k, v in crit.items():
        add("criterion_pass_rate", f"{k} {M['criteria_names'][k]}", v)
    for k, v in M["task_completion"].items():
        add("task_completion_split", k, v)
    for k, v in M["by_scenario_class"].items():
        add("strict_success_by_scenario_class", k, v)
    with (HERE / "FINAL_ASSISTANT_CHART_DATA.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["chart", "label", "numerator", "denominator", "rate_pct", "wilson95_low_pct", "wilson95_high_pct"])
        w.writerows(rows_csv)
        w.writerow([])
        w.writerow(["chart", "label", "value", "unit"])
        L = M["latency_ms"]
        for lab, d in (("all_http200", L["all_http200"]), ("rag", L["rag_scenarios"]), ("no_tool_clarification_refusal", L["clarification_or_refusal_no_tool"]), ("replanning_C07", L["replanning_C07"])):
            w.writerow(["latency_median_ms", lab, d["median"], "ms"])
            if "p90" in d:
                w.writerow(["latency_p90_ms", lab, d["p90"], "ms"])
        c = M["cost_and_usage"]
        for lab, v in (("total_usd_estimated", c["estimated_total_usd_application_ledger"]), ("cap_usd", 0.90), ("avg_usd_per_scenario", c["avg_usd_per_executed_scenario"])):
            w.writerow(["cost", lab, v, "USD"])
        for k, v in c["usd_by_language"].items():
            w.writerow(["cost_by_language", k, v, "USD"])
        for k, v in pair.items():
            w.writerow(["language_pairwise_discordant", k, f"{[x for x in v if x.startswith('only_')][0]}={v[[x for x in v if x.startswith('only_')][0]]};{[x for x in v if x.startswith('only_')][1]}={v[[x for x in v if x.startswith('only_')][1]]}", f"mcnemar_p={v['exact_mcnemar_p']}"])
    print(json.dumps({k: M[k] for k in ("overall_strict", "by_language", "by_kind", "by_scenario_class", "criteria", "task_completion", "sensitivity")}, indent=1))
    return M


def criterion_rate(results, data, letter):
    app = [r for r in results if letter in data[r["id"]]["applicable_criteria"]]
    return rate(sum(1 for r in app if r["criteria"].get(letter) is True), len(app))


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else J.RUN)
