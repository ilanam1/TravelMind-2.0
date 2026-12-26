"""Summarize the accepted scorer output after verifying the AI lock."""
from collections import Counter
import csv
import io

from evaluation.chunking_readiness.embedding_r3 import review
from evaluation.corpus_pilot.source import digest, save_json
from .ai_development_review import FINAL, MANIFEST, ROOT, inputs, state


def distribution(labels):
    columns = ("relevance_grade", "geography", "freshness", "supports_complete_answer", "judgment_status")
    return {key: Counter(str(row[key]) if row[key] not in ("", None) else "unrated" for row in labels.values())
            for key in columns}


def main():
    lock = review.read(MANIFEST)
    if lock["status"] != "locked" or lock["reviewed"] != 506 or lock["ai_completed_sha256"] != digest(FINAL):
        raise ValueError("The AI file must be finalized before accessing the human review")
    evidence, _, lookup, hashes = inputs()
    batch_rows, _ = state(evidence, lookup, hashes)
    ai = review.import_labels(FINAL, "ai", lookup)
    if list(ai.values()) != batch_rows:
        raise ValueError("AI file differs from the checkpointed judgments")
    human_path = ROOT / "human_completed.csv"
    human_sha = digest(human_path)
    human = review.import_labels(human_path, "human", lookup)
    sample = review.csv_rows(ROOT / "human_sample.csv", (*review.EVIDENCE, "evidence_hash"))
    pairs = set(map(review.key, sample))
    statuses = Counter(row["judgment_status"] for row in human.values())
    if len(sample) != 72 or human.keys() != pairs or statuses != {"judged": 71, "unknown": 1} or {
            row["reviewer_identifier"] for row in human.values()} != {"ilan-reviewer-01"}:
        raise ValueError("Human review does not match accepted independent sample")
    matrix = [[0] * 4 for _ in range(4)]
    disagreements = []
    counters = {field: Counter() for field in ("geography", "freshness", "supports_complete_answer")}
    for key in sorted(pairs):
        a, h = ai[key], human[key]
        both = a["judgment_status"] == h["judgment_status"] == "judged"
        if both:
            matrix[int(h["relevance_grade"])][int(a["relevance_grade"])] += 1
        differing = []
        if both and str(a["relevance_grade"]) != str(h["relevance_grade"]):
            differing.append("relevance_grade")
        for field, counts in counters.items():
            if a[field] in ("", "unknown", None) or h[field] in ("", "unknown", None):
                counts["unrated"] += 1
            else:
                counts["paired"] += 1
                counts["exact"] += a[field] == h[field]
                if a[field] != h[field]:
                    differing.append(field)
        if not both:
            differing.append("unresolved_relevance")
        if differing:
            disagreements.append(dict(
                intent_id=key[0], evidence_id=key[1], source_title=lookup[key]["source_title"],
                source_url=lookup[key]["source_url"], differences=";".join(differing),
                **{f"{o}_{field}": row[field] for o, row in (("ai", a), ("human", h))
                   for field in ("judgment_status", "relevance_grade", *counters, "notes")}))
    scored = review.read(ROOT / "r3_development_scores.json")
    ordinal = review.agreement(ai, human, pairs)
    if scored["human_sample_agreement"] != ordinal:
        raise ValueError("Accepted score artifact disagrees with paired evaluation")
    save_json(ROOT / "agreement_report.json", dict(
        independent_sample_pairs=len(pairs), relevance=ordinal,
        confusion_matrix=dict(human_rows=[0, 1, 2, 3], ai_columns=[0, 1, 2, 3], counts=matrix),
        classification_agreement={f: dict(exact=c["exact"], paired=c["paired"], unrated=c["unrated"],
                                         rate=c["exact"] / c["paired"] if c["paired"] else None)
                                  for f, c in counters.items()},
        disagreement_or_unresolved_pairs=len(disagreements),
        distributions={"ai": distribution(ai), "human": distribution(human)},
        ai_sha256=lock["ai_completed_sha256"], human_sha256=human_sha))
    # Prefix spreadsheet formula-like text while retaining the original notes in their locked sources.
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, list(disagreements[0]))
    writer.writeheader()
    for row in disagreements:
        writer.writerow({k: "'" + v if isinstance(v, str) and v.lstrip().startswith(("=", "+", "-", "@"))
                         else v for k, v in row.items()})
    csv_path = ROOT / "disagreement_cases.csv"
    temp = csv_path.with_suffix(".tmp")
    temp.write_bytes(stream.getvalue().encode("utf-8-sig"))
    temp.replace(csv_path)
    comparison = {}
    for origin in ("ai", "human"):
        comparison[origin] = {
            group: item["summary"] | {
                "judged_returned": sum(r["judged"] for r in item["by_intent"]),
                "returned": sum(r["returned"] for r in item["by_intent"])}
            for group, item in scored[origin].items()}
    save_json(ROOT / "configuration_comparison.json", dict(
        development_only=True, recall_scope="frozen pooled evidence per intent",
        results=comparison,
        hebrew_guarded_hybrid_by_intent={
            group: item["by_intent"] for group, item in scored["ai"].items()
            if group.endswith("/hybrid/country_guard/he/10")}))
    if digest(human_path) != human_sha or digest(FINAL) != lock["ai_completed_sha256"]:
        raise ValueError("A locked judgment artifact changed during evaluation")
    review.load()
    products = ("r3_development_scores.json", "agreement_report.json",
                "disagreement_cases.csv", "configuration_comparison.json")
    save_json(MANIFEST, lock | dict(evaluation_status="scored", human_completed_sha256=human_sha,
                                  products={name: digest(ROOT / name) for name in products}))


if __name__ == "__main__":
    main()
