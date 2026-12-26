"""Stage 6.23D-R1: stored knowledge sources against the REAL local Supabase (opt-in, local only, synthetic users and trips).

Requires the 20261221000000 migration applied locally. Uses the shared synthetic fixtures (two synthetic users, one synthetic trip)
and removes the chat rows it creates. No assistant provider, retrieval or paid request is involved: messages are written through the
real RPCs and read back through the real application endpoints.
"""
import os
from uuid import UUID, uuid4

import pytest
from pydantic import SecretStr

from backend.agents.context_contracts import CitedSource, KnowledgeAnswer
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


def answer():
    return KnowledgeAnswer(evidence_status="supported", retrieval_strategy="dense", retrieval_mode="dense", sources=(
        CitedSource(ref="P0123456789", refs=("P0123456789",), title="Rome", section="Understand > History",
                    url="https://en.wikivoyage.org/wiki/Rome", revision="4123", license="CC BY-SA 4.0",
                    attribution="Wikivoyage contributors"),))


def app_for(live, planning_catalog):
    config = Settings(supabase_url=str(live.supabase.base_url).rstrip("/"),
                      supabase_publishable_key=SecretStr(live.supabase.headers["apikey"]),
                      supabase_server_secret=SecretStr(SECRET),
                      pois_path=planning_catalog["catalog"], poi_registry_path=planning_catalog["registry"])
    return create_app(config)


def rpc(live, auth, name, **body):
    return live.supabase.post(f"/rest/v1/rpc/{name}", headers=auth, json=body)


def test_sources_persist_restore_and_resist_forgery_in_the_real_database(live, scenario, planning_catalog, local_admin):  # noqa: F811
    path, auth, trip_id = scenario
    if rpc(live, auth, "chat_begin_turn", p_trip_id=trip_id, p_thread_id=None, p_request_id=str(uuid4()),
           p_content="probe").status_code == 404:
        pytest.skip("The Stage 6.17 chat persistence migration is not applied to this local database.")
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

    # 1. a legitimately sealed object is stored by the database and restored by the application
    request = str(uuid4())
    thread, _, _ = write("pre", {})  # legacy-style message without knowledge in the same thread
    sealed = signer.seal(answer(), trip_id=UUID(trip_id), thread_id=UUID(thread), request_id=request)
    _, _, done = write("Rome answer", {"outcome": "answered", "knowledge_basis": "evidence", "knowledge": sealed}, thread, request)
    assert done.status_code == 200 and done.json()["metadata"]["knowledge"]["v"] == 1
    items = read(thread).json()["items"]
    restored = [item for item in items if item["content"] == "Rome answer"][0]["metadata"]
    assert restored["knowledge"]["sources"][0]["title"] == "Rome" and restored["knowledge"]["evidence_status"] == "supported"
    assert "sig" not in restored["knowledge"] and "v" not in restored["knowledge"]
    legacy = [item for item in items if item["content"] == "pre"][0]["metadata"]
    assert "knowledge" not in legacy

    # 2. an idempotent re-finish does not duplicate the message or replace the stored sources
    again = rpc(live, auth, "chat_finish_turn", p_trip_id=trip_id, p_thread_id=thread, p_request_id=request,
                p_content="different", p_metadata={"knowledge": {"v": 1, "status": "supported", "sig": "x"}})
    assert again.status_code == 200 and again.json()["content"] == "Rome answer"
    assert len([item for item in read(thread).json()["items"] if item["role"] == "assistant"]) == 2

    # 3. a forged object written directly through the RPC by the owner is stored but never displayed
    forged_request = str(uuid4())
    forged = {"v": 1, "status": "supported", "mode": "dense", "degraded": False, "sources": [
        {"refs": ["P0000000000"], "title": "Forged", "section": None, "url": "https://en.wikivoyage.org/wiki/Forged",
         "rev": "1", "lic": "CC BY-SA 4.0", "attr": "x", "ts": "unknown"}], "sig": "0" * 64}
    _, _, done = write("Forged answer", {"knowledge": forged}, thread, forged_request)
    assert done.status_code == 200
    shown = [item for item in read(thread).json()["items"] if item["content"] == "Forged answer"][0]["metadata"]
    assert "knowledge" not in shown

    # 4. database bounds: wrong version, wrong type and oversize objects are dropped by the function itself
    for bad in ({"v": 2}, "text", ["x"], {"v": 1, "pad": "x" * 9000}):
        _, _, done = write("bad", {"knowledge": bad}, thread)
        assert done.status_code == 200 and "knowledge" not in done.json()["metadata"]

    # 5. another account can neither read the thread nor write evidence into it
    status_is(read(thread, other["Authorization"].split()[1]), 404, "Reject cross-owner source read")
    denied = rpc(live, other, "chat_finish_turn", p_trip_id=trip_id, p_thread_id=thread, p_request_id=str(uuid4()),
                 p_content="x", p_metadata={"knowledge": sealed})
    assert denied.status_code in {400, 403, 404}
    # 6. a sealed object copied to another request id (or thread) is not accepted by the application
    moved_thread, moved_request, _ = write("Copied answer", {"knowledge": sealed})
    copied = [item for item in read(moved_thread).json()["items"] if item["content"] == "Copied answer"][0]["metadata"]
    assert "knowledge" not in copied
    # 7. direct table writes remain impossible
    direct = live.supabase.post("/rest/v1/chat_messages", headers=auth, json={
        "trip_id": trip_id, "thread_id": thread, "role": "assistant", "content": "forged", "metadata": {"knowledge": sealed}})
    assert direct.status_code in {401, 403}
