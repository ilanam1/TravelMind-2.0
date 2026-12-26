"""Save manually reasoned blind judgments in validated, resumable batches."""
import argparse
import json
import sys
from pathlib import Path

from evaluation.chunking_readiness.embedding_r3 import blind_context_v2 as successor
from evaluation.chunking_readiness.embedding_r3.review_closeout.ai_development_review import atomic_rows

base = successor.base
review = base.review
OUT = Path(__file__).resolve().parent
PACKET = successor.STATE / "reviewer_packet.json"
REVIEWER = "codex-r3-blind-semantic-v1"
GROUPS = [(1,2),(3,4),(5,6),(7,8),(9,10),(11,12),(13,14),(15,16),(17,18),(19,20),(21,22),(23,24)]
GEO = dict(c="compatible", x="incompatible", a="ambiguous", n="not_applicable", u="unknown")
FRESH = dict(s="snapshot_context", v="current_verification_required", n="not_applicable", u="unknown")
SUPPORT = dict(y="yes", n="no", u="unknown")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("show","save","lock"))
    parser.add_argument("batch", type=int, nargs="?")
    args = parser.parse_args()
    packet = review.read(PACKET)
    lookup = {review.key(row): row for row in packet}
    assert len(packet) == len(lookup) and all(r["evidence_hash"] == review.evidence_hash(r) for r in packet)
    queues = [[row for row in sorted(packet, key=review.key) if first <= int(row["intent_id"][1:]) <= last]
              for first,last in GROUPS]
    assert all(20 <= len(q) <= 40 for q in queues)
    manifest = OUT/"ai_review_progress.json"
    state = (review.read(manifest) if manifest.exists() else
             dict(packet_sha256=base.digest(PACKET), total=len(lookup), reviewer=REVIEWER, batches={}))
    assert state["packet_sha256"] == base.digest(PACKET) and state["reviewer"] == REVIEWER
    merged = []
    for name, queue in enumerate(queues, 1):
        batch_file = OUT/f"batch_{name:02}.jsonl"
        if batch_file.is_file():
            labels = review.import_labels(batch_file, "ai", lookup)
            assert list(labels) == list(map(review.key, queue))
            info = dict(sha256=base.digest(batch_file), pairs=len(labels))
            assert state["batches"].get(str(name), info) == info
            state["batches"][str(name)] = info
            merged.extend(labels.values())
        else:
            assert str(name) not in state["batches"]
    if args.command == "lock":
        assert len(merged) == len(packet)
        output = OUT/"ai_completed.jsonl"
        if not output.exists():
            atomic_rows(output, merged)
        assert list(review.import_labels(output, "ai", lookup).values()) == merged
        sha = base.digest(output)
        assert state.get("locked_sha256", sha) == sha
        state.update(status="locked", locked_sha256=sha)
        base.save_json(manifest,state)
        print(len(merged),sha)
        return
    queue = queues[args.batch-1]
    if args.command == "show":
        current = None
        for i,row in enumerate(queue,1):
            if current != row["intent_id"]:
                current = row["intent_id"]
                print("\n", current, *(row[f"query_{l}"] for l in ("en","he","ru")), sep="\n")
            print(f"{i}. [{row['source_title']} rev {row['revision']}] {row['passage']}")
        return
    assert "locked_sha256" not in state and str(args.batch) not in state["batches"]
    lines = [line for line in sys.stdin.read().strip().splitlines() if line.strip()]
    rows = []
    for i,(line,row) in enumerate(zip(lines,queue,strict=True),1):
        idx, grade, geo, fresh, support, notes = line.split(maxsplit=5)
        assert int(idx) == i and notes
        rows.append(dict(intent_id=row["intent_id"], evidence_id=row["evidence_id"], evidence_hash=row["evidence_hash"],
                         relevance_grade=int(grade) if grade != "?" else None, geography=GEO[geo], freshness=FRESH[fresh],
                         supports_complete_answer=SUPPORT[support], notes=notes, judgment_origin="ai",
                         reviewer_identifier=REVIEWER, rubric_version=review.RUBRIC,
                         judgment_status="judged" if grade != "?" else "unknown"))
    batch_file = OUT/f"batch_{args.batch:02}.jsonl"
    atomic_rows(batch_file,rows)
    review.import_labels(batch_file,"ai",lookup)
    state["batches"][str(args.batch)] = dict(sha256=base.digest(batch_file), pairs=len(rows))
    base.save_json(manifest,state)
    print(f"Saved batch {args.batch}: {len(rows)} pairs")

if __name__ == "__main__":
    main()
