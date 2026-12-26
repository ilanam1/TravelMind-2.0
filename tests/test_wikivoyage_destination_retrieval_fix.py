from pathlib import Path
from types import SimpleNamespace

import pytest

from evaluation.chunking_readiness.embedding_r3 import destination_fix as fix, review, ranking
from evaluation.chunking_readiness.embedding_r3.runner import input_key
from _wikivoyage_ledger_lifecycle import accepted_ledger


def place(identifier=None, country=None, scope="settlement", parent=None, conflict=False,
          disposition="corroborated_claim"):
    return dict(scope=scope, direct_disposition="accepted" if identifier else "unresolved",
                direct_geonameid=identifier, country_conflict=conflict,
                country_context_disposition=disposition, country_context_code=country,
                district_parent_settlement={"geonameid": parent} if parent else None)


def test_compatibility_preserves_uncertain_and_resolves_district():
    city = place("Paris", "FR")
    assert fix.compatibility(city, city) == "local"
    assert fix.compatibility(city, place("Lyon", "FR")) == "different_settlement"
    assert fix.compatibility(city, place("Rome", "IT")) == "different_country"
    assert fix.compatibility(city, place(country="FR", scope="district", parent="Paris")) == "parent_context"
    assert fix.compatibility(city, place(country="FR", scope="region")) == "broader_context"
    assert fix.compatibility(city, place(country="IT", disposition="point_only")) == "unknown"
    assert fix.compatibility(city, place("Paris", "FR", conflict=True)) == "conflict"
    assert fix.compatibility(city, place(parent="Paris")) == "unknown"


def test_fallback_uses_only_eligible_tiers_and_can_return_short_list():
    tags = dict(a="local", b="unknown", c="different_settlement", d="different_country",
                e="parent_context", f="broader_context", g="conflict")
    first, fallback = fix.scoped_tracks(tags)
    result = fix.concatenate(sorted(first), sorted(fallback))
    assert result == ["a", "e", "b", "f", "g"]
    assert len(result) < 10
    assert fix.concatenate(["a", "a"], ["b", "a"], 2) == ["a", "b"]


def test_fusion_uses_equal_ranks_and_deterministic_ties():
    assert [i for i, _ in ranking.fusion([("b", 10), ("a", 1)], [("a", 9), ("b", 0)], 2)] == ["a", "b"]


def test_query_vector_is_verified_against_exact_payload_and_development_scope():
    key = input_key("model", "query", "query text")
    cached = SimpleNamespace(model_pin="model", index={key: ("shard", 0)}, vector=lambda k: k)
    row = dict(intent="D01", language="en", key=key, location=["shard", 0])
    assert fix.query_vector(cached, row, {("D01", "en"): "query text"}) == (("D01", "en"), key)
    with pytest.raises(ValueError, match="identity"):
        fix.query_vector(cached, row | {"location": ["shard", 1]}, {("D01", "en"): "query text"})
    with pytest.raises(ValueError, match="outside"):
        fix.query_vector(cached, row | {"intent": "B01"}, {("D01", "en"): "query text"})


def test_missing_judgment_suppresses_metrics():
    assessed = review.measure("D01", ["unjudged"], {}, {"unjudged"}, "local", 5)
    assert assessed["judged"] == 0 and assessed["precision"] is None and assessed["recall"] is None


def test_accepted_artifacts_and_saved_rankings():
    progress = fix.read(fix.OUT / "progress.json")
    assert progress["status"] == "scored"
    historical, current = dict(progress["accepted_hashes"]), fix.protected_hashes()
    ledger, = (k for k in historical if Path(k).name == "hosted-budget.sqlite")
    assert current.pop(ledger) == fix.digest(fix.HERE.parent / ledger)
    accepted_ledger(fix.HERE.parent / ledger, historical.pop(ledger))
    assert historical == current
    rows = fix.read(fix.OUT / "rankings.json")
    assert len(rows) == 216 and {r["intent"] for r in rows} == review.INTENTS
    assert all(h["geographic_signal"] not in {"different_country", "different_settlement"}
               for r in rows if r["policy"].startswith("scope") for h in r["hits"])
