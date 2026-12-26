"""Test-only lifecycle assertions for the approved historical benchmark ledger."""

from evaluation.chunking_readiness.embedding_r3 import blind_context_v2 as successor

PRE_DISPATCH = "00b55fca5665d5acb27eafbfce152a0491271787719eb8580ee1335acb424856"
SEALED = "972ef6e4256929b53fbefc33f594130a5156917d942d9cd3c69c6329ce9d6199"


def accepted_ledger(path, initial_sha):
    base = successor.base
    assert initial_sha == PRE_DISPATCH
    current = base.digest(path)
    original = base.review.read(base.OUT / "integrity_receipt.json")
    assert original["ledger_sha256"] == PRE_DISPATCH and current in (PRE_DISPATCH, SEALED)
    rows, pin = base.ledger_rows(path)
    assert pin == original["ledger_authorization_pin"]
    assert len(rows) >= 52 and successor.fingerprint(rows[:52]) == original["ledger_prefix_sha256"]
    if current == PRE_DISPATCH:
        assert len(rows) == 52
        return "pre_dispatch"
    final = base.review.read(successor.OUT / "final_evaluation/integrity_receipt.json")
    execution = final["frozen_execution"]
    assert current == SEALED == final["ledger_sha256"]
    assert len(rows) == final["cumulative_attempts"] == 53
    assert rows[-1] == final["request"] and rows[-1]["id"] == 53 and rows[-1]["status"] == "succeeded"
    assert sum(r["tokens"] for r in rows) == sum(r["usage"] for r in rows) == final["cumulative_tokens"]
    assert original["ledger_prefix_sha256"] == final["ledger_prefix_sha256"]
    assert all(base.digest(successor.STATE / name) == sha for name,sha in execution.items())
    assert base.digest(successor.CANDIDATE) == final["candidate_sha256"]
    assert base.digest(successor.OUT / "owner_approval_lock_fix.json") == final["approval_sha256"]
    return "sealed"
