"""Verify Stage 6.6D.1 isolation and project one real sealed evidence occurrence."""

from pathlib import Path

from evaluation.exact_retrieval import store as exact
from evaluation.lexical_index.retrieval import Candidate
from evaluation.chunking_readiness.embedding_r3 import destination_fix, blind_context_v2
from . import adjudication as a, routing, scoring


def main():
    rows = a.packet()
    a.initialize(rows)
    ai = scoring.locked(rows)
    prior = a.review.read(a.INPUTS / "preservation.json")
    holdout = "fresh_holdout_protocol.json"
    a.require(a.digest(a.INPUTS / holdout) == prior["files"][holdout], "Fresh holdout protocol differs")
    blind = blind_context_v2.base
    final = a.review.read(blind_context_v2.OUT / "final_evaluation/integrity_receipt.json")
    a.require(a.digest(blind.LEDGER) == final["ledger_sha256"] ==
              "972ef6e4256929b53fbefc33f594130a5156917d942d9cd3c69c6329ce9d6199"
              and all(a.digest(blind_context_v2.STATE / name) == sha
                      for name,sha in final["frozen_execution"].items()), "Historical blind seal differs")
    attempts,pin = blind.ledger_rows()
    a.require(len(attempts) == 53 and attempts[-1] == final["request"] and
              blind_context_v2.fingerprint(attempts[:52]) == final["ledger_prefix_sha256"],
              "Historical benchmark ledger rows differ")
    historical = destination_fix.protected_hashes()
    accepted = a.review.read(destination_fix.OUT / "progress.json")["accepted_hashes"]
    ledger_key, = (key for key in accepted if Path(key).name == "hosted-budget.sqlite")
    a.require(historical == accepted | {ledger_key:final["ledger_sha256"]}, "Accepted development artifact differs")
    study = next(e for e in rows if e["intent_id"] == "D08" and
                 ai[a.review.key(e)]["supports_complete_answer"] == "yes")
    rankings = a.review.read(a.INPUTS/"development_rankings.json")
    hit = next(h for row in rankings if row["intent"] == study["intent_id"] for h in row["hits"]
               if h["evidence_id"] == study["evidence_id"])
    with exact.Store() as reader:
        chunk = reader.chunk(hit["chunk_id"])
        local = dict(chunk=chunk,geography=reader.geography(chunk),passage_location=hit["passage_location"],
                     candidates=[Candidate(**row) for row in hit["channels"]])
        projected = routing.project(local, routing.UnderstoodQuery(study["query_en"],"en"), {})
        a.require(projected.evidence_id == study["evidence_id"] and projected.revision == study["revision"]
                  and projected.url == study["source_url"] and projected.passage == study["passage"]
                  and reader.seal["ledger_sha256"] == prior["embedding_ledger_sha256"],
                  "Real sealed evidence projection differs")
    a.freeze(a.OUT/"fresh_holdout_preservation.json",dict(
        source=str((a.INPUTS/holdout).relative_to(a.HERE.parent.parent)),sha256=prior["files"][holdout],
        independent_intents=24, paired_variants=72, fresh_rankings_executed=False,
        historical_blind_decision="FAIL", historical_blind_seal=final["frozen_execution"]))
    receipt = dict(status="verified", stage_4c_preservation=a.digest(a.INPUTS/"preservation.json"),
        stage_4c_artifacts=prior["files"], benchmark_ledger_sha256=final["ledger_sha256"],
        benchmark_authorization_pin=pin, historical_dev_checked=len(historical),
        historical_judgment_sha256={path.name:a.digest(path) for path in (
            a.review.REVIEW/"ai_completed.jsonl", a.review.REVIEW/"human_completed.csv",
            destination_fix.OUT/"additional_ai_judgments.jsonl")},
        projected_real_evidence=dict(evidence_id=projected.evidence_id,chunk_id=projected.chunk_id,
            revision=projected.revision,snapshot_sha256=projected.snapshot),
        provider_calls=0,web_searches=0,
        stage_artifact_sha256={p.name:a.digest(p) for p in sorted(a.OUT.iterdir())
                               if p.is_file() and p.name not in ("integrity.json","human_reconciliation.json")})
    a.freeze(a.OUT/"integrity.json",receipt)
    print("Verified sealed development, historical ledger, holdout protection and real evidence provenance.")


if __name__ == "__main__":
    main()
