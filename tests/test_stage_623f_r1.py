"""Stage 6.23F-R1 tests: persistent read-only informational cards (visitor information, weather, itinerary overview).

Offline and deterministic: the real orchestrator, tool registry, evidence signer and ConversationStore code with scripted providers and
in-memory/mocked transports. Nothing calls a provider, retrieval, an attraction refresh or the real database; the real-database
counterpart is tests/test_local_supabase_evidence_cards.py (local Supabase only, opt-in).
"""

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr

from backend.agents.attraction_contracts import AttractionFact, AttractionInfoResult
from backend.agents.context_contracts import KnowledgeAnswer, WeatherDay, WeatherResult, WeatherUnits
from backend.agents.contracts import ItineraryResult, ItineraryVisit, POIResult
from backend.agents.conversations import SAFE_METADATA, WRITE_METADATA, ConversationStore, safe_metadata
from backend.agents.evidence_store import CARDS_MAX_BYTES, CARD_TOOLS, MAX_CARDS, EvidenceSigner, card_results
from test_agents import READ, action, agent_catalog, chat, setup  # noqa: F401
from test_stage_617_assistant import Conversational, FakeStore, Session, answer
from test_stage_623d_r1 import answer as knowledge_answer

TRIP, THREAD, REQUEST = uuid4(), uuid4(), uuid4()
IDS = dict(trip_id=TRIP, thread_id=THREAD, request_id=REQUEST)
signer = EvidenceSigner("unit-test-secret")
RETRIEVED = datetime(2026, 12, 5, 9, 36, 57, tzinfo=UTC)
VALID_UNTIL = datetime(2026, 12, 12, 9, 36, 57, tzinfo=UTC)    # already in the past: the saved fact has expired


def run(coro):
    return asyncio.run(coro)


def attraction(**extra):
    facts = (AttractionFact(field="opening_hours", status="verified", summary="09:00-17:00 | closed 25 December",
                            source_urls=("https://www.sainte-chapelle.fr/en/visite/informations-pratiques",),
                            retrieved_at=RETRIEVED, valid_until=VALID_UNTIL, method="semantic", source_kind="operator"),
             AttractionFact(field="price", status="stale", summary=None, source_urls=(), retrieved_at=RETRIEVED, valid_until=VALID_UNTIL))
    return AttractionInfoResult(status="ok", name="Sainte-Chapelle", facts=facts, **extra)


def weather():
    return WeatherResult(status="forecast", destination="Paris", timezone="Europe/Paris", retrieved_at=RETRIEVED,
                         units=WeatherUnits(), days=(WeatherDay(date="2026-12-21", condition="Light rain", temperature_min=3.0,
                                                               temperature_max=7.0, precipitation_probability_max=60,
                                                               precipitation_sum=1.2, wind_speed_max=20.0, weather_code=61, suggestions=(), missing_fields=()),))


def itinerary():
    return ItineraryResult(status="ok", version_id=uuid4(), version_number=7, truncated=False, timezone="Europe/Paris",
                           items=[ItineraryVisit(id=uuid4(), poi_id=uuid4(), name="Louvre", date="2026-12-21", position=1, planned_start="10:00", planned_end="12:00")])


# ---- 1. Sealing and restoring ----------------------------------------------------------------------------------------------

def test_cards_round_trip_with_original_data_timestamps_and_freshness():
    sealed = signer.seal_cards([attraction(), weather(), itinerary()], **IDS)
    assert sealed["v"] == 1 and sealed["purpose"] == "cards" and len(sealed["cards"]) == 3 and "sig" in sealed
    assert len(json.dumps(sealed)) < 24000
    restored = signer.open_cards(sealed, **IDS)
    assert [item.tool for item in restored] == list(CARD_TOOLS)
    visitor = restored[0]
    assert visitor.name == "Sainte-Chapelle" and visitor.facts[0].status == "verified"
    assert visitor.facts[0].retrieved_at == RETRIEVED and visitor.facts[0].valid_until == VALID_UNTIL      # original, not re-stamped
    assert visitor.facts[0].source_urls == ("https://www.sainte-chapelle.fr/en/visite/informations-pratiques",)
    assert visitor.facts[1].status == "stale"                      # a saved status is kept as it was, never upgraded
    assert restored[1].retrieved_at == RETRIEVED and restored[1].days[0].condition == "Light rain"
    assert restored[2].version_number == 7 and restored[2].items[0].name == "Louvre"


def test_restoring_never_changes_status_even_when_the_saved_fact_has_expired():
    assert VALID_UNTIL < datetime.now(UTC)                           # the saved fact is expired today
    restored = signer.open_cards(signer.seal_cards([attraction()], **IDS), **IDS)[0]
    assert restored.facts[0].status == "verified" and restored.facts[0].valid_until == VALID_UNTIL


def test_only_read_only_informational_results_can_be_stored():
    other = POIResult(status="ok", destination="Paris", items=[])
    chosen = card_results([other, attraction(), SimpleNamespace(tool="preview_trip_changes", status="ok"),
                           SimpleNamespace(tool="recommend_trip_pois", status="ok"), weather()])
    assert [item.tool for item in chosen] == ["get_attraction_details", "get_trip_weather"]
    assert signer.seal_cards([other, SimpleNamespace(tool="preview_trip_changes", status="ok")], **IDS) is None
    # results that are not displayable as information are not stored either
    assert signer.seal_cards([AttractionInfoResult(status="attraction_not_found", name="x"),
                              WeatherResult(status="forecast_unavailable"), ItineraryResult(status="no_active_itinerary")], **IDS) is None


def big_attraction(name, facts=60):
    return AttractionInfoResult(status="ok", name=name, facts=tuple(AttractionFact(
        field="restrictions", status="verified", summary="y" * 600, source_urls=("https://e.example/" + "z" * 200,)) for _ in range(facts)))


def test_count_and_size_limits_drop_whole_cards_and_never_truncate_one():
    assert len(signer.seal_cards([attraction()] * 5, **IDS)["cards"]) == MAX_CARDS
    sealed = signer.seal_cards([attraction(), big_attraction("big"), big_attraction("bigger")], **IDS)
    assert len(json.dumps(sealed, separators=(",", ":"))) <= CARDS_MAX_BYTES + 700 < 24000
    restored = signer.open_cards(sealed, **IDS)
    assert restored and restored[0].name == "Sainte-Chapelle"
    for card in restored:                                           # every stored card is complete, none was cut
        assert card == AttractionInfoResult.model_validate(card.model_dump(mode="json"))
    assert signer.seal_cards([big_attraction("only")], **IDS) is None   # a single card that cannot fit is not stored at all


def test_the_itinerary_card_drops_model_only_overview_fields():
    sealed = signer.seal_cards([itinerary()], **IDS)
    assert set(sealed["cards"][0]["data"]).isdisjoint({"days", "basis", "summary"})


def test_no_signing_key_means_nothing_is_stored_or_restored():
    plain = EvidenceSigner(None)
    assert plain.seal_cards([attraction()], **IDS) is None and plain.open_cards(signer.seal_cards([attraction()], **IDS), **IDS) == []


# ---- 2. Forgery, isolation and purpose separation ---------------------------------------------------------------------------

def mutate(sealed, change):
    copy = json.loads(json.dumps(sealed))
    change(copy)
    return copy


def test_forged_tampered_or_malformed_envelopes_are_never_displayed():
    sealed = signer.seal_cards([attraction(), weather()], **IDS)
    forgeries = [
        mutate(sealed, lambda o: o["cards"][0]["data"].update(name="Forged")),
        mutate(sealed, lambda o: o["cards"][0]["data"]["facts"][0].update(status="verified", summary="open 24 hours")),
        mutate(sealed, lambda o: o["cards"][0]["data"]["facts"][1].update(status="verified")),
        mutate(sealed, lambda o: o["cards"].append(o["cards"][0])),
        mutate(sealed, lambda o: o["cards"].reverse()),
        mutate(sealed, lambda o: o.pop("sig")),
        mutate(sealed, lambda o: o.update(sig="0" * 64)),
        mutate(sealed, lambda o: o.update(v=2)),
        mutate(sealed, lambda o: o.update(purpose="knowledge")),
        mutate(sealed, lambda o: o.update(cards="x")),
        {"v": 1, "purpose": "cards", "cards": [], "sig": "x"}, "garbage", None, [], 5,
    ]
    for item in forgeries:
        assert signer.open_cards(item, **IDS) == [], item
    assert len(signer.open_cards(sealed, **IDS)) == 2


def test_cards_are_bound_to_trip_thread_request_and_the_server_secret():
    sealed = signer.seal_cards([attraction()], **IDS)
    for changed in (dict(IDS, trip_id=uuid4()), dict(IDS, thread_id=uuid4()), dict(IDS, request_id=uuid4())):
        assert signer.open_cards(sealed, **changed) == []              # another user's trip, another conversation, another request
    assert EvidenceSigner("another-secret").open_cards(sealed, **IDS) == []
    assert signer.open_cards(sealed, **dict(IDS, request_id=str(REQUEST).upper())) != []   # request ids compare case-insensitively
    assert signer.open_cards(sealed, trip_id=TRIP, thread_id=THREAD, request_id=None) == []


def test_card_and_source_signatures_cannot_be_confused():
    cards = signer.seal_cards([attraction()], **IDS)
    sources = signer.seal(knowledge_answer("supported", 1), **IDS)
    assert signer.open(cards, **IDS) is None and signer.open_cards(sources, **IDS) == []
    # even a hand-built envelope with a valid-looking purpose is rejected when signed with the source key and body
    body = {"v": 1, "purpose": "cards", "cards": cards["cards"]}
    forged = body | {"sig": signer._sign(body, TRIP, THREAD, REQUEST)}
    assert signer.open_cards(forged, **IDS) == []
    assert signer._cards_key != signer._key


def test_a_signed_envelope_cannot_smuggle_an_actionable_card():
    body = {"v": 1, "purpose": "cards", "cards": [
        {"tool": "search_trip_pois", "data": {"tool": "search_trip_pois", "status": "ok", "destination": "Paris", "items": []}},
        {"tool": "preview_trip_changes", "data": {"tool": "preview_trip_changes", "status": "ok"}},
        {"tool": "get_attraction_details", "data": attraction().model_dump(mode="json")}] + [
        {"tool": "get_attraction_details", "data": {"tool": "get_attraction_details", "status": "unavailable"}},          # not displayable
        {"tool": "get_attraction_details", "data": {"tool": "get_attraction_details", "status": "ok", "facts": "bad"}},   # malformed
        {"tool": "get_attraction_details", "data": attraction().model_dump(mode="json")}]}      # beyond the card limit: ignored
    signed = body | {"sig": signer._sign_cards(body, TRIP, THREAD, REQUEST)}
    restored = signer.open_cards(signed, **IDS)
    assert [item.tool for item in restored] == ["get_attraction_details"] and restored[0].name == "Sainte-Chapelle"
    body["cards"] = body["cards"][2:5]          # a malformed or non-displayable card is skipped, never repaired
    resigned = body | {"sig": signer._sign_cards(body, TRIP, THREAD, REQUEST)}
    assert [item.name for item in signer.open_cards(resigned, **IDS)] == ["Sainte-Chapelle"]


# ---- 3. Store: write, history API, legacy -------------------------------------------------------------------------------------

def store_with(signing=True):
    store = ConversationStore()
    store.signer = EvidenceSigner("store-secret") if signing else None
    return store


def test_finish_turn_sends_the_sealed_cards_next_to_the_sealed_sources():
    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"id": str(uuid4()), "seq": 2, "content": "x", "metadata": {}})
    metadata = {"outcome": "answered", "language": "he", "knowledge": knowledge_answer().model_dump(mode="json"),
                "evidence": [attraction(), SimpleNamespace(tool="recommend_trip_pois", status="ok")], "text": "raw"}
    store = store_with()
    run(store.finish_turn(Session(handler), TRIP, THREAD, str(REQUEST), "reply", metadata))
    sent = seen[0]["p_metadata"]
    assert set(sent) == {"outcome", "language", "knowledge", "evidence"}
    assert [card["tool"] for card in sent["evidence"]["cards"]] == ["get_attraction_details"]
    assert store.signer.open_cards(sent["evidence"], **IDS)[0].name == "Sainte-Chapelle"
    assert store.signer.open(sent["knowledge"], **IDS).evidence_status == "supported"
    seen.clear()
    run(store_with(False).finish_turn(Session(handler), TRIP, THREAD, str(REQUEST), "reply", metadata))
    assert "evidence" not in seen[0]["p_metadata"] and "knowledge" not in seen[0]["p_metadata"]
    seen.clear()
    run(store.finish_turn(Session(handler), TRIP, THREAD, str(REQUEST), "reply", {"outcome": "answered", "evidence": []}))
    assert "evidence" not in seen[0]["p_metadata"]


def test_history_restores_only_verified_cards_and_legacy_messages_are_left_alone():
    store = store_with()
    good = store.signer.seal_cards([attraction()], **IDS)
    forged = mutate(good, lambda o: o["cards"][0]["data"].update(name="Forged"))
    sources = store.signer.seal(knowledge_answer(), **IDS)

    def row(seq, role, metadata):
        return {"id": str(uuid4()), "seq": seq, "role": role, "content": f"m{seq}", "created_at": "2026-12-21T10:00:00+00:00",
                "metadata": metadata}
    rows = [row(7, "assistant", {"request_id": str(REQUEST), "evidence": forged}),
            row(6, "assistant", {"request_id": str(REQUEST), "evidence": good, "knowledge": sources, "outcome": "answered"}),
            row(5, "assistant", {"request_id": str(uuid4()), "evidence": good}),                  # signed for another request
            row(4, "assistant", {"request_id": str(REQUEST), "outcome": "answered"}),             # legacy: never had cards
            row(3, "assistant", {"request_id": str(REQUEST), "evidence": "garbage"}),
            row(2, "user", {"request_id": str(REQUEST), "evidence": good})]                       # never on user rows
    page = run(store.messages(Session(lambda request: httpx.Response(200, json=rows)), TRIP, THREAD, 10, None))
    by_seq = {item.seq: item.metadata for item in page.items}
    assert by_seq[6]["evidence"][0]["name"] == "Sainte-Chapelle" and by_seq[6]["knowledge"]["sources"]      # RAG sources intact
    assert by_seq[6]["evidence"][0]["facts"][0]["retrieved_at"].startswith("2026-12-05T09:36:57")
    for seq in (7, 5, 4, 3, 2):
        assert "evidence" not in by_seq[seq]
    assert set(by_seq[6]) <= {*SAFE_METADATA, "request_id", "knowledge", "evidence"}
    other_trip = run(store.messages(Session(lambda request: httpx.Response(200, json=rows)), uuid4(), THREAD, 10, None))
    assert all("evidence" not in item.metadata for item in other_trip.items)
    other_thread = run(store.messages(Session(lambda request: httpx.Response(200, json=rows)), TRIP, uuid4(), 10, None))
    assert all("evidence" not in item.metadata for item in other_thread.items)


def test_the_write_contract_and_the_database_allow_list_agree_and_are_additive():
    sql = open("supabase/migrations/20261222000000_travelmind_chat_evidence_cards.sql", encoding="utf-8").read()
    previous = open("supabase/migrations/20261221000000_travelmind_chat_evidence_metadata.sql", encoding="utf-8").read()
    assert "e.key = 'evidence'" in sql and "e.value ->> 'v' = '1'" in sql and "length(e.value::text) <= 24000" in sql
    assert "e.key = 'knowledge'" in sql and "length(e.value::text) <= 8000" in sql           # earlier keys unchanged
    for destructive in ("DROP TABLE", "DROP COLUMN", "TRUNCATE", "DELETE FROM", "ALTER TABLE", "DISABLE ROW LEVEL", "DROP POLICY"):
        assert destructive not in sql.upper()
    assert "SECURITY DEFINER" in sql and "SET search_path = pg_catalog, pg_temp" in sql and "auth.uid()" in sql
    assert "t.user_id = auth.uid()" in sql and "ON CONFLICT (thread_id, role, ((metadata ->> 'request_id')))" in sql
    assert "GRANT EXECUTE ON FUNCTION public.chat_finish_turn(uuid, uuid, uuid, text, jsonb) TO authenticated" in sql
    assert sql.count("CREATE OR REPLACE FUNCTION") == 1 and "CREATE TABLE" not in sql.upper()
    for key in WRITE_METADATA:                                                              # every previous key still stored
        assert f"'{key}'" in sql
    # the body is the previous body plus exactly the evidence clause
    normal = lambda text: [line.strip() for line in text.splitlines() if line.strip() and not line.strip().startswith("--")]
    added = [line for line in normal(sql) if line not in normal(previous)]
    assert all("evidence" in line or "24000" in line or "e.value" in line or line.endswith(");") or line.endswith(")") for line in added)
    assert "evidence" not in safe_metadata({"evidence": ["x"]}, WRITE_METADATA)


# ---- 4. Orchestrator: live reply, replay, no provider requests ------------------------------------------------------------------

class CardStore(FakeStore):
    """In-memory store with the real card/source sealing and restoring behaviour of ConversationStore (rows survive instances)."""

    carried = None
    signer = None
    seal_knowledge = ConversationStore.seal_knowledge
    open_knowledge = ConversationStore.open_knowledge
    seal_evidence = ConversationStore.seal_evidence
    open_evidence = ConversationStore.open_evidence

    def __init__(self):
        super().__init__()
        if CardStore.carried is not None:
            self.titles, self.rows, self.seq = CardStore.carried.titles, CardStore.carried.rows, CardStore.carried.seq
        CardStore.carried = self

    async def finish_turn(self, session, trip_id, thread_id, request_id, content, metadata):
        stored = safe_metadata(metadata, WRITE_METADATA)
        sealed = self.seal_knowledge(metadata.get("knowledge"), trip_id=trip_id, thread_id=thread_id, request_id=request_id)
        if sealed is not None:
            stored["knowledge"] = sealed
        cards = self.seal_evidence(metadata.get("evidence"), trip_id=trip_id, thread_id=thread_id, request_id=request_id)
        if cards is not None:
            stored["evidence"] = cards
        message = {"id": str(uuid4()), "seq": next(self.seq), "role": "assistant", "content": content,
                   "thread": str(thread_id), "request": request_id, "metadata": stored}
        self.rows.append(message)
        return SimpleNamespace(id=message["id"])


@pytest.fixture
def card_store(monkeypatch):
    CardStore.carried = None
    monkeypatch.setattr("backend.trips.ConversationStore", CardStore)
    return CardStore


def ask(app, text, request_id=None, thread_id=None):
    body = {"client_request_id": request_id or str(uuid4())}
    if thread_id:
        body["thread_id"] = thread_id
    return chat(app, text, **body).json()


def build(setup, agent_catalog, *steps):
    provider = Conversational(*steps)
    settings = replace(agent_catalog, supabase_server_secret=SecretStr("orchestrator-secret"))
    app, calls = setup(provider, settings=settings)
    return app, provider, calls


def test_a_reply_with_an_itinerary_card_stores_it_and_replays_it_without_any_new_request(setup, agent_catalog, card_store):
    app, provider, calls = build(setup, agent_catalog, action(READ), answer("זה המסלול שלך.", 1))
    request_id = str(uuid4())
    first = ask(app, "מה המסלול שלי?", request_id)
    assert [item["tool"] for item in first["evidence"]] == [READ] and first["evidence"][0]["items"][0]["name"]
    stored = card_store.carried.rows[-1]["metadata"]
    assert stored["evidence"]["purpose"] == "cards" and stored["evidence"]["cards"][0]["tool"] == READ
    assert "days" not in stored["evidence"]["cards"][0]["data"]
    requests_before, upstream_before = len(provider.requests), len(calls)
    again = ask(app, "מה המסלול שלי?", request_id, first["thread_id"])
    assert again["replayed"] is True and again["message"] == first["message"]
    assert [item["tool"] for item in again["evidence"]] == [READ]
    assert again["evidence"][0]["items"] == first["evidence"][0]["items"] and again["evidence"][0]["version_number"] == 7
    assert len(provider.requests) == requests_before                       # no model/provider request on replay
    replay_reads = calls[upstream_before:]                                 # the request's own ownership/context reads (unchanged behaviour)
    assert not any(path.endswith('itinerary_items') for path in replay_reads), replay_reads   # the itinerary tool is not re-run
    assert len([row for row in card_store.carried.rows if row["role"] == "assistant"]) == 1   # no duplicate message


def test_replay_of_a_message_stored_before_cards_existed_stays_exactly_as_it_was(setup, agent_catalog, card_store):
    app, provider, _ = build(setup, agent_catalog, action(READ), answer("זה המסלול שלך.", 1))
    request_id = str(uuid4())
    first = ask(app, "מה המסלול שלי?", request_id)
    card_store.carried.rows[-1]["metadata"].pop("evidence")               # a legacy row
    again = ask(app, "מה המסלול שלי?", request_id, first["thread_id"])
    assert again["replayed"] and again["evidence"] == [] and again["message"] == first["message"]


def test_replay_never_restores_cards_for_a_forged_or_moved_envelope(setup, agent_catalog, card_store):
    app, _, _ = build(setup, agent_catalog, action(READ), answer("זה המסלול שלך.", 1))
    request_id = str(uuid4())
    first = ask(app, "מה המסלול שלי?", request_id)
    card_store.carried.rows[-1]["metadata"]["evidence"]["cards"][0]["data"]["version_number"] = 99
    assert ask(app, "מה המסלול שלי?", request_id, first["thread_id"])["evidence"] == []


def test_proposal_and_approval_results_are_never_stored(card_store):
    proposals = [SimpleNamespace(tool="preview_trip_changes", status="ok"), SimpleNamespace(tool="propose_preference_changes", status="review_required"),
                 SimpleNamespace(tool="recommend_trip_pois", status="ok"), POIResult(status="ok", destination="Paris", items=[])]
    assert signer.seal_cards(proposals, **IDS) is None
    assert CardStore().seal_evidence(proposals, trip_id=TRIP, thread_id=THREAD, request_id=REQUEST) is None


def test_existing_source_persistence_is_unchanged_by_card_persistence():
    sealed = signer.seal(knowledge_answer("supported", 2), **IDS)
    assert signer.open(sealed, **IDS).evidence_status == "supported" and len(signer.open(sealed, **IDS).sources) == 2
    assert "purpose" not in sealed and "cards" not in sealed
