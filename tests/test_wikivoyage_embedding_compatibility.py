"""Focused tests for the offline hosted-tokenizer compatibility experiment."""
from collections import Counter

import pytest

from evaluation.chunking_pilot import core, run, sample
from evaluation.chunking_readiness.compatibility import HERE, OUT, PROFILES, REVIEW_FRAGMENTS, select
from evaluation.chunking_readiness.preflight import component_count
from evaluation.chunking_readiness.retrieval_materials import read_intents
from evaluation.chunking_readiness.tokenizer import OpenAITokenCounter


@pytest.fixture(scope="module")
def counter():
    pytest.importorskip("tiktoken")
    if not (HERE / "cl100k_base.tiktoken").is_file():
        pytest.skip("Install the explicitly pinned offline cl100k_base ranks asset")
    return OpenAITokenCounter(HERE / "cl100k_base.tiktoken")


def test_cl100k_known_tokens_and_literal_special_markers(counter):
    assert counter.encoding.encode_ordinary("hello world") == [15339, 1917]
    text = "<|endoftext|> שלום. Привет! Café"
    ids = counter.encoding.encode_ordinary(text)
    assert counter.encoding.decode(ids) == text
    assert counter.count(text) == counter.count(text, special=False) == len(ids)
    assert 100257 not in ids
    with pytest.raises(UnicodeEncodeError):
        counter.count("\ud800")


def test_rejects_altered_encoding_asset(tmp_path):
    invalid = tmp_path / "cl100k_base.tiktoken"
    invalid.write_bytes(b"invalid")
    with pytest.raises(ValueError, match="fingerprint"):
        OpenAITokenCounter(invalid)


def test_context_count_is_for_the_exact_assembled_input(counter):
    body = " The local guide. " * 19
    row = {"family": "narrative", "section_path": "Introduction", "title": "Harbor"}
    prefix, payload, count, assembled, _ = core.render(body, row, "literal_header", counter, 384)
    assert prefix and payload == prefix + body
    assert count == counter.count(body)
    assert assembled == counter.count(payload)
    assert counter.count("hel") + counter.count("lo") != counter.count("hello")


@pytest.mark.parametrize("overlap", (0, 24))
def test_reconstructs_unicode_source_under_candidate_budget(counter, overlap):
    text = ("Cafe\u0301. ירושלים, 日本語, Санкт-Петербург.\n\n" * 170).rstrip()
    spans = core.split(text, counter, 384, overlap)
    assert len(spans) > 1
    assert "".join(text[s.core_start:s.end] for s in spans) == text
    for span in spans:
        assert counter.count(text[span.start:span.end]) <= 384
        assert counter.count(text[span.start:span.core_start]) <= overlap


def test_policy_and_tokenizer_change_identity(counter):
    chunk = {
        "article": {"site": "enwikivoyage"}, "snapshot_sha256": b"s" * 32,
        "parent_occurrence_id": "a", "source_text_ref": {"prepared_text_sha256": b"t" * 32},
        "tokenizer": counter.identity, "policy": {"config_sha256": b"p" * 32},
        "ordinal": 0, "body_start_cp": 0, "body_end_cp": 1, "embedding_input_sha256": b"e" * 32,
    }
    identifier = core.chunk_id(chunk)
    assert identifier == core.chunk_id(chunk)
    assert identifier != core.chunk_id(chunk | {"policy": {"config_sha256": b"q" * 32}})
    assert identifier != core.chunk_id(chunk | {
        "tokenizer": counter.identity | {"options_sha256": b"q" * 32}})


def test_sample_selection_is_stable_and_has_both_families():
    records = sample.read(run.OUT / "sample.json")["records"]
    selected = select(records, set())
    assert selected == select(reversed(records), set())
    assert Counter(r["family"] for r in selected) == {"narrative": 20, "listing": 20}
    assert all(r["id"] not in REVIEW_FRAGMENTS and r["eligibility"] == "index_eligible" for r in selected)


def test_frozen_results_account_for_all_parents_and_profiles():
    cfg = sample.read(OUT / "compatibility_config.json")
    frozen = sample.read(OUT / "compatibility_sample.json")
    expected = {r["id"] for r in frozen["records"]}
    assert len(expected) == 40
    assert set(cfg["configurations"]) == set(PROFILES)
    for profile in PROFILES:
        outcome = sample.read(OUT / f"{profile}.json")["outcomes"]
        assert {r["id"] for r in outcome if r["status"] == "emitted"} == expected
        assert len(outcome) == 40


def test_intent_language_versions_share_one_split():
    intents = read_intents()
    assert Counter(r["split"] for r in intents) == {"development": 12, "blind": 24}
    assert sum(len(r["queries"]) for r in intents) == 108
    assert all(set(r["queries"]) == {"en", "he", "ru"} for r in intents)


def test_component_validation_detects_indirect_cross_split_bridge():
    rows = [
        {"id": "dev", "page_id": "1", "exact_group": "a"},
        {"id": "bridge_left", "page_id": "2", "exact_group": "a"},
        {"id": "bridge_right", "page_id": "2", "exact_group": "b"},
        {"id": "blind", "page_id": "3", "exact_group": "b"},
    ]
    anchors = [("dev", "development"), ("blind", "blind")]
    with pytest.raises(ValueError, match="bridge"):
        component_count(rows, anchors)
    assert component_count([r for r in rows if r["id"] != "bridge_right"], anchors) == (2, 2)
