import json, sys
from pathlib import Path
R = Path(__file__).resolve().parent / "results"
view = [json.loads(l) for l in open(R / "judge_view.jsonl", encoding="utf-8")]
if sys.argv[1] == "full":
    full = json.load(open(R / "pool_fulltext.json", encoding="utf-8"))
    for k in sys.argv[2:]:
        print(f"[{k}] {full[k]}\n")
else:
    for iid in sys.argv[1:]:
        items = [v for v in view if v["intent"] == iid]
        if not items: continue
        h = items[0]
        print(f"=== {iid} | {h['destination']} | Q: {h['question']}\n FULL: {h['full']}\n PARTIAL: {h['partial']}" + ("\n (rate time_sensitive: t/n)" if h["time_sensitive_question"] else "") + f"\n {len(items)} items")
        for v in items:
            print(f"{v['item'][1:]}|{v['title']}|{v['section']}|{v['excerpt']}{'…' if v['chars']>450 else ''}")
