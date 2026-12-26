"""Local checkpointing for manually reasoned in-chat AI passage judgments."""
import argparse
import json
from pathlib import Path
import sys

from evaluation.chunking_readiness.embedding_r3 import review
from evaluation.corpus_pilot.source import digest, save_json

ROOT = Path(__file__).resolve().parent
BATCHES = ROOT / "ai_review_batches"
MANIFEST = ROOT / "ai_review_progress.json"
FINAL = ROOT / "ai_completed.jsonl"
ORIGIN = "codex-r3-development-semantic-review-01"
SIZE = 30
GEO = dict(c="compatible", w="incompatible", a="ambiguous", n="not_applicable", u="unknown")
FRESH = dict(s="snapshot_context", v="current_verification_required", n="not_applicable", u="unknown")
SUPPORT = dict(y="yes", n="no", u="unknown")


def read_jsonl(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def atomic_rows(path, rows):
    if path.exists():
        raise ValueError(f"Refusing to replace completed file: {path}")
    tmp = path.with_suffix(".staging")
    tmp.write_bytes("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows).encode())
    tmp.rename(path)


def inputs():
    hashes = {name: digest(ROOT / name) for name in ("ai_input.jsonl", "ai_judgment_template.jsonl")}
    recorded = review.read(ROOT / "progress.json")["artifacts"]
    if any(recorded[k] != v for k, v in hashes.items()):
        raise ValueError("Frozen AI input fingerprint mismatch")
    evidence = sorted(read_jsonl(ROOT / "ai_input.jsonl"), key=review.key)
    template = {review.key(r): r for r in read_jsonl(ROOT / "ai_judgment_template.jsonl")}
    lookup = {review.key(row): row for row in evidence}
    if len(evidence) != len(lookup) or len(lookup) != 506 or template.keys() != lookup.keys():
        raise ValueError("Frozen AI membership mismatch")
    return evidence, template, lookup, hashes


def state(evidence, lookup, hashes):
    files = sorted(BATCHES.glob("batch-*.jsonl"))
    result = {}
    rows = []
    for i, path in enumerate(files, 1):
        segment = evidence[(i - 1) * SIZE:i * SIZE]
        validated = review.import_labels(path, "ai", lookup)
        if (path.name != f"batch-{i:02}.jsonl" or list(validated) != list(map(review.key, segment))
                or any(row["reviewer_identifier"] != ORIGIN or row["judgment_status"] not in {"judged", "unknown"}
                       for row in validated.values())):
            raise ValueError("Invalid completed batch membership or reviewer")
        rows.extend(validated.values())
        result[path.name] = {"sha256": digest(path), "pairs": len(validated)}
    if MANIFEST.exists():
        old = review.read(MANIFEST)
        if old["inputs"] != hashes or any(result.get(k) != v for k, v in old["batches"].items()):
            raise ValueError("Previously checkpointed AI batch changed")
    return rows, result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("show", "save", "lock"))
    args = parser.parse_args()
    evidence, template, lookup, hashes = inputs()
    rows, receipts = state(evidence, lookup, hashes)
    offset = len(rows)
    segment = evidence[offset:offset + SIZE]
    if args.mode == "show":
        print(f"Batch {len(receipts) + 1}: {offset + 1}–{offset + len(segment)} of {len(evidence)}")
        prior = None
        for row in segment:
            if prior != row["intent_id"]:
                prior = row["intent_id"]
                print("\n" + prior + " | " + " | ".join(row[k] for k in ("query_en", "query_he", "query_ru")))
            offset += 1
            print(f"{offset}. {row['source_title']} [rev {row['revision']}] | {row['passage']}")
        return
    if args.mode == "save":
        if FINAL.exists() or not segment:
            raise ValueError("AI review is already complete")
        incoming = sys.stdin.read().splitlines()
        if len(incoming) != len(segment):
            raise ValueError("Exactly one manual judgment per batch row is required")
        output = []
        for i, (line, row) in enumerate(zip(incoming, segment, strict=True), offset + 1):
            idx, grade, geo, fresh, support, note = line.split(maxsplit=5)
            if int(idx) != i or grade not in {"0", "1", "2", "3", "?"} or not note.strip():
                raise ValueError("Manual review row number, grade or note invalid")
            output.append(template[review.key(row)] | dict(
                reviewer_identifier=ORIGIN, geography=GEO[geo], freshness=FRESH[fresh],
                supports_complete_answer=SUPPORT[support], notes=note,
                relevance_grade="" if grade == "?" else int(grade),
                judgment_status="unknown" if grade == "?" else "judged"))
        BATCHES.mkdir(exist_ok=True)
        atomic_rows(BATCHES / f"batch-{len(receipts) + 1:02}.jsonl", output)
        rows, receipts = state(evidence, lookup, hashes)
    progress = dict(status="in_progress", reviewed=len(rows), expected=len(evidence), inputs=hashes,
                    batches=receipts, reviewer_identifier=ORIGIN)
    if args.mode == "lock":
        if len(rows) != len(evidence):
            raise ValueError("Cannot lock incomplete AI judgments")
        if not FINAL.exists():
            atomic_rows(FINAL, rows)
        if list(review.import_labels(FINAL, "ai", lookup).values()) != rows:
            raise ValueError("Final AI judgments differ from validated batches")
        progress.update(status="locked", ai_completed_sha256=digest(FINAL))
        if MANIFEST.exists():
            old = review.read(MANIFEST)
            if old.get("ai_completed_sha256", progress["ai_completed_sha256"]) != progress["ai_completed_sha256"]:
                raise ValueError("AI lock fingerprint differs")
            for name in ("evaluation_status", "human_completed_sha256", "products"):
                if name in old:
                    progress[name] = old[name]
    save_json(MANIFEST, progress)
    print(progress["status"], progress["reviewed"], progress.get("ai_completed_sha256", ""))


if __name__ == "__main__":
    main()
