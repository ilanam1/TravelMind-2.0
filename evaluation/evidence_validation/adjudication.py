"""Checkpointed, rank-blind review of the sealed Stage 4C candidate union."""

from collections import Counter
import csv
from hashlib import sha256
import io
import json
from pathlib import Path
import sys

from evaluation.chunking_readiness.embedding_r3 import review
from evaluation.corpus_pilot.source import digest, save_json

HERE = Path(__file__).resolve().parent
OUT = HERE / "artifacts_v1"
INPUTS = HERE.parent / "geographic_hybrid" / "artifacts_v1"
PACKET = "candidate_union_review.csv"
INPUT_SHA = "83793ccdcd987a3990ca047171b6844124fce2f2601d0c0035517e928d281030"
READER = "codex-gpt6-stage-6.6d.1-rank-blind"
BATCH_SIZE = 20


def require(condition, message):
    if not condition:
        raise ValueError(message)


def freeze(path, value):
    if path.exists():
        require(review.read(path) == value, f"Frozen data differ: {path.name}")
    else:
        save_json(path, value)


def packet():
    pins = review.read(INPUTS / "preservation.json")["files"]
    require(pins[PACKET] == INPUT_SHA and all(digest(INPUTS / n) == h for n, h in pins.items()),
            "Accepted development files changed")
    rows = review.csv_rows(INPUTS / PACKET, (*review.EVIDENCE, *review.BLANK))
    require(len(rows) == len({review.key(r) for r in rows}) == 300 and
            len({r["evidence_id"] for r in rows}) == 262 and
            {r["intent_id"] for r in rows} == review.INTENTS and
            not any(r[f] for r in rows for f in review.BLANK), "Frozen packet rows differ")
    return rows


def sample(rows):
    """Five lengths per intent, with distinct-source and excursion-context preference."""
    output = []
    for intent in sorted(review.INTENTS):
        items = sorted((r for r in rows if r["intent_id"] == intent),
                       key=lambda r: (len(r["passage"]), r["evidence_id"]))
        require(len(items) >= 5, "Each intent requires five independent sample pairs")
        used_sources = set()
        for slot in range(5):
            band = items[len(items)*slot//5:len(items)*(slot+1)//5]
            def key(r):
                source = (r["source_title"], r["revision"])
                cues = r["passage"].casefold()
                excursion = any(x in cues for x in ("day trip", "nearby", "across the border", "out of town"))
                return (slot == 3 and not excursion, source in used_sources,
                        sha256(f"6.6D.1-sample|{intent}|{r['evidence_id']}".encode()).hexdigest())
            picked = min(band, key=key)
            output.append(picked)
            used_sources.add((picked["source_title"], picked["revision"]))
    return sorted(output, key=lambda r: sha256(("6.6D.1-order|"+"|".join(review.key(r))).encode()).hexdigest())


def initialize(rows):
    OUT.mkdir(exist_ok=True)
    (OUT / "batches").mkdir(exist_ok=True)
    source_rubric = review.REVIEW / "REVIEW_INSTRUCTIONS.md"
    freeze(OUT / "review_contract.json", dict(schema="travelmind.development-adjudication/1", rubric=review.RUBRIC,
        instructions_sha256=digest(source_rubric), input_sha256=INPUT_SHA, pairs=300, batch_size=BATCH_SIZE,
        fields=list(review.FIELDS), allowed_geography=list(review.GEO), allowed_freshness=list(review.FRESHNESS),
        complete_support=["yes", "no", "unknown"],
        grades={"0":"unrelated, wrong destination or no evidence", "1":"background without direct answer",
                "2":"substantive partial support", "3":"direct sufficient evidence"},
        unresolved=["unknown", "disputed"], reviewer=READER,
        blindness="Original shuffled packet only. No ranks, scores, anchors or earlier labels during review."))
    selected = sample(rows)
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=(*review.EVIDENCE, *review.BLANK))
    writer.writeheader()
    writer.writerows(selected)
    path = OUT / "human_review_60.csv"
    data = stream.getvalue().encode("utf-8-sig")
    if not path.exists():
        path.write_bytes(data)
    require(path.read_bytes() == data, "Independent sample changed")
    freeze(OUT / "human_sample_receipt.json", dict(method="five passage-length bands per intent; prefer distinct sources and an excursion cue in band four when available; SHA-256 tie and output order",
        input_sha256=INPUT_SHA, sha256=digest(path), counts=dict(Counter(r["intent_id"] for r in selected)),
        independent_human_labels=0))
    return selected


def batch_rows(rows, number):
    require(1 <= number <= (len(rows)+BATCH_SIZE-1)//BATCH_SIZE, "Unknown batch")
    return rows[(number-1)*BATCH_SIZE:number*BATCH_SIZE]


def parse_decisions(text, evidence):
    # Mapping supplied semantic labels only. No review inference is performed here.
    geo = dict(c="compatible", i="incompatible", a="ambiguous", u="unknown", n="not_applicable")
    fresh = dict(s="snapshot_context", v="current_verification_required", n="not_applicable", u="unknown")
    labels = []
    for row, line in zip(evidence, text.strip().splitlines(), strict=True):
        grade, g, f, complete, notes = line.split("|", 4)
        require(grade in ("0","1","2","3","?","!") and complete in ("y","n","?") and notes.strip(),
                "Invalid explicit judgment")
        labels.append(dict(intent_id=row["intent_id"], evidence_id=row["evidence_id"],
            relevance_grade=int(grade) if grade.isdigit() else None, geography=geo[g], freshness=fresh[f],
            supports_complete_answer={"y":"yes","n":"no","?":"unknown"}[complete], notes=notes.strip(),
            judgment_origin="ai", reviewer_identifier=READER, rubric_version=review.RUBRIC,
            evidence_hash=review.evidence_hash(row),
            judgment_status={"?":"unknown","!":"disputed"}.get(grade,"judged")))
    return labels


def progress(rows):
    path = OUT / "progress.json"
    previous = review.read(path)["batches"] if path.exists() else []
    output, batches = [], []
    for number in range(1, (len(rows)+BATCH_SIZE-1)//BATCH_SIZE+1):
        file = OUT / "batches" / f"{number:02}.json"
        if not file.exists():
            break
        evidence = batch_rows(rows, number)
        planned = [review.evidence_hash(r) for r in evidence]
        data = review.read(file)
        require(data["input_sha256"] == BATCH_PIN(planned) and data["batch"] == number and
                [review.key(r) for r in data["rows"]] == [review.key(r) for r in evidence] and
                all(r["evidence_hash"] == h and r["reviewer_identifier"] == READER
                    for r,h in zip(data["rows"], planned, strict=True)), "Batch evidence fingerprint differs")
        receipt = dict(batch=number, pairs=len(evidence), input_sha256=data["input_sha256"], sha256=digest(file))
        require(number > len(previous) or previous[number-1] == receipt, "Completed batch checksum differs")
        batches.append(receipt)
        output.extend(data["rows"])
    require(len(previous) <= len(batches) == len(list((OUT / "batches").glob("*.json"))),
            "Checkpoint gap or missing completed batch")
    result = dict(input_sha256=INPUT_SHA, rubric=review.RUBRIC,
                  completed=len(output), total=len(rows), batches=batches,
                  unknown=sum(r["judgment_status"] != "judged" for r in output))
    save_json(path, result)
    return output, result


def BATCH_PIN(hashes):
    return sha256(json.dumps(hashes,separators=(",",":")).encode()).hexdigest()


def commit(rows, number, text):
    _, state = progress(rows)
    require(number == len(state["batches"])+1, "Only the next unfinished batch may be saved")
    evidence = batch_rows(rows, number)
    labels = parse_decisions(text, evidence)
    freeze(OUT / "batches" / f"{number:02}.json", dict(batch=number, rows=labels,
           input_sha256=BATCH_PIN([review.evidence_hash(r) for r in evidence])))
    return progress(rows)[1]


def lock(rows):
    labels, state = progress(rows)
    require(len(labels) == len(rows), "Only complete adjudication may be locked")
    # The accepted importer expects JSON Lines for this origin.
    payload = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in labels).encode()
    destination = OUT / "ai_judgments_300.jsonl"
    if not destination.exists():
        from tempfile import NamedTemporaryFile
        with NamedTemporaryFile(dir=OUT, delete=False) as f:
            f.write(payload)
        Path(f.name).replace(destination)
    require(destination.read_bytes() == payload, "Locked JSONL adjudication differs")
    checked = review.import_labels(destination, "ai", {review.key(r): r for r in rows})
    require(len(checked) == 300, "Completed judgment count differs")
    freeze(OUT / "ai_lock.json", dict(status="locked", input_sha256=INPUT_SHA,
        sha256=digest(destination), progress_sha256=digest(OUT / "progress.json"),
        pairs=len(checked), numeric=sum(r["judgment_status"] == "judged" for r in checked.values()),
        batches=len(state["batches"]), reviewer=READER))


def main():
    rows = packet()
    initialize(rows)
    command = sys.argv[1]
    if command == "save":
        state = commit(rows,int(sys.argv[2]),sys.stdin.read())
        print(state["completed"],"/",state["total"])
    elif command == "lock":
        lock(rows)
        print("Locked 300 AI adjudications.")
    elif command == "show":
        number = int(sys.argv[2])
        _, state = progress(rows)
        require(number == len(state["batches"])+1, "Only the next unfinished batch may be shown")
        questions = {}
        for i,r in enumerate(batch_rows(rows,number),1):
            questions[r["intent_id"]] = r["query_en"]
            print(f'{i} {r["intent_id"]} {r["source_title"]} r{r["revision"]} {r["source_url"]}\n{r["passage"]}')
        print(json.dumps(questions,ensure_ascii=False))
    else:
        _, state = progress(rows)
        print(state["completed"], "/", state["total"])


if __name__ == "__main__":
    main()
