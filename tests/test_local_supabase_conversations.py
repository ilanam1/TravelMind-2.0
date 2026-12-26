"""Real local Supabase conversation persistence (requires the Stage 6.17 migration to be applied locally)."""
import os
from dataclasses import replace
from uuid import UUID, uuid4

import pytest
from pydantic import SecretStr

from backend.config import Settings
from backend.main import create_app
from test_local_supabase_planning import approval, apply, live_backend_env, planning_catalog, preview, request_for, scenario  # noqa: F401
from test_local_supabase_itinerary import local_admin  # noqa: F401
from test_local_supabase_trips import live, status_is  # noqa: F401
from test_stage_617_assistant import Conversational, answer
from test_trips import call

pytestmark = pytest.mark.skipif(os.environ.get("TRAVELMIND_RUN_SUPABASE_INTEGRATION") != "1",
                                reason="Set TRAVELMIND_RUN_SUPABASE_INTEGRATION=1 for local conversation integration.")


def app_for(live, planning_catalog, provider):
    config = Settings(supabase_url=str(live.supabase.base_url).rstrip("/"),
                      supabase_publishable_key=SecretStr(live.supabase.headers["apikey"]),
                      pois_path=planning_catalog["catalog"], poi_registry_path=planning_catalog["registry"])
    return create_app(config, agent_provider=provider)


def test_conversations_persist_are_owner_scoped_and_idempotent(live, scenario, planning_catalog, local_admin):  # noqa: F811
    path, auth, trip_id = scenario
    try:
        run_scenario(live, path, auth, trip_id, planning_catalog)
    finally:  # the shared fixture withholds cleanup while a synthetic trip still has chat rows
        local_admin(f"DELETE FROM public.chat_threads WHERE trip_id = '{UUID(trip_id)}';")


def run_scenario(live, path, auth, trip_id, planning_catalog):
    token, other = auth["Authorization"].split()[1], live.users[1].bearer()["Authorization"].split()[1]
    probe = live.supabase.post("/rest/v1/rpc/chat_begin_turn", headers=auth, json={
        "p_trip_id": trip_id, "p_thread_id": None, "p_request_id": str(uuid4()), "p_content": "probe"})
    if probe.status_code == 404 and "PGRST202" in probe.text:
        pytest.skip("The Stage 6.17 chat persistence migration is not applied to this local database.")
    provider = Conversational(answer("שלום! איך אפשר לעזור?", basis="none"), answer("It costs nothing verified.", language="en", basis="none"))
    app = app_for(live, planning_catalog, provider)
    first_id = str(uuid4())
    first = call(app, "POST", path + "/agents/chat", token, json={"message": "שלום", "client_request_id": first_id}).json()
    assert first["thread_id"] and first["message_id"] and first["language"] == "he"
    again = call(app, "POST", path + "/agents/chat", token, json={
        "message": "שלום", "client_request_id": first_id, "thread_id": first["thread_id"]}).json()
    assert again["replayed"] is True and len(provider.requests) == 1
    follow = call(app, "POST", path + "/agents/chat", token, json={
        "message": "And the price?", "client_request_id": str(uuid4()), "thread_id": first["thread_id"]}).json()
    assert follow["language"] == "en" and [item.role for item in provider.requests[1].history] == ["user", "assistant"]

    # A clarification is stored as ordinary history in the real database, in order, with its outcome.
    clarifying = Conversational(answer("על איזה מקום מדובר?", decision="clarify_request"))
    asked = call(app_for(live, planning_catalog, clarifying), "POST", path + "/agents/chat", token, json={
        "message": "ספר לי עליו", "client_request_id": str(uuid4()), "thread_id": first["thread_id"]}).json()
    assert asked["outcome"] == "clarification" and asked["message_id"]

    # A new application instance (a backend restart) reads the same saved conversation.
    restarted = app_for(live, planning_catalog, Conversational())
    threads = call(restarted, "GET", path + "/agents/threads", token).json()
    assert first["thread_id"] in [item["id"] for item in threads["items"]]  # the probe call created one more
    messages = call(restarted, "GET", f"{path}/agents/threads/{first['thread_id']}/messages", token).json()
    assert [item["role"] for item in messages["items"]] == ["user", "assistant", "user", "assistant", "user", "assistant"]
    assert messages["items"][-1]["metadata"]["outcome"] == "clarification" and messages["items"][-1]["content"].startswith("על איזה")
    assert [item["seq"] for item in messages["items"]] == sorted(item["seq"] for item in messages["items"])
    page = call(restarted, "GET", f"{path}/agents/threads/{first['thread_id']}/messages?limit=2", token).json()
    assert len(page["items"]) == 2 and page["next_before_seq"] is not None

    # Another account can neither read nor write this trip's conversations.
    for method, url, body in (("GET", path + "/agents/threads", None),
                              ("GET", f"{path}/agents/threads/{first['thread_id']}/messages", None),
                              ("POST", path + "/agents/chat", {"message": "x", "client_request_id": str(uuid4()),
                                                              "thread_id": first["thread_id"]})):
        status_is(call(restarted, method, url, other, **({"json": body} if body else {})), 404, f"Reject cross-owner {url}")
    # Direct table writes remain impossible for authenticated users.
    direct = live.supabase.post("/rest/v1/chat_messages", headers=auth, json={
        "trip_id": trip_id, "thread_id": first["thread_id"], "role": "user", "content": "forged"})
    assert direct.status_code in {401, 403}
