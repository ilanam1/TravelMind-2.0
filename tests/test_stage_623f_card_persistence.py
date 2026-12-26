"""Stage 6.23F investigation (updated for Stage 6.23F-R1): what survives a browser reload (offline, no provider, no database).

Original finding (Stage 6.23F, before 6.23F-R1): only the answer text, the allow-listed operational metadata and the signed knowledge
sources were stored with an assistant message; structured tool-result cards were live-only (Stage 6.19). Stage 6.23F-R1 added the
signed `evidence` envelope for three read-only informational cards (tests/test_stage_623f_r1.py). What stays pinned here:
  * `evidence` is still not a key that the plain allow-lists pass through (it is only written by the sealing path);
  * the retrieval (knowledge) result of a grounded answer is NOT a restorable card: its sources persist as the separate signed
    `knowledge` object and the evidence list is empty on replay;
  * replay never makes a provider request.
"""

import json
from uuid import uuid4

from backend.agents.conversations import SAFE_METADATA, WRITE_METADATA
from test_stage_623d import final, knowledge_call, passage, retrieved, StubRag  # noqa: F401
from test_stage_623d_r1 import ask, build  # noqa: F401
from test_stage_623f_r1 import card_store  # noqa: F401
from test_agents import agent_catalog, setup  # noqa: F401


def test_grounded_answer_keeps_sources_but_stores_no_card_and_replay_is_free(setup, agent_catalog, card_store):
    p = passage()
    rag = StubRag(retrieved(p))
    app, provider, _ = build(setup, agent_catalog, rag, knowledge_call(), final("Built in the twelfth century.", "supported", [p.ref]))
    request_id = str(uuid4())
    first = ask(app, "When was the cathedral built?", request_id)
    assert first["evidence"], "the live response carries the structured tool results"
    stored = card_store.carried.rows[-1]["metadata"]
    assert "evidence" not in stored and "cards" not in stored and set(stored) <= {*WRITE_METADATA, "knowledge"}
    assert "evidence" not in SAFE_METADATA and "evidence" not in WRITE_METADATA   # only the sealing path may write it
    assert "retrieved" not in json.dumps(stored)  # no retrieval tool-result payload is stored
    before = len(provider.requests)
    again = ask(app, "When was the cathedral built?", request_id, first["thread_id"])
    assert again["replayed"] and again["message"] == first["message"] and again["knowledge"]["sources"] == first["knowledge"]["sources"]
    assert again["evidence"] == []                       # a retrieval result is not restored as a card
    assert len(provider.requests) == before              # and replay is free
    assert len([row for row in card_store.carried.rows if row["role"] == "assistant"]) == 1
