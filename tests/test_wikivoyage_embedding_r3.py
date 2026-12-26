"""Offline checks for R3 admission, retrieval, receipts and hosted recovery."""
from types import SimpleNamespace

import numpy as np
import pytest
import requests

from evaluation.chunking_readiness.compatibility import REVIEW_FRAGMENTS
from evaluation.chunking_readiness.embedding_r3 import adapters, inputs, ranking, runner, storage


def test_approved_hold_is_exact_and_queries_are_development_only(tmp_path, monkeypatch):
    monkeypatch.setattr(inputs, "OUT", tmp_path)
    approval = inputs.authorization()
    assert set(approval["holds"]) == REVIEW_FRAGMENTS
    disposition = inputs.sample.read(tmp_path / "fragment_disposition_v2.json")
    assert disposition["effective"] and not disposition["upstream_eligibility_changed"]
    assert all(row["preserve_independent_listings"] for row in disposition["occurrences"])
    assert set(i for i, _ in inputs.development()) == {f"D{i:02}" for i in range(1, 13)}
    assert len(inputs.development()) == 36


def test_roles_and_padded_batches():
    assert adapters.E5Counter.format("שלום", "document") == "passage: שלום"
    assert adapters.E5Counter.format("Привет", "query") == "query: Привет"
    assert adapters.HostedCounter.format("你好", "query") == "你好"
    rows = [(str(i), "small", 3) for i in range(8)] + [("big", "payload", 10)]
    assert [len(b) for b in runner.batches(rows, 8, 15, padded=True)] == [5, 3, 1]
    assert runner.input_key("m", "query", "same") != runner.input_key("m", "document", "same")


def test_pinned_e5_counts_actual_role_and_special_tokens():
    asset = adapters.ASSETS / "tokenizer.json"
    if not asset.is_file():
        pytest.skip("Approved pinned E5 tokenizer asset is absent")
    inputs.local_assets()
    counter = adapters.E5Counter(asset)
    body = "Jerusalem — ירושלים — Иерусалим"
    document = counter.format(body, "document")
    query = counter.format(body, "query")
    assert counter.count(body) == len(counter.ids(document))
    assert counter.ids(document) != counter.ids(query)
    assert counter.count(body, special=False) < counter.count(body)


@pytest.mark.parametrize("vectors", ([[1, 2]], [[float("nan")] * 3], [[0, 0, 0]]))
def test_vector_validation(vectors):
    with pytest.raises(ValueError, match="vector"):
        adapters.unit_vectors(vectors, 1, 3)


def test_hosted_mock_response_is_indexed_and_errors_are_redacted():
    def good(*args, **kw):
        assert kw["allow_redirects"] is False and kw["json"]["input"] == ["one", "two"]
        return SimpleNamespace(status_code=200, json=lambda: {
            "model": adapters.HOSTED, "usage": {"total_tokens": 2},
            "data": [{"index": 1, "embedding": [1, 0, 0]}, {"index": 0, "embedding": [0, 2, 0]}],
        })
    adapter = adapters.HostedAdapter("opaque-test", good)
    adapter.dimension = 3
    vectors, usage = adapter.encode(["one", "two"], 2)
    assert usage == 2 and np.allclose(vectors, [[0, 1, 0], [1, 0, 0]])

    def transport(*args, **kw):
        raise requests.ConnectionError("opaque-test")

    with pytest.raises(adapters.RequestFailure, match="outcome unknown") as error:
        adapters.HostedAdapter("opaque-test", transport).encode(["one"], 1)
    assert "opaque-test" not in str(error.value)


def test_ledger_is_durable_and_fails_closed_after_ambiguous_attempt(tmp_path):
    path = tmp_path / "budget.sqlite"
    ledger = storage.Ledger(path, "approved")
    ledger.reserve("interrupted", 1, 20)
    resumed = storage.Ledger(path, "approved")
    with pytest.raises(adapters.Blocked, match="prevents resend"):
        resumed.reserve("interrupted", 1, 20)
    resumed.max_tokens = 22
    with pytest.raises(adapters.Blocked, match="exhausted"):
        resumed.reserve("later", 1, 3)
    with pytest.raises(adapters.Blocked, match="per-request"):
        resumed.reserve("later", 129, 1)
    with pytest.raises(adapters.Blocked, match="fingerprint"):
        storage.Ledger(path, "different")
    assert resumed.receipt()["reserved_tokens"] == 20


def test_hosted_budget_uses_strictest_ceiling(tmp_path):
    ledger = storage.Ledger(tmp_path / "budget.sqlite", "approved")
    ledger.max_spend = 39
    with pytest.raises(adapters.Blocked, match="exhausted"):
        ledger.reserve("cost", 1, 2)
    ledger.reserve("fits", 1, 1)
    ledger.max_requests = 1
    ledger.max_spend = 10_000
    with pytest.raises(adapters.Blocked, match="exhausted"):
        ledger.reserve("request", 1, 1)


def test_hosted_and_local_cannot_overlap(tmp_path):
    path = tmp_path / "execution-lock.sqlite"
    with storage.execution_lock(path):
        with pytest.raises(adapters.Blocked, match="execution lock"):
            with storage.execution_lock(path):
                pytest.fail("Second execution obtained the lock")
    with storage.execution_lock(path):
        pass


def test_budget_accounts_retries_and_reuses_completed_vectors(tmp_path):
    ledger = storage.Ledger(tmp_path / "budget.sqlite", "approved")
    store = storage.VectorStore(tmp_path / "shards", "model", 4)
    class Once(adapters.MockAdapter):
        calls = 0

        def encode(self, payloads, reserved_tokens):
            self.calls += 1
            if self.calls == 1:
                raise adapters.RequestFailure("429", retryable=True)
            return super().encode(payloads, reserved_tokens)
    mock = Once()
    batch = [("a", "travel guide", 4), ("b", "museum", 1)]
    assert runner.encode(store, mock, batch, ledger) is not None
    resumed = storage.VectorStore(tmp_path / "shards", "model", 4)
    assert runner.encode(resumed, mock, batch, ledger) is None
    assert mock.calls == 2 and len(resumed.index) == 2
    receipt = ledger.receipt()
    assert receipt["reserved_tokens"] == 10 and receipt["provider_tokens"] == 5
    with pytest.raises(adapters.Blocked, match="prevents resend"):
        ledger.reserve(receipt["attempts"][0]["batch"], 2, 5)


def test_exact_cosine_preserves_linked_occurrences_and_rejects_corruption(tmp_path):
    store = storage.VectorStore(tmp_path, "pin", 2)
    store.publish(["same", "other"], np.array([[1, 0], [0, 1]], dtype="<f4"), 0)
    locations = {store.index["same"]: ["z", "a"], store.index["other"]: ["b"]}
    ranked = ranking.exact(store, np.array([1, 0], dtype="<f4"), locations, {"a", "z", "b"}, 3)
    assert ranked == [("a", 1.0), ("z", 1.0), ("b", 0.0)]
    shard = tmp_path / store.index["same"][0] / "vectors.npy"
    shard.write_bytes(b"damaged")
    with pytest.raises(ValueError, match="fingerprint"):
        storage.VectorStore(tmp_path, "pin", 2)


def test_lexical_and_fusion_have_stable_ties_and_respect_geography():
    def row(i, term, country):
        return dict(chunk_id=i, chunk_text=term, listing_name=None,
                    article=dict(title="Paris", page_id=i), geography={
                        "direct_geonameid": i, "direct_disposition": "accepted",
                        "country_context_code": country, "country_conflict": False,
                        "district_parent_settlement": None})
    paris, texas = row("1", "Eiffel", "FR"), row("2", "Eiffel", "US")
    lex = ranking.BM25([texas, paris])
    assert [x[0] for x in lex.rank("eiffel", {"1", "2"}, 2)] == ["1", "2"]
    assert ranking.geo_status(paris, texas) == "cross_country"
    uncertain = texas | {"geography": texas["geography"] | {"direct_disposition": "unresolved"}}
    assert ranking.geo_status(paris, uncertain) == "unknown_or_other"
    assert ranking.fusion([("1", 0.9)], [("2", 0.9)], 1)[0][0] == "1"
