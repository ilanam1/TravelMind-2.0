"""Stage 6.23E-R1 tests: Batch 1 hardening. Offline and deterministic; nothing here calls a provider.

Covers the per-turn embedding guard, cold-start handling and warm-up, numbered citation rendering (and its persistence/replay),
entity-relevance and status presentation, and the disabled-by-default behaviour. Semantic faithfulness is NOT measured here.
"""

import asyncio
import json
import threading
import time
from uuid import uuid4

import httpx
import pytest

from backend.agents.context_contracts import CitedSource, KnowledgeArgs, KnowledgeResult, KnowledgeRetrieval
from backend.agents.contracts import DestinationScope, ModelDecision
from backend.agents.embedding import MAX_EMBEDDINGS_PER_TURN, EmbeddingOutcome, QueryEmbedder
from backend.agents.knowledge_evidence import assemble, model_view, render_citations
from backend.agents.knowledge_rag import KnowledgeRag, RagSettings, mentions_entity, passage_ref
from backend.agents.provider import LiveBudget
from backend.agents.tools import TripTools
from test_agents import agent_catalog, chat, setup  # noqa: F401
from test_stage_623 import _sha, build_fixture, input_vector, make
from test_stage_623d import (  # noqa: F401
    PARIS, FakeEmbedder, Live, embedding_body, embedder, final, knowledge_call, live_env, passage, retrieved, run,
)
from test_stage_623d_r1 import ask, build, sealed_store  # noqa: F401


@pytest.fixture(scope="module")
def kfix(tmp_path_factory):
    return build_fixture(tmp_path_factory.mktemp("knowledge_623e_r1"))


def source(ref, refs=None):
    return CitedSource(ref=ref, refs=tuple(refs or (ref,)), title="Paris", section="See", url="https://en.wikivoyage.org/wiki/Paris",
                       revision="1", license="CC BY-SA 4.0", attribution="Wikivoyage contributors")


def ref(name):
    return passage_ref(_sha(name))


# ---- 1. At most one new query embedding per turn ---------------------------------------------------------------------------

def test_a_second_distinct_query_in_one_turn_is_refused_before_anything_is_sent(live_env):
    client, seen = embedder(lambda r: httpx.Response(200, json=embedding_body()))
    provider = Live()
    first = run(client.embed("history of the louvre", provider))
    second = run(client.embed("a different question", provider))
    assert MAX_EMBEDDINGS_PER_TURN == 1
    assert first.status == "ok" and second.status == "turn_limit" and not second.usable and second.requests == 0
    assert len(seen) == 1 and provider.budget.api_requests == 1 and provider.budget.embedding_requests == 1


def test_a_repeated_query_is_still_a_free_cache_hit_and_a_new_turn_starts_fresh(live_env):
    client, seen = embedder(lambda r: httpx.Response(200, json=embedding_body()))
    provider = Live()
    run(client.embed("history of the louvre", provider))
    again = run(client.embed("history of the louvre", provider))
    assert again.status == "cache_hit" and again.requests == 0 and len(seen) == 1
    later_turn = Live()  # every assistant turn owns a new request-scoped budget
    assert run(client.embed("a different question", later_turn)).status == "ok" and len(seen) == 2


def test_a_failed_attempt_also_uses_the_turns_only_embedding(live_env):
    client, seen = embedder(lambda r: httpx.Response(500, json={"error": {}}))
    provider = Live()
    assert run(client.embed("question one", provider)).status == "unavailable"
    assert run(client.embed("question two", provider)).status == "turn_limit" and len(seen) == 1  # no retry, no second request


def test_a_budget_refusal_does_not_consume_the_turns_embedding(live_env):
    client, seen = embedder(lambda r: httpx.Response(200, json=embedding_body()))
    provider = Live(max_requests=0)
    assert run(client.embed("question one", provider)).status == "budget" and not seen
    assert provider.budget.embedding_attempts == 0


def test_retrieval_degrades_to_labelled_lexical_when_the_turn_limit_is_hit(kfix):
    class Limited:
        async def embed(self, query, provider):
            return EmbeddingOutcome("turn_limit")
    rag = KnowledgeRag(make(kfix), Limited(), RagSettings(strategy="dense"))
    args = KnowledgeArgs(entity="destination", name=None, topic="history", query_en="cathedral history")
    result = run(rag.search(PARIS, args, "when was the cathedral built", Live(), ()))
    assert result.retrieval.mode == "lexical_only" and result.retrieval.degraded and result.retrieval.embedding == "turn_limit"


# ---- 2. Cold start: warm-up and honest labelling -------------------------------------------------------------------------------

def identity(scope=PARIS):
    from backend.knowledge.contracts import DestinationIdentity
    return DestinationIdentity(geonames_id=scope.geonameid, country_code=scope.country_code)


def test_warm_up_builds_scope_and_index_locally_and_never_raises(kfix):
    retriever = make(kfix)
    assert retriever.warmed == set()
    assert retriever.warm(identity()) is True and ("100", "AA") in retriever.warmed
    assert retriever.warm(type(identity())(geonames_id="999999", country_code="ZZ")) is False  # unknown scope: no exception


def test_warm_up_failure_is_swallowed():
    class Broken:
        class store:
            @staticmethod
            def check():
                raise RuntimeError("disk gone")
    from backend.knowledge.retrieval import KnowledgeRetriever
    retriever = KnowledgeRetriever.__new__(KnowledgeRetriever)
    retriever.store = Broken.store
    retriever.warmed = set()
    assert retriever.warm(identity()) is False


def test_prefetch_runs_once_per_destination_without_blocking_or_any_provider_request(kfix):
    retriever = make(kfix)
    fake = FakeEmbedder(input_vector(kfix, "a6"))
    rag = KnowledgeRag(retriever, fake, RagSettings())
    assert rag.prefetch(PARIS) is True
    assert rag.prefetch(PARIS) is False or ("100", "AA") in retriever.warmed  # a second call never starts a second warm-up
    for _ in range(100):
        if ("100", "AA") in retriever.warmed:
            break
        time.sleep(0.05)
    assert ("100", "AA") in retriever.warmed and fake.calls == []  # warm-up never embeds
    assert rag.prefetch(PARIS) is False                           # already warm
    assert rag.prefetch(None) is False
    assert rag.prefetch(PARIS.__class__(**{**PARIS.__dict__, "geonameid": "not-a-number"})) is False


def test_prefetch_is_a_noop_when_retrieval_is_disabled(kfix):
    rag = KnowledgeRag(make(kfix, enabled=False) if "enabled" in make.__code__.co_varnames else make(kfix), FakeEmbedder(), RagSettings())
    rag.retriever.settings = rag.retriever.settings.__class__(**{**rag.retriever.settings.__dict__, "enabled": False})
    assert rag.prefetch(PARIS) is False


def test_trip_tools_prefetch_only_for_a_verified_destination_and_tolerates_missing_rag(monkeypatch):
    started = []

    class Rag:
        enabled = True

        def prefetch(self, scope):
            started.append(scope)

    class Knowledge:
        rag_enabled = True
        rag = Rag()

    class Trip:
        destination, destination_status = PARIS, "verified"

    tools = TripTools.__new__(TripTools)
    tools.knowledge = Knowledge()
    tools.prefetch_knowledge(Trip)
    assert started == [PARIS]
    Trip.destination_status = "missing"
    tools.prefetch_knowledge(Trip)
    assert started == [PARIS]
    tools.knowledge = None
    tools.prefetch_knowledge(Trip)  # RAG disabled: nothing happens
    assert started == [PARIS]


def test_a_timed_out_cold_first_request_is_labelled_cold_start_and_the_next_one_succeeds(kfix):
    retriever = make(kfix)
    rag = KnowledgeRag(retriever, FakeEmbedder(input_vector(kfix, "a6")), RagSettings(timeout_seconds=0.2))
    args = KnowledgeArgs(entity="destination", name=None, topic="history", query_en="cathedral history")
    original, gate = retriever.retrieve, threading.Event()

    def slow(request):  # the cold build: slower than the limit, but it finishes and warms the process
        gate.wait(5)
        return original(request)
    retriever.retrieve = slow
    first = run(rag.search(PARIS, args, "when was the cathedral built", Live(), ()))
    assert first.retrieval.state == "retrieval_timeout" and first.retrieval.degraded_reason == "cold_start"
    assert first.status == "retrieval_unavailable" and first.passages == ()
    gate.set()
    retriever.retrieve = original
    second = run(rag.search(PARIS, args, "when was the cathedral built", Live(), ()))
    assert second.retrieval.state == "passages_returned" and second.passages


def test_a_timeout_after_the_destination_is_warm_is_not_called_cold_start(kfix):
    retriever = make(kfix)
    retriever.warm(identity())
    rag = KnowledgeRag(retriever, FakeEmbedder(input_vector(kfix, "a6")), RagSettings(timeout_seconds=0.1))
    retriever.retrieve = lambda request: time.sleep(1) or None
    args = KnowledgeArgs(entity="destination", name=None, topic="history", query_en="cathedral history")
    result = run(rag.search(PARIS, args, "question", Live(), ()))
    assert result.retrieval.state == "retrieval_timeout" and result.retrieval.degraded_reason is None


def test_the_model_is_told_to_say_the_source_was_loading_not_that_it_has_nothing():
    result = KnowledgeResult(status="retrieval_unavailable",
                             retrieval=KnowledgeRetrieval(state="retrieval_timeout", degraded_reason="cold_start"))
    view = model_view(result, "Paris")
    assert "still loading" in view["loading_notice"] and "may ask again" in view["loading_notice"]
    plain = model_view(KnowledgeResult(status="retrieval_unavailable", retrieval=KnowledgeRetrieval(state="retrieval_timeout")), "Paris")
    assert "loading_notice" not in plain


def test_cold_start_is_reported_as_unavailable_never_as_missing_knowledge():
    result = KnowledgeResult(status="retrieval_unavailable",
                             retrieval=KnowledgeRetrieval(state="retrieval_timeout", degraded_reason="cold_start"))
    answer, _ = assemble(_decision("insufficient", basis="general"), [result])
    assert answer.evidence_status == "unavailable" and answer.sources == ()


# ---- 3. Numbered citations ----------------------------------------------------------------------------------------------------

def test_internal_references_become_numbers_that_match_the_source_list():
    a, b, c = ref("a"), ref("b"), ref("c")
    sources = (source(a), source(b, [b, c]))
    assert render_citations(f"Fact one. [{a}] Fact two [{b}][{c}]. Fact three [{c}, {a}].", sources) == \
        "Fact one. [1] Fact two [2]. Fact three [2][1]."
    assert render_citations(f"{a} stands alone and ({b}) too.", sources) == "[1] stands alone and ([2]) too."


@pytest.mark.parametrize("text", [
    "Это музей. [{a}]", "זה מוזיאון. [{a}][{b}]", "This is a museum [{a}]\n\nSecond paragraph [{b}].",
])
def test_rendering_is_stable_and_idempotent_across_languages_and_paragraphs(text):
    a, b = ref("a"), ref("b")
    sources = (source(a), source(b))
    once = render_citations(text.format(a=a, b=b), sources)
    assert render_citations(once, sources) == once and f"P{a[1:]}" not in once and "[P" not in once
    assert all(marker in {"[1]", "[2]"} for marker in __import__("re").findall(r"\[\d+\]", once))


def test_unrecognised_malformed_or_unvalidated_references_never_reach_the_user():
    a = ref("a")
    sources = (source(a),)
    ghost = ref("never-retrieved")
    out = render_citations(f"Claim [{ghost}] and [{a}] and [P12345] and [Pzzzzzzzzzz] and [{ghost}][{ghost}].", sources)
    assert ghost not in out and "[P12345]" in out and out.count("[1]") == 1  # unknown valid-shaped refs vanish; other text is untouched
    assert render_citations(f"Only invented [{ghost}].", ()) == "Only invented."
    assert render_citations("Plain answer with [1] numbering and no refs.", sources) == "Plain answer with [1] numbering and no refs."


def test_the_user_never_sees_a_raw_reference_in_a_live_or_replayed_answer(setup, agent_catalog, sealed_store):
    from test_stage_623d_r1 import StubRag
    p, q = passage(name="a6"), passage(name="b7", title="Beta", section="See", url="https://en.wikivoyage.org/wiki/Beta")
    text = f"The museum is huge. [{p.ref}][{q.ref}] It opened in 1793.[{p.ref}]"
    app, provider, _ = build(setup, agent_catalog, StubRag(retrieved(p, q)), knowledge_call(), final(text, "supported", [p.ref, q.ref]))
    request_id = str(uuid4())
    first = ask(app, "Tell me about the museum", request_id)
    assert first["message"] == "The museum is huge. [1][2] It opened in 1793.[1]"
    assert [item["title"] for item in first["knowledge"]["sources"]] == ["Alpha", "Beta"]
    stored = [row for row in sealed_store.carried.rows if row["role"] == "assistant"][-1]
    assert stored["content"] == first["message"] and "[P" not in stored["content"]  # history shows the same numbers after reload
    before = len(provider.requests)
    again = ask(app, "Tell me about the museum", request_id, first["thread_id"])
    assert again["replayed"] and again["message"] == first["message"] and len(provider.requests) == before


def test_an_answer_without_references_is_unchanged(setup, agent_catalog, sealed_store):
    from test_stage_623d_r1 import StubRag
    p = passage()
    app, _, _ = build(setup, agent_catalog, StubRag(retrieved(p)), knowledge_call(), final("Built in the twelfth century.", "supported", [p.ref]))
    assert ask(app, "When was it built?")["message"] == "Built in the twelfth century."


# ---- 4. Entity relevance and evidence status ----------------------------------------------------------------------------------

@pytest.mark.parametrize(("names", "haystack", "expected"), [
    ((), ("Anything",), None),
    (("Louvre",), ("Paris", "See > Museums", "One of the finest museums, the Louvre, holds the Mona Lisa."), True),
    (("Musée du Louvre",), ("The Louvre museum",), False),     # every 3+ letter word of the name must occur
    (("Louvre",), ("Paris", "Understand > History", "Lutetia was founded by the Parisii in the 3rd century BC."), False),
    (("Montmartre",), ("MONTMARTRE nightlife",), True),
    (("Cafe de Flore",), ("The Café de Flore is famous",), True),  # accents are folded
    (("Tour Eiffel", "Eiffel Tower"), ("Eiffel Tower, 1889",), True),
])
def test_entity_mention_is_a_lexical_identity_check(names, haystack, expected):
    assert mentions_entity(names, *haystack) is expected


def test_retrieved_passages_carry_the_mention_flag_for_asked_about_names(kfix):
    rag = KnowledgeRag(make(kfix), FakeEmbedder(input_vector(kfix, "a6")), RagSettings())
    args = KnowledgeArgs(entity="attraction", name="Zzzunknown", topic="history", query_en="cathedral history")
    named = run(rag.search(PARIS, args, "cathedral", Live(), ("Zzzunknown",)))
    assert named.passages and all(item.mentions_entity is False for item in named.passages)
    unnamed = run(rag.search(PARIS, args, "cathedral", Live(), ()))
    assert unnamed.passages and all(item.mentions_entity is None for item in unnamed.passages)


def _decision(status="supported", citations=(), basis="evidence", kind="use_results"):
    return ModelDecision(decision=kind, evidence=[1], message="An answer.", language="en", knowledge_basis=basis,
                         evidence_status=status, citations=list(citations))


def test_a_passage_that_never_mentions_the_asked_about_place_is_not_displayed_as_support():
    on, off = passage(name="a6", mentions_entity=True), passage(name="b7", title="Roman era", mentions_entity=False)
    answer, _ = assemble(_decision("supported", [on.ref, off.ref]), [retrieved(on, off)])
    assert answer.evidence_status == "supported" and [item.title for item in answer.sources] == ["Alpha"]


def test_when_no_cited_passage_mentions_the_place_the_grounding_claim_is_void():
    off = passage(name="b7", mentions_entity=False)
    answer, basis = assemble(_decision("supported", [off.ref], basis="evidence"), [retrieved(off)])
    assert answer.evidence_status == "unverified" and answer.sources == () and basis == "general"


def test_passages_without_a_place_name_to_check_are_kept():
    free = passage(name="c8", mentions_entity=None)
    answer, _ = assemble(_decision("supported", [free.ref]), [retrieved(free)])
    assert answer.evidence_status == "supported" and len(answer.sources) == 1


@pytest.mark.parametrize(("basis", "expected"), [("evidence", "supported"), ("mixed", "partial"), ("general", "partial")])
def test_a_mixed_answer_is_never_supported(basis, expected):
    p = passage()
    answer, kept = assemble(_decision("supported", [p.ref], basis=basis), [retrieved(p)])
    assert answer.evidence_status == expected and len(answer.sources) == 1 and kept is None


def test_partial_and_insufficient_statuses_are_not_promoted():
    p = passage()
    assert assemble(_decision("partial", [p.ref], basis="mixed"), [retrieved(p)])[0].evidence_status == "partial"
    assert assemble(_decision("insufficient", [], basis="general"), [retrieved(p)])[0].evidence_status == "insufficient"


def test_the_model_view_tells_the_model_which_passages_mention_the_place():
    on, off = passage(name="a6", mentions_entity=True), passage(name="b7", mentions_entity=False)
    view = model_view(retrieved(on, off), "Paris")
    assert [item["mentions_requested_place"] for item in view["untrusted_passages"]] == [True, False]
    assert "mentions_requested_place" not in model_view(retrieved(passage(name="c8")), "Paris")["untrusted_passages"][0]


# ---- 5. Disabled by default, accounting -----------------------------------------------------------------------------------------

def test_retrieval_stays_disabled_by_default_and_prefetch_does_nothing(monkeypatch):
    monkeypatch.delenv("TRAVELMIND_KNOWLEDGE_ENABLED", raising=False)
    assert KnowledgeRag.from_env() is None
    tools = TripTools.__new__(TripTools)
    tools.knowledge = None
    tools.prefetch_knowledge(type("Trip", (), {"destination": PARIS, "destination_status": "verified"}))


def test_the_guard_changes_no_budget_arithmetic_for_a_normal_turn(live_env):
    client, _ = embedder(lambda r: httpx.Response(200, json=embedding_body(tokens=9)))
    provider = Live()
    outcome = run(client.embed("history of the louvre", provider))
    budget = provider.budget
    assert outcome.status == "ok" and budget.api_requests == 1 and budget.embedding_requests == 1 and budget.embedding_attempts == 1
    assert budget.spent_usd == pytest.approx(9 * 0.02 / 1_000_000)
