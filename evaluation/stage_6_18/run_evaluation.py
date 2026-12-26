"""Run the Stage 6.18 deterministic evaluation: baseline (git HEAD extractor) vs the new pipeline. Offline only."""
import json
import sys
import tempfile
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
import attraction_eval_harness as H  # noqa: E402


def main() -> None:
    cases, module = H.load_cases(), H.baseline_module()
    baseline, after, calls = {}, {}, {}
    with tempfile.TemporaryDirectory() as tmp:
        for case in cases:
            found = defaultdict(list)
            for field, value in H.run_baseline(case, module):
                found[field].append(value)
            baseline[case["id"]] = H.score(case, found)
            kwargs = {"status": 403} if case["id"].endswith("_blocked") else {}
            result, details, run, *_ = H.run_new(case, Path(tmp), **kwargs)
            new = {field: H.stored_values(details, field) for field in H.FIELDS}
            after[case["id"]] = H.score(case, new)
            calls[case["id"]] = {"result": result, "paid_requests": run.paid, "input_tokens": run.input_tokens,
                                 "output_tokens": run.output_tokens, "fetches": len(run.fetches)}
    groups = {name: [case["id"] for case in cases if name == "all" or case["role"] == name]
              for name in ("all", "regression", "problem", "holdout")}
    summary = {name: {"baseline": H.summarize({i: baseline[i] for i in ids}), "after": H.summarize({i: after[i] for i in ids})}
               for name, ids in groups.items()}
    output = {"note": "Synthetic representative pages and a scripted model: measures pipeline capability, not live coverage.",
              "summary": summary, "per_case": {case["id"]: {"role": case["role"], "baseline": baseline[case["id"]],
                                                          "after": after[case["id"]], "run": calls[case["id"]]} for case in cases}}
    path = ROOT / "evaluation" / "stage_6_18" / "evaluation_results.json"
    path.write_text(json.dumps(output, indent=1, ensure_ascii=False, default=str), encoding="utf-8")
    for name, value in summary.items():
        print(name, json.dumps({k: value[k] for k in ("baseline", "after")}, default=str)[:0] or "")
        for label in ("baseline", "after"):
            row = value[label]
            print(f"  {label:8} attractions_any_correct={row['attractions_with_any_correct_field']}/{row['attractions']} "
                  f"fields correct={row['correct_fields']}/{row['expected_fields']} unsupported={row['unsupported_values']}")
    print("paid requests:", sum(item["paid_requests"] for item in calls.values()), "for", len(cases), "attractions")


main()
