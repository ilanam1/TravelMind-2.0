import pytest

from evaluation.chunking_full import run
from test_wikivoyage_chunking_pilot import Count, cfg, seed


def emit(d, v, holds=None):
    return run.prepare_parent(d, v, 10, holds or {}, Count(),
                              {"scope": "full", "policy": cfg()}, "01"*32, "02"*32)


def test_publication_roundtrip_and_interruption(tmp_path):
    row, decision = seed()
    prepared = emit(row, decision)
    target = tmp_path / "partition-0010"

    def interrupted():
        yield prepared
        raise InterruptedError("simulated before publication")

    with pytest.raises(InterruptedError):
        run.publish(target, "pin", interrupted())
    assert not target.exists()
    receipt = run.publish(target, "pin", iter([prepared]))
    assert run.checkpoint(target, "pin") == receipt
    assert list(run.records(target / "chunks.parquet")) == prepared[0]
    assert list(run.records(target / "outcomes.parquet")) == [prepared[1]]
    with pytest.raises(ValueError, match="pin"):
        run.checkpoint(target, "different")
    file = target / "outcomes.parquet"
    file.write_bytes(file.read_bytes()[:-1])
    with pytest.raises(ValueError):
        run.checkpoint(target, "pin")
    assert target.exists()


def test_exact_hold_and_eligibility():
    row, decision = seed()
    single = row | {"family": "narrative", "text": "界"}
    held = dict(partition=10, prepared_character="界", revision=row["revision"],
                pinned_source_url=row["source_url"], section_sha256=row["raw_sha256"])
    with pytest.raises(ValueError, match="review_required"):
        emit(single, decision)
    chunks, outcome, _ = emit(single, decision, {row["id"]: held})
    assert chunks == [] and outcome["status"] == "held" and outcome["eligibility"] == "index_eligible"
    with pytest.raises(ValueError, match="evidence"):
        emit(single, decision, {row["id"]: held | {"revision": "wrong"}})
    for status in ("excluded", "quarantine", "metadata_only"):
        chunks, outcome, _ = emit(row, decision | {"eligibility": status, "reason": status})
        assert not chunks and outcome["status"] == "not_admitted"


def test_sampling_selects_holds_without_expanding_scope():
    assert run.selected("fragment", 54, "trial", {"fragment": {}})
    assert not run.selected("unrelated", 54, "trial", {})
    assert run.selected("unrelated", 54, "full", {})
    selected = {str(i) for i in range(1000) if run.selected(str(i), 8, "trial", {})}
    assert selected == {str(i) for i in reversed(range(1000)) if run.selected(str(i), 8, "trial", {})}
    assert 0 < len(selected) < 1000
