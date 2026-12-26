"""Stage 6.23C blinded judging pool (frozen design in protocol.json 'pooling').

Writes results/judge_view.jsonl (what the judge sees: intent, rubric, destination, title, section, 450-char excerpt; shuffled with
seed 623; opaque item ids; NO strategy, rank or score) and results/pool_private.json (item id -> intent, passage, origin), which the judge does not open
until every label is written. Full passage text is available on demand by item id (``show`` command) without strategy information.
"""
import json
import random
import sys
from pathlib import Path

from backend.knowledge.config import KnowledgeSettings
from backend.knowledge.retrieval import KnowledgeRetriever

HERE = Path(__file__).resolve().parent
R = HERE / "results"
EXCERPT = 450


def depth(case, strategy, intent):
    if intent["expected_outcome"] in ("no_relevant_evidence",):
        return 5
    if case["language"] != "en" and strategy == "lexical":
        return 5
    return 10


def build(root):
    cohort = json.loads((HERE / "cohort.json").read_text("utf-8"))
    run = json.loads((R / "run_all.json").read_text("utf-8"))
    cases = {c["case_id"]: c for c in cohort["cases"]}
    intents = {i["intent_id"]: i for i in cohort["intents"]}
    pool, origin = {}, {}
    for rec in run["records"]:
        case = cases[rec["case_id"]]
        intent = intents[case["intent_id"]]
        if case["kind"] == "security" or not rec["passages"]:
            continue
        for rank, p in enumerate(rec["passages"][:depth(case, rec["strategy"], intent)], 1):
            key = (intent["intent_id"], p["id"])
            pool[key] = p
            origin.setdefault(key, []).append(f"{rec['case_id']}|{rec['strategy']}|{rank}")
    keys = sorted(pool)
    random.Random(623).shuffle(keys)
    retriever = KnowledgeRetriever(KnowledgeSettings(enabled=True, artifact_root=Path(root)))
    store = retriever.store
    chunk_part = {}
    db = store.lookup()
    ids = sorted({k[1] for k in keys})
    for i in range(0, len(ids), 400):
        batch = ids[i:i + 400]
        for r in db.execute(f"select chunk_id, part from chunks where chunk_id in ({','.join('?' * len(batch))})", batch):
            chunk_part[r["chunk_id"]] = r["part"]
    db.close()
    rows = store.fetch_chunks(chunk_part)
    view, private = [], {}
    for n, key in enumerate(keys, 1):
        intent = intents[key[0]]
        p = pool[key]
        text = rows[key[1]]["text"]
        item = f"J{n:04d}"
        case_en = cases[f"{key[0]}-en"]
        view.append(dict(item=item, intent=key[0], question=case_en["query"], destination=case_en["destination_label"],
                         full=intent["full"], partial=intent["partial"], title=p["title"], section=p["section"],
                         excerpt=text[:EXCERPT].replace("\n", " "), chars=len(text),
                         time_sensitive_question=intent["category"] == "stale_information"))
        private[item] = dict(intent=key[0], passage_id=key[1], origin=origin[key])
    with open(R / "judge_view.jsonl", "w", encoding="utf-8") as f:
        for v in view:
            f.write(json.dumps(v, ensure_ascii=False) + "\n")
    (R / "pool_private.json").write_text(json.dumps(private, ensure_ascii=False), encoding="utf-8")
    full = {n: rows[private[n]["passage_id"]]["text"] for n in private}
    (R / "pool_fulltext.json").write_text(json.dumps(full, ensure_ascii=False), encoding="utf-8")
    print("pool items", len(view), "intents", len({v["intent"] for v in view}))


if __name__ == "__main__":
    build(sys.argv[1])
