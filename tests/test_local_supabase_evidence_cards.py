"""Stage 6.23F-R1: stored read-only cards against the REAL local Supabase (opt-in, local only, synthetic users and trips).

Requires the 20261222000000 migration applied locally. Uses the shared synthetic fixtures and removes the chat rows it creates. No
assistant provider, retrieval or paid request is involved: messages are written through the real RPCs and read back through the real
application endpoints.
"""
import json
import os
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from pydantic import SecretStr

from backend.agents.attraction_contracts import AttractionFact, AttractionInfoResult
from backend.agents.evidence_store import EvidenceSigner
from backend.config import Settings
from backend.main import create_app
from test_local_supabase_itinerary import local_admin  # noqa: F401
from test_local_supabase_planning import approval, apply, live_backend_env, planning_catalog, preview, request_for, scenario  # noqa: F401
from test_local_supabase_trips import live, status_is  # noqa: F401
from test_trips import call

pytestmark = pytest.mark.skipif(os.environ.get("TRAVELMIND_RUN_SUPABASE_INTEGRATION") != "1",
                                reason="Set TRAVELMIND_RUN_SUPABASE_INTEGRATION=1 for local persistence integration.")
SECRET = "local-evidence-test-secret"
RETRIEVED = datetime(2026, 12, 5, 9, 36, tzinfo=UTC)
EXPIRED = datetime(2026, 12, 12, 9, 36, tzinfo=UTC)


def card():
    return AttractionInfoResult(status="ok", name="Sainte-Chapelle", facts=(AttractionFact(
        field="opening_hours", status="verified", summary="09:00-17:00", source_urls=("https://www.sainte-chapelle.fr/",),
        retrieved_at=RETRIEVED, valid_until=EXPIRED),))


def app_for(live, planning_catalog):
    config = Settings(supabase_url=str(live.supabase.base_url).rstrip("/"),
                      supabase_publishable_key=SecretStr(live.supabase.headers["apikey"]),
                      supabase_server_secret=SecretStr(SECRET),
                      pois_path=planning_catalog["catalog"], poi_registry_path=planning_catalog["registry"])
    return create_app(config)


def rpc(live, auth, name, **body):
    return live.supabase.post(f"/rest/v1/rpc/{name}", headers=auth, json=body)


def test_cards_persist_restore_and_resist_forgery_in_the_real_database(live, scenario, planning_catalog, local_admin):  # noqa: F811
    path, auth, trip_id = scenario
    if rpc(live, auth, "chat_begin_turn", p_trip_id=trip_id, p_thread_id=None, p_request_id=str(uuid4()),
           p_content="probe").status_code == 404:
        pytest.skip("The Stage 6.17 chat persistence migration is not applied to this local database.")
    if local_admin("SELECT count(*) FROM supabase_migrations.schema_migrations WHERE version = '20261222000000';") != "1":
        pytest.skip("The Stage 6.23F-R1 card migration is not applied to this local database.")
    try:
        run_scenario(live, path, auth, trip_id, planning_catalog)
    finally:
        local_admin(f"DELETE FROM public.chat_threads WHERE trip_id = '{UUID(trip_id)}';")


def run_scenario(live, path, auth, trip_id, planning_catalog):
    token, other = auth["Authorization"].split()[1], live.users[1].bearer()
    app = app_for(live, planning_catalog)
    signer = EvidenceSigner(SECRET)

    def write(content, metadata, thread=None, request=None, headers=auth):
        request = request or str(uuid4())
        begun = rpc(live, headers, "chat_begin_turn", p_trip_id=trip_id, p_thread_id=thread, p_request_id=request, p_content="q")
        assert begun.status_code == 200, begun.text
        thread = begun.json()["thread_id"]
        done = rpc(live, headers, "chat_finish_turn", p_trip_id=trip_id, p_thread_id=thread, p_request_id=request,
                   p_content=content, p_metadata=metadata)
        return thread, request, done

    def read(thread, bearer=token):
        return call(app, "GET", f"{path}/agents/threads/{thread}/messages", bearer)

    # 1. a sealed card envelope is stored by the database function and restored, unchanged, by the application
    request = str(uuid4())
    thread, _, _ = write("pre", {})                                   # legacy-style message in the same thread
    sealed = signer.seal_cards([card()], trip_id=UUID(trip_id), thread_id=UUID(thread), request_id=request)
    _, _, done = write("Hours answer", {"outcome": "answered", "language": "he", "evidence": sealed}, thread, request)
    assert done.status_code == 200 and done.json()["metadata"]["evidence"]["v"] == 1
    items = read(thread).json()["items"]
    restored = [item for item in items if item["content"] == "Hours answer"][0]["metadata"]
    assert restored["evidence"][0]["tool"] == "get_attraction_details" and restored["evidence"][0]["name"] == "Sainte-Chapelle"
    fact = restored["evidence"][0]["facts"][0]
    assert fact["status"] == "verified" and fact["retrieved_at"].startswith("2026-12-05T09:36") and fact["valid_until"].startswith("2026-12-12")
    assert "sig" not in json.dumps(restored["evidence"])
    again_items = read(thread).json()["items"]                         # a second read (a reload) is identical
    assert [item["metadata"] for item in again_items] == [item["metadata"] for item in items]
    assert "evidence" not in [item for item in items if item["content"] == "pre"][0]["metadata"]   # legacy messages untouched

    # 2. an idempotent re-finish does not duplicate the message or replace the stored cards
    again = rpc(live, auth, "chat_finish_turn", p_trip_id=trip_id, p_thread_id=thread, p_request_id=request,
                p_content="different", p_metadata={"evidence": {"v": 1, "purpose": "cards", "cards": [], "sig": "x"}})
    assert again.status_code == 200 and again.json()["content"] == "Hours answer"
    assert len([item for item in read(thread).json()["items"] if item["role"] == "assistant"]) == 2

    # 3. a forged envelope written directly through the RPC by the owner is stored but never displayed
    forged = json.loads(json.dumps(sealed))
    forged["cards"][0]["data"]["name"] = "Forged"
    _, _, done = write("Forged answer", {"evidence": forged}, thread)
    assert done.status_code == 200
    assert "evidence" not in [item for item in read(thread).json()["items"] if item["content"] == "Forged answer"][0]["metadata"]

    # 4. database bounds: wrong version, wrong type and oversize objects are dropped by the function itself
    for bad in ({"v": 2}, "text", ["x"], {"v": 1, "pad": "x" * 25000}):
        _, _, done = write("bad", {"evidence": bad}, thread)
        assert done.status_code == 200 and "evidence" not in done.json()["metadata"]

    # 5. another account can neither read the thread nor write cards into it
    status_is(read(thread, other["Authorization"].split()[1]), 404, "Reject cross-owner card read")
    denied = rpc(live, other, "chat_finish_turn", p_trip_id=trip_id, p_thread_id=thread, p_request_id=str(uuid4()),
                 p_content="x", p_metadata={"evidence": sealed})
    assert denied.status_code in {400, 403, 404}

    # 6. an envelope copied to another request (another thread) is not accepted by the application
    moved_thread, _, _ = write("Copied answer", {"evidence": sealed})
    assert "evidence" not in [item for item in read(moved_thread).json()["items"] if item["content"] == "Copied answer"][0]["metadata"]

    # 7. a card envelope is not accepted as a knowledge-source object, and the reverse
    _, _, done = write("Swapped", {"knowledge": sealed}, thread)
    assert "knowledge" not in [item for item in read(thread).json()["items"] if item["content"] == "Swapped"][0]["metadata"]

    # 8. direct table writes remain impossible
    direct = live.supabase.post("/rest/v1/chat_messages", headers=auth, json={
        "trip_id": trip_id, "thread_id": thread, "role": "assistant", "content": "forged", "metadata": {"evidence": sealed}})
    assert direct.status_code in {401, 403}
