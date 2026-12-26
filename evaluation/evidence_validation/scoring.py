"""Score only sealed development rankings, after the independent AI lock."""

from collections import Counter, defaultdict
from pathlib import Path
import sys

from evaluation.geographic_hybrid import __main__ as hybrid
from . import adjudication as a

review = a.review


def locked(rows):
    limit = review.read(a.OUT / "ai_lock.json")
    path = a.OUT / "ai_judgments_300.jsonl"
    require = a.require
    require(limit["pairs"] == 300 and limit["status"] == "locked" and a.digest(path) == limit["sha256"]
            and a.digest(a.OUT / "progress.json") == limit["progress_sha256"], "Adjudication lock differs")
    a.progress(rows)
    return review.import_labels(path, "ai", {review.key(r): r for r in rows})


def adjudicated_scores(rows, pool, labels):
    scores = hybrid.score(rows, pool, labels)
    # Unknown/ambiguous is a reviewed geography state. The unchanged geographic denominator is compatible + incompatible.
    for row in scores:
        categories = row["evidence_geography"]
        if row["judged"] == row["returned"] and sum(categories.get(g,0) for g in review.GEO) == row["returned"]:
            wrong = categories["incompatible"]
            applicable = categories["compatible"] + wrong
            row.update(geography_incompatible=wrong, geography_applicable=applicable,
                       geographic_mismatch=wrong/applicable if applicable else None)
    return scores


def evaluate():
    packet = a.packet()
    new = locked(packet)
    historical_evidence, old, human = hybrid.frozen_labels()
    a.require(not (new.keys() & old.keys()) and len(old) == 517, "Historical and new review overlap")
    pool = historical_evidence | {review.key(r):r for r in packet}
    labels = old | new
    frozen = review.read(a.INPUTS / "development_rankings.json")
    keys = {(r["intent"], h["evidence_id"]) for r in frozen for h in r["hits"]}
    expected = {(i, lang, policy) for i in review.INTENTS for lang in ("en","he","ru")
                for policy in ("scoped_dense","scoped_lexical","scoped_hybrid")}
    expected.update((i,lang,"unfiltered_dense") for i in hybrid.BASELINE for lang in ("en","he","ru"))
    a.require(len(expected) == len(frozen) and expected == {(r["intent"],r["language"],r["policy"]) for r in frozen}
              and len(keys) == 366 and keys <= pool.keys() and len(pool) == 817,
              "Sealed development ranking or pool membership differs")
    for row in frozen:
        for hit in row["hits"]:
            pair = row["intent"], hit["evidence_id"]
            evidence = pool[pair]
            loc = hit["channels"][0]["provenance_locator"]
            a.require((loc["revision"], loc["source_url"], loc["title"]) ==
                      (evidence["revision"], evidence["source_url"], evidence["source_title"])
                      and labels[pair]["evidence_hash"] == review.evidence_hash(evidence),
                      "Ranked evidence source or fingerprint differs")
    output = {}
    for origin, mapping in (("ai",labels),("historical_human",human)):
        scores = adjudicated_scores(frozen,pool,mapping)
        categories = {c:[s for s in scores if s["applicability"] == c]
                      for c in ("local","bounded_absence","current_verification")}
        output[origin] = dict(summary=hybrid.summary(scores), per_query=scores,
                              by_intent_category={k:hybrid.summary(v) for k,v in categories.items()})
    pool_by_intent = defaultdict(Counter)
    for key, evidence in pool.items():
        row = labels.get(key)
        pool_by_intent[key[0]].update(["registered_plus_returned", "numeric" if row and
                                       row["judgment_status"] == "judged" else "unjudged_or_uncertain"])
    a.freeze(a.OUT / "development_metrics.json", dict(
        schema="travelmind.development-evidence-metrics/1", independent_intents=12, variants=36,
        baseline_variants=9, pool_description="Historical registered evidence plus 4C returned evidence",
        pool_pairs=len(pool), returned_pairs=len(keys), historical_ai_labels=len(old), new_ai_labels=len(new),
        numeric_new_labels=sum(r["judgment_status"] == "judged" for r in new.values()),
        new_grade_counts=dict(Counter(str(r["relevance_grade"]) for r in new.values())),
        pool_by_intent=pool_by_intent, **output))
    a.freeze(a.OUT / "matched_cohort.json", dict(intents=list(hybrid.BASELINE), paired_variants=9,
        **{origin:[r for r in dataset["summary"] if r["cohort"] == "paired_global_subset"]
           for origin,dataset in output.items()}))
    diagnose(frozen,pool,labels,new)


def diagnose(rows,pool,labels,new):
    incompatible = {}
    weak = Counter()
    repeated = Counter()
    for row in rows:
        seen = set()
        for hit in row["hits"]:
            pair = row["intent"],hit["evidence_id"]
            label = labels[pair]
            passage = pool[pair]["passage"]
            if passage in seen:
                repeated.update([row["policy"]])
            seen.add(passage)
            if label["geography"] == "incompatible" and pair[0] in ("D02","D09"):
                case = incompatible.setdefault(pair,dict(intent_id=pair[0], evidence_id=pair[1],
                    label_origin="new_ai" if pair in new else "historical_ai",
                    source_url=pool[pair]["source_url"],grade=label["relevance_grade"],note=label["notes"],
                    passage=passage, article_scope=hit["article_geography"]["scope"], returned_in=[]))
                case["returned_in"].append([row["policy"],row["language"]])
            if hit["passage_location"] != "verified_entity" and hit["catalog_id"]:
                weak.update([row["policy"]])
    a.freeze(a.OUT/"failure_analysis.json",dict(wrong_place_D02_D09=list(incompatible.values()),
        linked_catalog_unverified_occurrence_slots=weak, exact_repeated_passage_slots_within_lists=repeated,
        interpretation="Repeated language or policy slots reuse intent/evidence judgments. Clear mismatches are adjudicated independently of the article eligibility tag."))


HUMAN_REVIEW_CONTRACT = "travelmind.human-review-validation/2"
HUMAN_JUDGMENT_VALUES = {
    "relevance_grade": ("", "0", "1", "2", "3"),
    "geography": review.GEO,
    "freshness": review.FRESHNESS,
    "supports_complete_answer": ("yes", "no", "unknown"),
}


def human_row_issues(row, original):
    issues = []
    if review.evidence_hash(row) != review.evidence_hash(original):
        issues.append("immutable evidence fields differ")
    needs_note = []
    for field, allowed in HUMAN_JUDGMENT_VALUES.items():
        value = row[field]
        if value not in allowed:
            issues.append(f"invalid {field}={value!r}")
        if value in ("", "unknown", "ambiguous", "disputed"):
            needs_note.append(f"{field}={value!r}")
    if needs_note and not row["notes"].strip():
        issues.append(f"explanatory notes required for {', '.join(needs_note)}")
    return issues


def human_agreement(ai, human):
    result = review.agreement(ai, human, human)
    result["relevance_exact_rate"] = result["exact"] / result["paired"] if result["paired"] else None
    matrices = {field: defaultdict(Counter) for field in HUMAN_JUDGMENT_VALUES}
    disagreements = []
    for key, owner in human.items():
        assistant = ai[key]
        differences = {}
        for field, matrix in matrices.items():
            h, a_value = owner[field], assistant[field]
            if field == "relevance_grade" and (
                    owner["judgment_status"] != "judged" or assistant["judgment_status"] != "judged"):
                continue
            matrix[str(h)][str(a_value)] += 1
            if h != a_value:
                differences[field] = {"human": h, "ai": a_value}
        significance = []
        for field, difference in differences.items():
            pair = set(difference.values())
            if field == "relevance_grade" and max(pair) - min(pair) >= 2:
                significance.append("relevance_gap_at_least_two")
            if field == "geography" and pair == {"compatible", "incompatible"}:
                significance.append("opposing_geographic_judgments")
            if field == "freshness" and "current_verification_required" in pair:
                significance.append("current_verification_disagreement")
            if field == "supports_complete_answer" and pair == {"yes", "no"}:
                significance.append("complete_answer_support_disagreement")
        if significance:
            disagreements.append(dict(intent_id=key[0], evidence_id=key[1],
                                      reasons=significance, differences=differences))
    result["dimensions"] = {}
    for field, matrix in matrices.items():
        total = sum(sum(counts.values()) for counts in matrix.values())
        exact = sum(counts[label] for label, counts in matrix.items())
        result["dimensions"][field] = dict(paired=total, exact=exact,
            exact_rate=exact / total if total else None, confusion_human_rows_ai_columns=matrix)
    result["significant_disagreements"] = disagreements
    return result


def reconcile(completed, reviewer_id):
    source = review.csv_rows(a.OUT / "human_review_60.csv", (*review.EVIDENCE,*review.BLANK))
    receipt = review.read(a.OUT / "human_sample_receipt.json")
    a.require(a.digest(a.OUT / "human_review_60.csv") == receipt["sha256"], "Frozen human packet differs")
    reference = {review.key(r):r for r in source}
    filled = review.csv_rows(completed, (*review.EVIDENCE,*review.BLANK))
    a.require(len(filled) == len({review.key(r) for r in filled}) == 60 and
              {review.key(r) for r in filled} == reference.keys() and reviewer_id.strip(),
              "Completed human sample IDs differ")
    judgments = {}
    errors = []
    for record_number, row in enumerate(filled, 1):
        pair = review.key(row)
        issues = human_row_issues(row, reference[pair])
        if issues:
            errors.append(f"record {record_number} {pair[0]}/{pair[1]}: {', '.join(issues)}")
            continue
        grade = row["relevance_grade"]
        judgments[pair] = {k:row[k] for k in review.BLANK} | dict(
            intent_id=pair[0], evidence_id=pair[1], relevance_grade=int(grade) if grade else None,
            judgment_status="judged" if grade else "unknown", judgment_origin="human",
            reviewer_identifier=reviewer_id, rubric_version=review.RUBRIC, evidence_hash=review.evidence_hash(row))
    a.require(not errors, "Invalid human review records:\n" + "\n".join(errors))
    ai = locked(a.packet())
    a.freeze(a.OUT/"human_reconciliation.json", dict(source_sha256=a.digest(completed), origin="human",
        reviewer=reviewer_id, validation_contract=HUMAN_REVIEW_CONTRACT,
        results=human_agreement(ai, judgments), sample=dict(pairs=len(judgments),
            intents=len({key[0] for key in judgments}), sampling="five stratified pairs per development intent",
            independent_human_rationale_count=sum(bool(row["notes"].strip()) for row in judgments.values()),
            limitations="Development sample only. Paired language variants share an intent. Sparse labels and missing rationales limit interpretation."),
        judgments=list(judgments.values())))


if __name__ == "__main__":
    if len(sys.argv) == 1:
        evaluate()
    else:
        a.require(len(sys.argv) == 4 and sys.argv[1] == "reconcile", "Expected reconcile <completed.csv> <reviewer>")
        reconcile(Path(sys.argv[2]),sys.argv[3])
