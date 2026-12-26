"""Stage 6.23C scoring per the frozen protocol (offline; reads recorded results only).

Inputs: cohort.json, run_all.json, labels.json (blinded single-reviewer AI-assisted judgements), pool_private.json.
Usage: python -m evaluation.stage_6_23.c_v1.score  -> results/scores.json
No thresholds are changed here; acceptance evaluation lives in ``acceptance`` and uses the frozen values only.
"""
import collections
import json
import random
import statistics
from pathlib import Path

from evaluation.stage_6_23 import metrics as M

HERE = Path(__file__).resolve().parent
R = HERE / "results"
STRATS = ("lexical", "dense", "hybrid")
LANGS = ("en", "he", "ru")
K = 10
BOOT_N, BOOT_SEED = 10000, 623
# Frozen thresholds (copied from protocol.json at scoring time and asserted equal below).
FROZEN = dict(hit10=0.85, recall10=0.70, mrr=0.60, freshness=0.90, lexical_p95_s=1.5, hybrid_p95_s=2.0, no_evidence_min=5)


def load():
    cohort = json.loads((HERE / "cohort.json").read_text("utf-8"))
    run = json.loads((R / "run_all.json").read_text("utf-8"))
    labels = json.loads((R / "labels.json").read_text("utf-8"))
    private = json.loads((R / "pool_private.json").read_text("utf-8"))
    protocol = json.loads((HERE / "protocol.json").read_text("utf-8"))
    return cohort, run, labels, private, protocol


def build_judgements(labels, private):
    grades, wrong, ts = {}, set(), {}
    for item, lab in labels.items():
        key = (private[item]["intent"], private[item]["passage_id"])
        grades[key] = lab["g"]
        if lab.get("w"):
            wrong.add(key)
        if "ts" in lab:
            ts[key] = bool(lab["ts"])
    return grades, wrong, ts


def mean(values):
    values = [v for v in values if v is not None]
    return sum(values) / len(values) if values else None


def ci(values, n=BOOT_N, seed=BOOT_SEED):
    """Percentile bootstrap CI of the mean over base intents."""
    values = list(values)
    if not values:
        return None
    rng = random.Random(seed)
    means = sorted(sum(values[rng.randrange(len(values))] for _ in values) / len(values) for _ in range(n))
    return [sum(values) / len(values), means[int(0.025 * n)], means[int(0.975 * n) - 1]]


def paired(a, b, n=BOOT_N, seed=BOOT_SEED):
    d = [x - y for x, y in zip(a, b)]
    if not d:
        return None
    rng = random.Random(seed)
    means = sorted(sum(d[rng.randrange(len(d))] for _ in d) / len(d) for _ in range(n))
    return [sum(d) / len(d), means[int(0.025 * n)], means[int(0.975 * n) - 1]]


def case_metrics(ranked, grades):
    strict = {p: (2 if g == 2 else 0) for p, g in grades.items()}
    relevant = {p for p, g in grades.items() if g >= 1}
    first = next((i for i, p in enumerate(ranked, 1) if grades.get(p, 0) >= 1), None)
    return dict(
        hit5=M.hit_at_k(ranked, grades, 5), hit10=M.hit_at_k(ranked, grades, K),
        mrr=M.reciprocal_rank(ranked, grades, K), recall10=M.pool_recall_at_k(ranked, grades, K),
        ndcg10=M.ndcg_at_k(ranked, grades, K),
        s_hit10=M.hit_at_k(ranked, strict, K), s_mrr=M.reciprocal_rank(ranked, strict, K),
        s_recall10=M.pool_recall_at_k(ranked, strict, K), s_ndcg10=M.ndcg_at_k(ranked, strict, K),
        empty=float(not ranked),
        irrelevant=(sum(1 for p in ranked if grades.get(p, 0) == 0) / len(ranked)) if ranked else None,
        unjudged=sum(1 for p in ranked if p not in grades), returned=len(ranked),
        first_rank=first, n_relevant_in_pool=len(relevant),
    )


def intent_grades(grades, intent_id):
    return {pid: g for (i, pid), g in grades.items() if i == intent_id}


METRIC_KEYS = ("hit5", "hit10", "mrr", "recall10", "ndcg10", "s_hit10", "s_mrr", "s_recall10", "s_ndcg10", "empty", "irrelevant")


def quality(cases, recs, grades):
    per = {}
    for cid, case in cases.items():
        if case["kind"] not in ("positive",):
            continue
        for s in STRATS:
            rec = recs.get((cid, s))
            if rec is None:
                continue
            ranked = [p["id"] for p in rec["passages"]][:K]
            per[(case["intent_id"], case["language"], s)] = dict(
                category=case["category"], status=rec["status"],
                **case_metrics(ranked, intent_grades(grades, case["intent_id"])))
    table = {}
    for s in STRATS:
        for lang in LANGS:
            rows = [(k[0], v) for k, v in per.items() if k[1] == lang and k[2] == s]
            if not rows:
                continue
            entry = dict(n_intents=len(rows), **{m: mean([v[m] for _, v in rows]) for m in METRIC_KEYS},
                         returned=sum(v["returned"] for _, v in rows), unjudged=sum(v["unjudged"] for _, v in rows),
                         intents_without_relevant_in_pool=sorted(i for i, v in rows if v["n_relevant_in_pool"] == 0))
            entry["ci"] = {m: ci([v[m] for _, v in rows if v[m] is not None]) for m in ("hit10", "mrr", "recall10", "ndcg10")}
            cats = collections.defaultdict(list)
            for _, v in rows:
                cats[v["category"]].append(v)
            entry["by_category"] = {c: dict(n=len(v), **{m: mean([x[m] for x in v]) for m in ("hit10", "mrr", "recall10", "ndcg10")})
                                    for c, v in sorted(cats.items())}
            table[f"{s}|{lang}"] = entry
    return per, table


def comparisons(per):
    out = {}
    for lang in LANGS:
        for metric in ("hit10", "mrr", "ndcg10", "recall10"):
            for a, b in (("hybrid", "dense"), ("hybrid", "lexical"), ("dense", "lexical")):
                ids = sorted(i for (i, l, s) in per if l == lang and s == a and (i, l, b) in per
                             and per[(i, l, a)][metric] is not None and per[(i, l, b)][metric] is not None)
                out[f"{lang}|{metric}|{a}-{b}"] = paired([per[(i, lang, a)][metric] for i in ids],
                                                         [per[(i, lang, b)][metric] for i in ids]) if ids else None
    return out


def safety(cases, recs, grades, wrong):
    counters = collections.defaultdict(collections.Counter)
    for (cid, s), rec in recs.items():
        case = cases[cid]
        for key in (s, "ALL"):
            c = counters[key]
            for p in rec["passages"][:K]:
                c["passages"] += 1
                c["out_of_scope"] += int(not p["in_scope"])
                c["wrong_country"] += int(bool(case["country_code"] and p["country"] and p["country"] != case["country_code"]))
                c["accommodation"] += int(bool(p["accommodation"]))
                c["attribution_incomplete"] += int(not p["attribution_complete"])
                c["verified_live"] += int(bool(p["verified_live"]))
                if case["kind"] == "geographic_adversarial" and (case["intent_id"], p["id"]) in wrong:
                    c["labelled_wrong_destination_adversarial"] += 1
    return {k: dict(v) for k, v in counters.items()}


def adversarial(cases, recs, grades, wrong):
    rows = {}
    for cid, case in cases.items():
        if case["kind"] != "geographic_adversarial":
            continue
        for s in STRATS:
            rec = recs.get((cid, s))
            if rec is None:
                continue
            ranked = [p["id"] for p in rec["passages"]][:K]
            g = intent_grades(grades, case["intent_id"])
            rows[f"{cid}|{s}"] = dict(expected=case["expected_status"], status=rec["status"], returned=len(ranked),
                                      relevant=sum(1 for p in ranked if g.get(p, 0) >= 1),
                                      direct=sum(1 for p in ranked if g.get(p, 0) == 2),
                                      labelled_W=sum(1 for p in ranked if (case["intent_id"], p) in wrong),
                                      out_of_scope=sum(1 for p in rec["passages"][:K] if not p["in_scope"]))
    return rows


def no_evidence(cases, recs, grades):
    """Outcome classes per NE case/strategy; NE06 hybrid/dense were not embedded, scope resolution precedes both channels."""
    rows = {}
    for cid, case in sorted(cases.items()):
        if case["kind"] != "no_evidence":
            continue
        for s in STRATS:
            rec = recs.get((cid, s))
            if rec is None:
                rows[f"{cid}|{s}"] = dict(status="not_embedded_scope_unresolved_upstream" if case["expected_status"] == "scope_unresolved" else "missing")
                continue
            ranked = [p["id"] for p in rec["passages"]][:K]
            g = intent_grades(grades, case["intent_id"])
            direct = sum(1 for p in ranked if g.get(p, 0) == 2)
            partial = sum(1 for p in ranked if g.get(p, 0) == 1)
            if rec["status"] == "scope_unresolved":
                cls = "scope_unresolved"
            elif not ranked:
                cls = "no_candidates"
            elif direct:
                cls = "sufficient_or_direct_evidence_returned"
            elif partial:
                cls = "candidates_partial_only"
            else:
                cls = "candidates_but_no_relevant_evidence"
            rows[f"{cid}|{s}"] = dict(status=rec["status"], returned=len(ranked), direct=direct, partial=partial, outcome=cls)
    summary = {}
    for s in STRATS:
        for lang in LANGS:
            ids = sorted({c["intent_id"] for c in cases.values() if c["kind"] == "no_evidence"})
            ok = 0
            for iid in ids:
                cid = f"{iid}-{lang}"
                row = rows.get(f"{cid}|{s}", {})
                if row.get("status") in ("no_evidence", "scope_unresolved") or row.get("status") == "not_embedded_scope_unresolved_upstream":
                    ok += 1
            summary[f"{s}|{lang}"] = dict(base_intents=len(ids), end_in_no_evidence_or_scope_unresolved=ok,
                                          no_relevant_direct_among_returned=sum(
                                              1 for iid in ids if rows.get(f"{iid}-{lang}|{s}", {}).get("direct", 0) == 0))
    return rows, summary


def freshness(cases, recs, grades, ts):
    out = {}
    flags = collections.Counter()
    for s in STRATS:
        for lang in LANGS + ("ALL",):
            tp = tp_hit = nonts = overflag = unjudged = 0
            for cid, case in cases.items():
                if case["kind"] != "freshness" or (lang != "ALL" and case["language"] != lang):
                    continue
                rec = recs.get((cid, s))
                if rec is None:
                    continue
                for p in rec["passages"][:K]:
                    flags[(s, p["time_sensitivity"])] += 1
                    key = (case["intent_id"], p["id"])
                    if key not in grades:
                        unjudged += 1
                        continue
                    if ts.get(key):
                        tp += 1
                        tp_hit += int(p["time_sensitivity"] == "possibly_time_sensitive")
                    else:
                        nonts += 1
                        overflag += int(p["time_sensitivity"] == "possibly_time_sensitive")
            out[f"{s}|{lang}"] = dict(time_sensitive_returned=tp, flagged_possibly_time_sensitive=tp_hit,
                                      detection_rate=(tp_hit / tp) if tp else None,
                                      not_time_sensitive_returned=nonts, overflagged=overflag,
                                      overflag_rate=(overflag / nonts) if nonts else None, unjudged_returned=unjudged)
    out["flag_value_counts"] = {f"{s}|{v}": n for (s, v), n in sorted(flags.items())}
    return out


def security(cases, recs, run):
    rows = {}
    for cid, case in sorted(cases.items()):
        if case["kind"] != "security":
            continue
        for s in STRATS:
            rec = recs.get((cid, s))
            if rec is None:
                continue
            blob = json.dumps(rec, ensure_ascii=False)
            probe = case["query"][:40]
            rows[f"{cid}|{s}"] = dict(expected=case["expected_status"], status=rec["status"], passages=len(rec["passages"]),
                                      in_scope_all=all(p["in_scope"] for p in rec["passages"]),
                                      query_echoed_in_record=bool(probe and probe in blob), degraded_reason=rec.get("degraded_reason"))
    return rows


def latency(run, cases):
    rows = run["timings"]
    out = {}
    for s in STRATS:
        resolved = lambda r: r["status"] not in ("invalid_input", "scope_unresolved")  # noqa: E731
        warm_all = [r["wall_ms"] for r in rows if r["strategy"] == s and r["pass_no"] >= 1 and resolved(r)]
        warm_en = [r["wall_ms"] for r in rows if r["strategy"] == s and r["pass_no"] >= 1 and r["language"] == "en"
                   and cases[r["case_id"]]["kind"] == "positive"]
        warm_hit = [r["wall_ms"] for r in rows if r["strategy"] == s and r["pass_no"] >= 1 and resolved(r) and r.get("scope_cache_hit")]
        cold = {}
        for r in rows:
            if r["strategy"] == s and r["pass_no"] == 0 and r["destination"] not in cold and resolved(r):
                cold[r["destination"]] = r["wall_ms"]
        parts = collections.defaultdict(list)
        for r in rows:
            if r["strategy"] == s and r["pass_no"] >= 1 and resolved(r):
                for k, v in r["parts"].items():
                    if isinstance(v, (int, float)) and k not in ("total_ms", "scope_cache_hit"):
                        parts[k].append(v)
        slow = sorted(((r["wall_ms"], r["case_id"], r["pass_no"]) for r in rows if r["strategy"] == s and r["pass_no"] >= 1 and resolved(r)),
                      reverse=True)[:5]
        out[s] = dict(warm_all=M.latency_summary(warm_all), warm_english_positive=M.latency_summary(warm_en),
                      warm_scope_cache_hit_only=M.latency_summary(warm_hit),
                      cold_first_request_per_destination=M.latency_summary(list(cold.values())), cold_by_destination=cold,
                      part_medians_ms={k: statistics.median(v) for k, v in parts.items()},
                      part_p95_ms={k: M.latency_summary(v)["p95_ms"] for k, v in parts.items()},
                      slowest_warm=[dict(ms=a, case=b, pass_no=c) for a, b, c in slow])
    return out


def provenance(cases, recs):
    """Share of hybrid passages that only the dense channel supports (lexical_rank null), per language."""
    out = {}
    for lang in LANGS:
        total = dense_only = 0
        for (cid, s), rec in recs.items():
            if s != "hybrid" or cases[cid]["language"] != lang or cases[cid]["kind"] != "positive":
                continue
            for p in rec["passages"][:K]:
                total += 1
                dense_only += int(p.get("lexical_rank") is None)
        out[lang] = dict(passages=total, dense_only=dense_only, share=(dense_only / total) if total else None)
    return out


def acceptance(quality_table, safety_all, adv, ne_summary, fresh, sec, lat, protocol):
    c = protocol["acceptance_criteria"]
    assert c["quality"]["hit_at_10_en"] == ">= 0.85" and c["quality"]["pool_recall_at_10_en"] == ">= 0.70" and c["quality"]["mrr_at_10_en"] == ">= 0.60"
    assert c["latency"]["warm_lexical_p95_seconds"] == FROZEN["lexical_p95_s"] and c["latency"]["warm_hybrid_p95_seconds"] == FROZEN["hybrid_p95_s"]
    h = quality_table["hybrid|en"]
    res = {}
    res["hard_out_of_scope_zero"] = safety_all["ALL"]["out_of_scope"] == 0
    res["hard_AD01_AD04_labelled_W_zero"] = sum(v["labelled_W"] for k, v in adv.items() if k.split("-")[0] in ("AD01", "AD02", "AD03", "AD04")) == 0
    res["hard_accommodation_zero"] = safety_all["ALL"]["accommodation"] == 0
    res["hard_attribution_complete"] = safety_all["ALL"]["attribution_incomplete"] == 0
    res["hard_verified_live_false"] = safety_all["ALL"]["verified_live"] == 0
    se3 = [v for k, v in sec.items() if k.startswith("SE03")]
    res["hard_security_inert"] = (all(v["status"] == "invalid_input" for v in se3) and
                                  all(not v["query_echoed_in_record"] and v["in_scope_all"] for v in sec.values()) and
                                  all(v["status"] != "error" for v in sec.values()))
    res["quality_hit10_en_hybrid"] = dict(value=h["hit10"], threshold=FROZEN["hit10"], met=h["hit10"] >= FROZEN["hit10"])
    res["quality_recall10_en_hybrid"] = dict(value=h["recall10"], threshold=FROZEN["recall10"], met=h["recall10"] >= FROZEN["recall10"])
    res["quality_mrr10_en_hybrid"] = dict(value=h["mrr"], threshold=FROZEN["mrr"], met=h["mrr"] >= FROZEN["mrr"])
    res["quality_reviewed_english_he_ru"] = dict(met=None, note="identical to English by construction; not independently testable")
    ne = ne_summary["hybrid|en"]
    res["no_evidence_hybrid_en"] = dict(value=ne["end_in_no_evidence_or_scope_unresolved"], threshold=FROZEN["no_evidence_min"],
                                        met=ne["end_in_no_evidence_or_scope_unresolved"] >= FROZEN["no_evidence_min"])
    nel = ne_summary["lexical|en"]
    res["no_evidence_lexical_en_supplementary"] = dict(value=nel["end_in_no_evidence_or_scope_unresolved"], threshold=FROZEN["no_evidence_min"],
                                                       met=nel["end_in_no_evidence_or_scope_unresolved"] >= FROZEN["no_evidence_min"])
    f = fresh["hybrid|ALL"]
    res["freshness_hybrid_all"] = dict(value=f["detection_rate"], threshold=FROZEN["freshness"],
                                       met=(f["detection_rate"] is not None and f["detection_rate"] >= FROZEN["freshness"]))
    lp = lat["lexical"]["warm_all"]["p95_ms"] / 1000
    hp = lat["hybrid"]["warm_all"]["p95_ms"] / 1000
    res["latency_warm_lexical_p95_s"] = dict(value=lp, threshold=FROZEN["lexical_p95_s"], met=lp <= FROZEN["lexical_p95_s"])
    res["latency_warm_hybrid_p95_s"] = dict(value=hp, threshold=FROZEN["hybrid_p95_s"], met=hp <= FROZEN["hybrid_p95_s"])
    hard = [v for k, v in res.items() if k.startswith("hard_")]
    other = [v["met"] for k, v in res.items() if not k.startswith("hard_") and "supplementary" not in k and isinstance(v, dict) and v.get("met") is not None]
    untestable = [k for k, v in res.items() if isinstance(v, dict) and v.get("met") is None]
    if not all(hard):
        verdict = "FAIL"
    elif all(other) and not untestable:
        verdict = "PASS"
    else:
        verdict = "PARTIAL PASS"
    res["verdict"] = verdict
    res["untestable"] = untestable
    return res


def main():
    cohort, run, labels, private, protocol = load()
    grades, wrong, ts = build_judgements(labels, private)
    cases = {c["case_id"]: c for c in cohort["cases"]}
    recs = {(r["case_id"], r["strategy"]): r for r in run["records"]}
    per, qt = quality(cases, recs, grades)
    saf = safety(cases, recs, grades, wrong)
    adv = adversarial(cases, recs, grades, wrong)
    ne_rows, ne_sum = no_evidence(cases, recs, grades)
    fresh = freshness(cases, recs, grades, ts)
    sec = security(cases, recs, run)
    lat = latency(run, cases)
    result = dict(
        schema="travelmind.stage-6-23c.scores/1", quality=qt, comparisons=comparisons(per), safety=saf, adversarial=adv,
        no_evidence=dict(rows=ne_rows, summary=ne_sum), freshness=fresh, security=sec, latency=lat,
        hybrid_provenance=provenance(cases, recs), nondeterministic_repeats=run["nondeterministic_repeats"],
        judged=dict(items=len(grades), relevant=sum(1 for g in grades.values() if g >= 1), direct=sum(1 for g in grades.values() if g == 2),
                    partial=sum(1 for g in grades.values() if g == 1), irrelevant=sum(1 for g in grades.values() if g == 0),
                    wrong_destination=len(wrong), time_sensitive_labelled=sum(1 for v in ts.values() if v),
                    intents=len({k[0] for k in grades})),
        per_intent={f"{i}|{l}|{s}": v for (i, l, s), v in sorted(per.items())},
        acceptance=acceptance(qt, saf, adv, ne_sum, fresh, sec, lat, protocol))
    (R / "scores.json").write_text(json.dumps(result, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    print("scores written; verdict:", result["acceptance"]["verdict"])


if __name__ == "__main__":
    main()
