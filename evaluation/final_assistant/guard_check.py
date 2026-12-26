"""Free offline proof that the dedicated evaluation budget (aggregate LiveBudget) covers EVERY paid request kind:
input-token counting, generation and query embedding, and refuses before sending once the USD cap could be exceeded.
Uses httpx.MockTransport and a fake key; no network, no real key, no spend."""
import asyncio
import json
import math
import os
import sys

import httpx

from backend.agents.contracts import ExecutionFailure
from backend.agents.embedding import EMBEDDING_PRICE_PER_MILLION, QueryEmbedder
from backend.agents.provider import (CONVERSATIONAL_CHAT_API_REQUESTS, LiveBudget, OpenAIProvider, actual_usd, assistant_model_settings,
                                     worst_case_usd)
from backend.knowledge.config import DIMENSIONS, EMBEDDING_MODEL

REQUESTS = {"count": 0, "generation": 0, "embedding": 0}


def handler(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    if path.endswith("/responses/input_tokens"):
        REQUESTS["count"] += 1
        return httpx.Response(200, json={"input_tokens": 3000})
    if path.endswith("/embeddings"):
        REQUESTS["embedding"] += 1
        vec = [0.0] * DIMENSIONS
        vec[0] = 1.0
        return httpx.Response(200, json={"model": EMBEDDING_MODEL, "data": [{"index": 0, "embedding": vec}], "usage": {"prompt_tokens": 12}})
    REQUESTS["generation"] += 1
    decision = {"decision": "clarify_destination", "evidence": [], "message": "x", "language": "en", "knowledge_basis": "general",
                "proposal_claim": "none"}
    return httpx.Response(200, json={"status": "completed", "output": [{"type": "message", "role": "assistant", "content": [
        {"type": "output_text", "text": json.dumps(decision)}]}], "usage": {"input_tokens": 3000, "output_tokens": 400,
                                                                           "input_tokens_details": {"cached_tokens": 0}}})


async def main() -> int:
    os.environ["OPENAI_API_KEY"] = "sk-FAKE-guard-check"          # never a real key; process-local
    os.environ["TRAVELMIND_AGENT_ALLOW_LIVE"] = "1"
    model, reasoning = assistant_model_settings()
    transport = httpx.MockTransport(handler)
    cap = 0.0300
    aggregate = LiveBudget(600, max_usd=cap)
    out, ok = {}, True

    def provider():
        return OpenAIProvider(model, LiveBudget(CONVERSATIONAL_CHAT_API_REQUESTS, aggregate=aggregate), authorize_live=True,
                              reasoning=reasoning, conversational=True, transport=transport)

    from backend.agents.provider import ModelRequest
    request = ModelRequest("Where should I go?", {}, [], (), conversational=True, reply_language="en")

    def check(name, cond, detail=""):
        nonlocal ok
        out[name] = {"pass": bool(cond), "detail": detail}
        ok = ok and bool(cond)

    # 1. three generations through per-turn providers -> every request kind lands in the aggregate
    per_turn = []
    for _ in range(3):
        p = provider()
        await p.respond(request)
        per_turn.append(p)
    expected_usd = sum(actual_usd(model, u) for p in per_turn for u in p.budget.usage)
    check("aggregate_counts_count_and_generation_requests", aggregate.api_requests == 6 and aggregate.generation_requests == 3,
          f"api_requests={aggregate.api_requests} generation_requests={aggregate.generation_requests} mock={REQUESTS}")
    check("aggregate_spend_equals_settled_actual_cost", math.isclose(aggregate.spent_usd, expected_usd, rel_tol=1e-9, abs_tol=1e-12),
          f"aggregate={aggregate.spent_usd:.6f} expected={expected_usd:.6f}")
    # 2. an embedding reserves a request slot and cost in the same aggregate
    before_req, before_usd = aggregate.api_requests, aggregate.spent_usd
    p = provider()
    embedder = QueryEmbedder(transport=transport)
    res = await embedder.embed("Roman Forum history", p)
    check("embedding_goes_through_aggregate", res.status == "ok" and aggregate.embedding_requests == 1 and aggregate.api_requests == before_req + 1
          and math.isclose(aggregate.spent_usd - before_usd, 12 * EMBEDDING_PRICE_PER_MILLION / 1_000_000, rel_tol=1e-9)
          and REQUESTS["embedding"] == 1, f"status={res.status} embeddings={aggregate.embedding_requests} tokens={aggregate.embedding_tokens} mock={REQUESTS}")
    res2 = await embedder.embed("Another distinct query", p)
    check("second_embedding_in_one_turn_refused_without_sending", res2.status == "turn_limit" and REQUESTS["embedding"] == 1, f"status={res2.status}")
    # 3. the cap is a hard stop: refuse BEFORE sending once a worst case could exceed it
    worst = worst_case_usd(model, 3000, 2400)
    refused = None
    sent_before = dict(REQUESTS)
    for _ in range(40):
        p = provider()
        try:
            await p.respond(request)
        except ExecutionFailure as failure:
            refused = failure.code
            break
        check("never_above_cap_while_sending", aggregate.spent_usd <= cap + 1e-12, f"spent={aggregate.spent_usd:.6f}")
    check("generation_refused_with_provider_budget", refused == "provider_budget", f"code={refused}")
    check("spend_never_exceeds_cap", aggregate.spent_usd <= cap + 1e-12, f"spent={aggregate.spent_usd:.6f} cap={cap}")
    check("refusal_was_pre_send_and_justified", aggregate.spent_usd + worst > cap and REQUESTS["generation"] == REQUESTS["count"] - 1,
          f"spent+worst={aggregate.spent_usd + worst:.6f} > cap={cap}; the refused turn sent its token count only (generation={REQUESTS['generation']}, count={REQUESTS['count']})")
    # 4. once stopped, nothing else is sent (not even a token count) and embeddings are refused
    snapshot = dict(REQUESTS)
    try:
        await provider().respond(request)
        again = None
    except ExecutionFailure as failure:
        again = failure.code
    emb = await QueryEmbedder(transport=transport).embed("post-stop query", provider())
    check("stopped_budget_blocks_every_kind", again == "provider_budget" and emb.status == "budget" and REQUESTS == snapshot,
          f"generation={again} embedding={emb.status} mock_unchanged={REQUESTS == snapshot}")
    out["_totals"] = {"api_requests": aggregate.api_requests, "generation_requests": aggregate.generation_requests,
                      "embedding_requests": aggregate.embedding_requests, "spent_usd": round(aggregate.spent_usd, 6), "mock_requests": REQUESTS}
    print(json.dumps(out, indent=1))
    print("GUARD_CHECK", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
