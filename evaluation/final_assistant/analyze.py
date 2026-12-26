"""Deterministic scoring of a finished run + judge-packet export (offline, free)."""
import json
import sys
from pathlib import Path

from evaluation.final_assistant import scoring as S

HERE = Path(__file__).resolve().parent


def load(run_id):
    run = HERE / "runs" / run_id
    rows = {json.loads(l)["id"]: json.loads(l) for l in (run / "raw.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()}
    data = {json.loads(l)["id"]: json.loads(l) for l in (HERE / "FINAL_ASSISTANT_EVALUATION_DATASET.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()}
    return run, rows, data


def score_all(run_id):
    run, rows, data = load(run_id)
    out = {}
    for sid, rec in rows.items():
        out[sid] = S.score(data[sid], rec, {"DAY2_DATE": rec.get("day2_date")})
    return out


if __name__ == "__main__":
    run_id = sys.argv[1]
    run, rows, data = load(run_id)
    scored = score_all(run_id)
    for sid in sorted(rows, key=lambda s: rows[s]["index"]):
        r, b = rows[sid], rows[sid]["response"] or {}
        det = {k: v["status"] for k, v in scored[sid].items()}
        print(f"{rows[sid]['index']:02d} {sid} http={r['status']} out={b.get('outcome')} st={b.get('action_state')} code={b.get('code')} "
              f"tools={[t['name'] for t in (b.get('trace') or {}).get('tools', [])]} usd={r['usd_delta']:.4f} {r['latency_ms']}ms")
        print("    det:", det, "| fails:", {k: v["detail"][:140] for k, v in scored[sid].items() if v["status"] != "pass"})
