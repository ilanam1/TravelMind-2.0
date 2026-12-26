"""Offline tests of the Stage 6.23C evaluation-only embedding spend guard (httpx.MockTransport; no real network)."""

import json
from pathlib import Path

import httpx
import numpy as np
import pytest

from evaluation.stage_6_23.c_v1 import embed_queries as eq

COHORT = Path(eq.HERE) / "cohort.json"
KEY = "sk-test-NOT-A-REAL-KEY-0123456789"


def small_plan(n=3):
    inputs = [dict(digest=eq.digest_of(f"query {i}"), text=f"query {i}", case_ids=[f"c{i}"], tokens=3) for i in range(n)]
    tokens = 3 * n
    reserved = int(tokens * eq.TOKEN_RESERVE_FACTOR) + 64
    return dict(cohort_sha256="x", model=eq.MODEL, dimensions=eq.DIMENSIONS, inputs=inputs, unique_inputs=n,
                rejected_locally=[], tokens=tokens, reserved_tokens=reserved, estimated_usd=0.0,
                reserved_usd=reserved * eq.PRICE_USD_PER_MILLION / 1e6)


def vectors(n, dims=eq.DIMENSIONS):
    out = np.random.default_rng(1).normal(size=(n, dims))
    return (out / np.linalg.norm(out, axis=1, keepdims=True)).tolist()


def ok_body(plan, **override):
    n = plan["unique_inputs"]
    body = {"object": "list", "model": eq.MODEL, "usage": {"prompt_tokens": plan["tokens"], "total_tokens": plan["tokens"]},
            "data": [{"object": "embedding", "index": i, "embedding": v} for i, v in enumerate(vectors(n))]}
    body.update(override)
    return body


def run(plan, responses, tmp_path, key=KEY, confirmation=eq.CONFIRMATION):
    calls = []
    queue = list(responses)

    def handler(request):
        calls.append(request)
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        status, body = item
        return httpx.Response(status, json=body)
    return calls, lambda: eq.execute(plan, key, tmp_path, confirmation=confirmation,
                                     transport=httpx.MockTransport(handler), sleep=lambda s: None)


def test_real_cohort_plan_is_inside_the_authorized_envelope():
    plan = eq.build_plan(COHORT)
    assert plan["unique_inputs"] <= eq.MAX_INPUTS and plan["rejected_locally"] == []
    assert plan["reserved_usd"] < eq.CAP_USD and plan["generation_requests"] == 0 and plan["max_requests"] == 1
    cohort = json.loads(COHORT.read_text(encoding="utf-8"))
    security = [c for c in cohort["cases"] if c["kind"] == "security"]
    assert security and not any(c["embed"] for c in security)           # hostile text is never sent to the provider
    texts = {i["text"] for i in plan["inputs"]}
    assert not any(c["query"] in texts for c in security)


def test_local_validation_rejects_bad_inputs():
    for bad in ("", "   ", "x" * 513, "a\x00b", "a\u202eb", None, 5):
        assert not eq.valid_input(bad)
    assert eq.valid_input("מה אפשר לראות?") and eq.valid_input("What is there to see?")


def test_success_persists_vectors_and_redacted_accounting(tmp_path):
    plan = small_plan()
    calls, go = run(plan, [(200, ok_body(plan))], tmp_path)
    result = go()
    assert len(calls) == 1 and result["http_attempts"] == 1 and result["generation_requests"] == 0
    assert result["billed_tokens"] == plan["tokens"] and result["settled_usd"] <= eq.CAP_USD
    request = json.loads(calls[0].content)
    assert request["model"] == eq.MODEL and request["dimensions"] == 1536 and len(request["input"]) == 3
    stored = np.load(tmp_path / "vectors.npz")
    assert set(stored.files) == {i["digest"] for i in plan["inputs"]} and stored[stored.files[0]].dtype == np.dtype("<f4")
    assert abs(float(np.linalg.norm(stored[stored.files[0]])) - 1.0) < 1e-6
    saved = (tmp_path / "embedding_manifest.json").read_text(encoding="utf-8")
    assert KEY not in saved and "query 0" not in saved and '"text_recorded": false' in saved


def test_second_paid_run_is_refused(tmp_path):
    plan = small_plan()
    _, go = run(plan, [(200, ok_body(plan))], tmp_path)
    go()
    calls, again = run(plan, [(200, ok_body(plan))], tmp_path)
    with pytest.raises(eq.GuardStop):
        again()
    assert calls == []


def test_missing_confirmation_or_key_sends_nothing(tmp_path):
    plan = small_plan()
    for kwargs in (dict(confirmation="yes"), dict(key="")):
        calls, go = run(plan, [(200, ok_body(plan))], tmp_path, **kwargs)
        with pytest.raises(eq.GuardStop):
            go()
        assert calls == []


def test_envelope_violations_send_nothing(tmp_path):
    big = small_plan(eq.MAX_INPUTS + 1)
    expensive = {**small_plan(), "reserved_usd": eq.CAP_USD * 2}
    for plan in (big, expensive):
        calls, go = run(plan, [(200, ok_body(small_plan()))], tmp_path)
        with pytest.raises(eq.GuardStop):
            go()
        assert calls == []


def test_one_safe_retry_after_429_then_stop(tmp_path):
    plan = small_plan()
    calls, go = run(plan, [(429, {"error": {}}), (200, ok_body(plan))], tmp_path)
    assert go()["http_attempts"] == 2 and len(calls) == 2
    other = tmp_path / "b"
    calls, go = run(plan, [(429, {}), (429, {}), (200, ok_body(plan))], other)
    with pytest.raises(eq.GuardStop):
        go()
    assert len(calls) == 2                              # never a third attempt


@pytest.mark.parametrize("status", [400, 401, 403, 500, 503])
def test_other_statuses_are_never_resent(tmp_path, status):
    calls, go = run(small_plan(), [(status, {"error": {"message": KEY}}), (200, {})], tmp_path)
    with pytest.raises(eq.GuardStop) as stop:
        go()
    assert len(calls) == 1 and KEY not in str(stop.value)


def test_unknown_transport_outcome_is_never_resent(tmp_path):
    calls, go = run(small_plan(), [httpx.ReadTimeout("slow"), (200, {})], tmp_path)
    with pytest.raises(eq.GuardStop):
        go()
    assert len(calls) == 1


@pytest.mark.parametrize("mutate", [
    lambda b: b.update(model="text-embedding-3-large"),
    lambda b: b.update(data=b["data"][:-1]),
    lambda b: b["data"][0].update(index=7),
    lambda b: b["data"][0].update(embedding=b["data"][0]["embedding"][:-1]),
    lambda b: b["data"][0]["embedding"].__setitem__(0, float("nan")) or b.update(),
    lambda b: b["data"][0].update(embedding=[2.0 * x for x in b["data"][0]["embedding"]]),
    lambda b: b.update(usage={"total_tokens": 10 ** 6}),
    lambda b: b.update(usage={}),
])
def test_invalid_responses_are_rejected_and_nothing_is_saved(tmp_path, mutate):
    plan = small_plan()
    body = ok_body(plan)
    mutate(body)
    text = json.dumps(body, allow_nan=True)
    handler_calls = []

    def handler(request):
        handler_calls.append(1)
        return httpx.Response(200, content=text, headers={"content-type": "application/json"})
    with pytest.raises(eq.GuardStop):
        eq.execute(plan, KEY, tmp_path, confirmation=eq.CONFIRMATION, transport=httpx.MockTransport(handler))
    assert len(handler_calls) == 1 and not (tmp_path / "vectors.npz").exists()


def test_deadline_stops_before_a_request(tmp_path):
    plan = small_plan()
    ticks = iter([0.0, 999.0, 999.0, 999.0])
    calls = []
    with pytest.raises(eq.GuardStop):
        eq.execute(plan, KEY, tmp_path, confirmation=eq.CONFIRMATION,
                   transport=httpx.MockTransport(lambda r: calls.append(r)), clock=lambda: next(ticks))
    assert calls == []
