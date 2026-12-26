"""Freeze the development review inputs and score separate AI and human labels."""
import argparse
from collections import Counter, defaultdict
import csv
import io
import json
import math
from pathlib import Path
from statistics import mean

from evaluation.chunking_pilot.sample import read
from evaluation.corpus_pilot.source import digest, save_json
from .storage import fingerprint

HERE = Path(__file__).resolve().parent
RESULTS = HERE / "results"
REVIEW = HERE / "review_closeout"
INTENTS = {f"D{i:02}" for i in range(1, 13)}
EVIDENCE = ("intent_id", "query_en", "query_he", "query_ru", "evidence_id", "passage",
            "source_title", "revision", "source_url")
BLANK = ("relevance_grade", "geography", "freshness", "supports_complete_answer", "notes")
FIELDS = ("intent_id", "evidence_id", *BLANK, "judgment_origin", "reviewer_identifier",
          "rubric_version", "evidence_hash", "judgment_status")
RUBRIC = "travelmind.r3.relevance/1"
GEO = ("compatible", "incompatible", "ambiguous", "not_applicable", "unknown")
FRESHNESS = ("snapshot_context", "current_verification_required", "not_applicable", "unknown")


def csv_rows(path, columns):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        if reader.fieldnames != list(columns):
            raise ValueError(f"Unexpected CSV columns: {path.name}")
        rows = list(reader)
    if any(set(row) != set(columns) or None in row.values() for row in rows):
        raise ValueError(f"Malformed CSV row: {path.name}")
    return rows


def key(row):
    return row["intent_id"], row["evidence_id"]


def evidence_hash(row):
    return fingerprint([RUBRIC, *(row[field] for field in EVIDENCE)])


def load():
    progress = read(RESULTS / "progress.json")
    names = ("lexical", "hosted-structure-384-0--body_only",
             "hosted-structure-384-24--body_only", "hosted-structure-384-0--literal_header")
    paths = ["reviewer/development_passages.csv", "reviewer/translation_proofreading.csv",
             "review_coverage.json", "hosted_budget_receipt.json", *(
                 f"{n}-{suffix}.json" for n in names for suffix in
                 (("rankings", "metrics") if n == "lexical" else ("rankings", "metrics", "resources")))]
    hashes = {name: digest(RESULTS / name) for name in paths}
    if any(progress["artifact_sha256"][name] != sha for name, sha in hashes.items()):
        raise ValueError("Accepted artifact fingerprint mismatch")
    frozen = csv_rows(RESULTS / paths[0], (*EVIDENCE, *BLANK))
    proof = csv_rows(RESULTS / paths[1],
                     ("intent_id", "english", "hebrew", "russian", "locale_or_meaning_issue", "notes"))
    variants = {r["intent_id"]: tuple(r[l] for l in ("english", "hebrew", "russian")) for r in proof}
    lookup = {key(row): {k: row[k] for k in EVIDENCE} for row in frozen}
    counts = Counter(i for i, _ in lookup)
    coverage = read(RESULTS / paths[2])
    if (len(frozen) != len(lookup) or len(lookup) != 506 or len({e for _, e in lookup}) != 283
            or len(proof) != 12 or counts.keys() != INTENTS or variants.keys() != INTENTS
            or counts != coverage["pairs_by_intent"] or coverage["human_judgments"] is not None
            or any(any(r[f] for f in BLANK) or variants.get(r["intent_id"]) !=
                   tuple(r[f"query_{l}"] for l in ("en", "he", "ru")) for r in frozen)
            or any(r["locale_or_meaning_issue"] or r["notes"] for r in proof)):
        raise ValueError("Frozen review membership, prompt or blank-field check failed")
    rankings = {n: read(RESULTS / f"{n}-rankings.json") for n in names}
    pool_coverage = {}
    for name, rows in rankings.items():
        grid = {(i, l, m, g) for i in INTENTS for l in ("en", "he", "ru")
                for m in (("bm25",) if name == "lexical" else ("bm25", "dense", "hybrid"))
                for g in ("unfiltered", "country_guard")}
        actual = {(r["intent"], r["language"], r["method"], r["mode"]) for r in rows}
        if actual != grid or len(rows) != len(grid):
            raise ValueError("Ranking grid differs or includes blind results")
        pairs = [(r["intent"], h["evidence"]) for r in rows for h in r["hits"]]
        if not set(pairs) <= lookup.keys() or any(len(r["hits"]) > 10 for r in rows):
            raise ValueError("Reported top-K evidence is missing from the reviewer packet")
        pool_coverage[name] = dict(ranking_lists=len(rows), hit_slots=len(pairs), unique_pairs=len(set(pairs)))
    return lookup, rankings, hashes, pool_coverage


def human_sample(lookup, rankings):
    tags = defaultdict(set)
    for rows in rankings.values():
        for row in rows:
            for hit in row["hits"]:
                tags[row["intent"], hit["evidence"]].add(hit["geography"])
    selected = {}
    for intent in sorted(INTENTS):
        candidates = sorted((k for k in lookup if k[0] == intent),
                            key=lambda k: fingerprint(["r3-human-sample/1", *k]))
        lengths = sorted(len(lookup[k]["passage"]) for k in candidates)
        predicates = (
            ("wrong_location_signal", lambda k: bool(tags[k] & {"cross_country", "explicit_wrong_location"})),
            ("ambiguous_location_signal", lambda k: "unknown_or_other" in tags[k]),
            ("short", lambda k: len(lookup[k]["passage"]) <= lengths[len(lengths) // 4]),
            ("long", lambda k: len(lookup[k]["passage"]) >= lengths[3 * len(lengths) // 4]),
            ("same_page_signal", lambda k: "same_source_page" in tags[k]),
        )
        for stratum, eligible in predicates:
            hit = next((k for k in candidates if k not in selected and eligible(k)), None)
            if hit:
                selected[hit] = stratum
        for k in candidates:
            if sum(i == intent for i, _ in selected) == 6:
                break
            selected.setdefault(k, "unrestricted_fill")
    return selected


def import_labels(path, origin, lookup):
    if origin not in {"ai", "human"}:
        raise ValueError("A separate AI or human origin is required")
    rows = csv_rows(path, FIELDS) if path.suffix.lower() == ".csv" else [
        json.loads(line) for line in path.read_text(encoding="utf-8-sig").splitlines() if line.strip()]
    result = {}
    for row in rows:
        if (not isinstance(row, dict) or set(row) != set(FIELDS)
                or not all(isinstance(row[f], str) for f in ("intent_id", "evidence_id"))):
            raise ValueError("Invalid judgment fields")
        pair = key(row)
        if pair in result or pair not in lookup:
            raise ValueError("Duplicate or unknown development judgment")
        if (row["judgment_origin"] != origin or row["rubric_version"] != RUBRIC
                or row["evidence_hash"] != evidence_hash(lookup[pair])
                or not isinstance(row["reviewer_identifier"], str) or not row["reviewer_identifier"].strip()
                or not isinstance(row["notes"], str)):
            raise ValueError("Origin, reviewer, rubric or evidence fingerprint differs")
        status = row["judgment_status"]
        grade = row["relevance_grade"]
        if status == "judged":
            if type(grade) not in {str, int} or str(grade) not in {"0", "1", "2", "3"}:
                raise ValueError("Judged grade must be 0–3")
        elif status not in {"unknown", "disputed", "pending"} or grade not in (None, ""):
            raise ValueError("Unresolved judgments must carry no numerical grade")
        if (row["geography"] not in (*GEO, "") or row["freshness"] not in (*FRESHNESS, "")
                or row["supports_complete_answer"] not in ("yes", "no", "unknown", "")):
            raise ValueError("Invalid geography, freshness or answer sufficiency")
        result[pair] = row
    return result


def measure(intent, hits, labels, pool, expected, k):
    ids = list(dict.fromkeys(hits))[:k]
    known = {e: labels[intent, e] for e in pool
             if (intent, e) in labels and labels[intent, e]["judgment_status"] == "judged"}
    result = dict(returned=len(ids), judged=sum(e in known for e in ids),
                  pool_size=len(pool), judged_pool_size=len(known),
                  precision=None, recall=None, rr=None, ndcg=None, geographic_mismatch=None,
                  geography_applicable=0, geography_incompatible=0,
                  complete_evidence_support=None, deferral=None, expected=expected)
    if not known or any(e not in known for e in ids):
        return result
    top = [known[e] for e in ids]
    grades = [int(row["relevance_grade"]) for row in top]
    result["precision"] = sum(g >= 2 for g in grades) / k
    result["rr"] = next((1 / i for i, g in enumerate(grades, 1) if g >= 2), 0)
    if len(known) == len(pool):
        ideal = sorted((int(r["relevance_grade"]) for r in known.values()), reverse=True)
        relevant = sum(g >= 2 for g in ideal)
        result["recall"] = sum(g >= 2 for g in grades) / relevant if relevant else None
        def dcg(scores):
            return sum((2 ** g - 1) / math.log2(i + 2) for i, g in enumerate(scores[:k]))
        gain = dcg(ideal)
        result["ndcg"] = dcg(grades) / gain if gain else None
    geo = [r["geography"] for r in top]
    if all(g in GEO[:-1] for g in geo):
        result["geography_applicable"] = denominator = sum(g in ("compatible", "incompatible") for g in geo)
        result["geography_incompatible"] = wrong = geo.count("incompatible")
        result["geographic_mismatch"] = wrong / denominator if denominator else None
    if expected == "local" and all(r["supports_complete_answer"] in ("yes", "no") and
                                   r["freshness"] in FRESHNESS[:-1] for r in top) and all(g in GEO[:-1] for g in geo):
        result["complete_evidence_support"] = any(
            g >= 2 and r["supports_complete_answer"] == "yes"
            and r["geography"] in ("compatible", "not_applicable")
            and r["freshness"] != "current_verification_required" for g, r in zip(grades, top, strict=True))
    return result


def agreement(ai, human, sample):
    pairs = [(int(ai[k]["relevance_grade"]), int(human[k]["relevance_grade"]))
             for k in sample if k in ai and k in human and
             ai[k]["judgment_status"] == human[k]["judgment_status"] == "judged"]
    n = len(pairs)
    if not n:
        return dict(paired=0, exact=None, quadratic_weighted_kappa=None)
    observed = sum((a - b) ** 2 for a, b in pairs) / n
    expected = sum((a - b) ** 2 for a, _ in pairs for _, b in pairs) / n ** 2
    return dict(paired=n, exact=sum(a == b for a, b in pairs),
                quadratic_weighted_kappa=1 - observed / expected if expected else None)


def score(rankings, lookup, labels):
    pools = defaultdict(set)
    for i, e in lookup:
        pools[i].add(e)
    groups = defaultdict(list)
    for name, rows in rankings.items():
        for r in rows:
            for k in (5, 10):
                groups[name, r["method"], r["mode"], r["language"], k].append(
                    measure(r["intent"], [h["evidence"] for h in r["hits"]], labels, pools[r["intent"]],
                            r["expected"], k) | {"intent": r["intent"]})
    output = {}
    for group, rows in groups.items():
        summary = {}
        for metric in ("precision", "recall", "rr", "ndcg", "complete_evidence_support"):
            values = [r[metric] for r in rows if r["expected"] == "local" and r[metric] is not None]
            summary[metric] = dict(value=mean(values) if values else None, valid_intents=len(values))
        denominator = sum(r["geography_applicable"] for r in rows)
        summary["geographic_mismatch"] = dict(
            value=sum(r["geography_incompatible"] for r in rows) / denominator if denominator else None,
            applicable_hits=denominator, valid_intents=sum(r["geographic_mismatch"] is not None for r in rows))
        output["/".join(map(str, group))] = dict(
            summary=summary, by_intent=rows,
            no_answer=dict(expected_intents=sum(r["expected"] != "local" for r in rows),
                           deferral_score=None, reason="No answer or deferral decisions were recorded"))
    return output


def export(lookup, selected):
    REVIEW.mkdir(exist_ok=True)
    def publish(name, content):
        path = REVIEW / name
        if path.exists():
            if path.read_bytes() == content:
                return
            raise ValueError(f"Existing review export differs: {name}")
        with path.open("xb") as stream:
            stream.write(content)
    def jsonl(name, rows):
        publish(name, "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows).encode())
    def spreadsheet(name, columns, rows):
        stream = io.StringIO(newline="")
        writer = csv.DictWriter(stream, columns)
        writer.writeheader()
        writer.writerows(rows)
        publish(name, stream.getvalue().encode("utf-8-sig"))
    order = sorted(selected, key=lambda k: fingerprint(["r3-human-display/1", *k]))
    jsonl("ai_input.jsonl", (r | {"evidence_hash": evidence_hash(r)} for r in lookup.values()))
    spreadsheet("human_sample.csv", (*EVIDENCE, "evidence_hash"),
                (lookup[k] | {"evidence_hash": evidence_hash(lookup[k])} for k in order))
    for origin, keys in (("ai", lookup), ("human", order)):
        rows = [
            dict.fromkeys(FIELDS, "") | dict(intent_id=k[0], evidence_id=k[1],
                judgment_origin=origin, rubric_version=RUBRIC, evidence_hash=evidence_hash(lookup[k]),
                judgment_status="pending") for k in keys]
        if origin == "human":
            spreadsheet("human_judgment_template.csv", FIELDS, rows)
        else:
            jsonl("ai_judgment_template.jsonl", rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("prepare", "score"))
    parser.add_argument("--ai", type=Path)
    parser.add_argument("--human", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    lookup, ranks, hashes, coverage = load()
    selected = human_sample(lookup, ranks)
    if args.mode == "score":
        if not args.output or not (args.ai or args.human):
            parser.error("score requires --output and at least one judgment file")
        if args.output.exists() or RESULTS.resolve() in args.output.resolve().parents:
            parser.error("Use a new score output path outside the accepted results")
        ai = import_labels(args.ai, "ai", lookup) if args.ai else {}
        human = import_labels(args.human, "human", lookup) if args.human else {}
        save_json(args.output, dict(ai=score(ranks, lookup, ai) if args.ai else None,
                                   human=score(ranks, lookup, human) if args.human else None,
                                   human_sample_agreement=agreement(ai, human, selected),
                                   judged_counts={origin: Counter(r["judgment_status"] for r in labels.values())
                                                  for origin, labels in (("ai", ai), ("human", human))}))
    else:
        export(lookup, selected)
        save_json(REVIEW / "verification.json", dict(
            accepted_sha256=hashes, audited_rankings=coverage, pairs=len(lookup),
            distinct_evidence=len({e for _, e in lookup}), human_sample=len(selected),
            sample_strata=Counter(selected.values()), sample_by_intent=Counter(i for i, _ in selected)))
        ledger = read(RESULTS / "hosted_budget_receipt.json")
        if (Counter(a["status"] for a in ledger["attempts"]) != {"succeeded": 52}
                or sum(a["usage"] for a in ledger["attempts"]) != ledger["provider_tokens"]
                or ledger["provider_tokens"] != 177142 or ledger["provider_cost_usd"] != 0.00354284):
            raise ValueError("Hosted usage receipt differs from accepted execution")
        save_json(REVIEW / "experiment_summary.json", dict(
            hosted={k: v for k, v in ledger.items() if k != "attempts"} |
                   {"successful_requests": 52, "failed_requests": 0},
            results={name: read(RESULTS / f"{name}-metrics.json") for name in ranks},
            resources={name: read(RESULTS / f"{name}-resources.json") for name in ranks if name != "lexical"},
            local=read(RESULTS / "phase-local-structure-384-0--body_only.json"),
            human_judgments="pending"))
        save_json(REVIEW / "progress.json", dict(
            status="review_ready", judgments="pending", blind_evaluation="untouched",
            accepted_progress_sha256=digest(RESULTS / "progress.json"),
            artifacts={p.name: digest(p) for p in sorted(REVIEW.iterdir())
                       if p.is_file() and p.name != "progress.json" and p.suffix in {".json", ".jsonl", ".csv", ".md"}
                       and (p.name in {"verification.json", "experiment_summary.json"} or
                            p.name.startswith(("ai_", "human_", "threshold_", "translation_", "REVIEW_")))}))


if __name__ == "__main__":
    main()
