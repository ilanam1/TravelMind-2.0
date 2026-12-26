"""Record judge labels: lines 'INTENT 2=1,2 1=3,4 w=5 t=6,7' (item numbers without J). Unlisted items of the intent are grade 0 (not time-sensitive)."""
import json, sys
from pathlib import Path
R = Path(__file__).resolve().parent / "results"
view = [json.loads(l) for l in open(R / "judge_view.jsonl", encoding="utf-8")]
path = R / "labels.json"
labels = json.loads(path.read_text("utf-8")) if path.exists() else {}
for line in sys.stdin.read().strip().splitlines():
    parts = line.split()
    intent = parts[0]
    spec = {"2": set(), "1": set(), "w": set(), "t": set()}
    for tok in parts[1:]:
        k, v = tok.split("=")
        spec[k] |= {f"J{int(x):04d}" for x in v.split(",") if x}
    items = {v["item"]: v for v in view if v["intent"] == intent}
    assert items, intent
    for k in spec:
        assert spec[k] <= set(items), (intent, k, spec[k] - set(items))
    fr = next(iter(items.values()))["time_sensitive_question"]
    for it in items:
        g = 2 if it in spec["2"] else 1 if it in spec["1"] else 0
        lab = {"g": g}
        if it in spec["w"]: lab["w"] = True
        if fr: lab["ts"] = it in spec["t"]
        labels[it] = lab
    print(intent, len(items), "items;", sum(1 for it in items if labels[it]["g"] == 2), "direct", sum(1 for it in items if labels[it]["g"] == 1), "partial")
path.write_text(json.dumps(labels), encoding="utf-8")
