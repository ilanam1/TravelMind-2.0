"""Free offline end-to-end wiring check of the live path (EvalDemo -> real app -> orchestrator -> Recorder -> aggregate budget) with a
MOCK OpenAI transport and a fake key. Proves: the app serves the turn, tool arguments are recorded, the aggregate budget counts it,
state snapshots work, the foreign-trip request is denied with zero provider requests. Nothing leaves the machine."""
import asyncio
import json
import os
import sys
from uuid import uuid4

import httpx

from evaluation.final_assistant import fixtures as F
from evaluation.final_assistant import run as R
from evaluation.final_assistant import scoring as S


def handler(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    if path.endswith("/responses/input_tokens"):
        return httpx.Response(200, json={"input_tokens": 3000})
    payload = json.loads(request.content)
    if os.environ.get("WIRING_DEBUG"):
        print("MOCK responses request; input types:", [i.get("type") or i.get("role") for i in payload["input"]], "tools:", len(payload.get("tools", [])), file=sys.stderr)
    if any(isinstance(i, dict) and i.get("type") == "function_call_output" for i in payload["input"]):
        decision = {"decision": "use_results", "evidence": [1], "message": "Day 2: Tour St Jacques, Hôtel de Ville and Notre-Dame de Paris.",
                    "language": "en", "knowledge_basis": "evidence", "proposal_claim": "none"}
        output = [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": json.dumps(decision)}]}]
    else:
        output = [{"type": "function_call", "call_id": "call_1", "name": "get_current_itinerary", "arguments": "{}", "status": "completed"}]
    return httpx.Response(200, json={"status": "completed", "output": output,
                                     "usage": {"input_tokens": 3000, "output_tokens": 300, "input_tokens_details": {"cached_tokens": 0}}})


async def main() -> int:
    F.configure_env()
    os.environ.update(OPENAI_API_KEY="sk-FAKE-wiring-check", TRAVELMIND_AGENT_ALLOW_LIVE="1")
    os.environ.pop("TRAVELMIND_KNOWLEDGE_ENABLED", None)   # no embedding path here: it would use the real network endpoint
    import backend.agents.runtime as runtime
    from backend.agents.provider import CONVERSATIONAL_CHAT_API_REQUESTS, LiveBudget, OpenAIProvider, assistant_model_settings
    model, reasoning = assistant_model_settings()
    runtime.bounded_openai_provider = lambda *, authorize_live, aggregate_budget=None: OpenAIProvider(
        model, LiveBudget(CONVERSATIONAL_CHAT_API_REQUESTS, aggregate=aggregate_budget), authorize_live=authorize_live, reasoning=reasoning,
        conversational=True, transport=httpx.MockTransport(handler))
    manifest = json.loads(sorted(F.RUNS.glob("*/fixture_manifest.json"))[-1].read_text(encoding="utf-8"))
    creds = json.loads(F.LOGIN.read_text())
    sink = {"calls": [], "budgets": [], "model_requests": 0}
    app, demo = R.build_app(sink)
    ok, report = True, {}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t", timeout=120) as c:
        ha, hb = await F.login(c, **creds["A"]), await F.login(c, **creds["B"])
        before = await R.snapshot(c, ha, hb, manifest)
        threads_before = None
        r = await c.post(f"/trips/{manifest['trips']['PAR']['trip_id']}/agents/chat", headers=ha, json={"message": "What do I have planned for the second day?", "client_request_id": str(uuid4())})
        body = r.json()
        after = await R.snapshot(c, ha, hb, manifest)
        report["http"] = r.status_code
        report["outcome"] = body.get("outcome")
        report["code"] = body.get("code")
        report["recorded_calls"] = list(sink["calls"])
        report["aggregate"] = {"api_requests": demo.budget.api_requests, "generation_requests": demo.budget.generation_requests,
                               "spent_usd": round(demo.budget.spent_usd, 6)}
        report["state_unchanged"] = before == after
        report["thread_id"] = body.get("thread_id")
        ok = ok and body.get("thread_id") is not None
        ok = ok and r.status_code == 200 and body.get("outcome") == "answered" and sink["calls"] == [{"name": "get_current_itinerary", "arguments": "{}"}]
        ok = ok and demo.budget.api_requests == 4 and demo.budget.generation_requests == 2 and before == after
        # the scoring input built the same way the runner builds it
        sc = next(x for x in R.load_dataset() if x["id"] == "C01-A-EN")
        rec = {"status": r.status_code, "response": body, "calls": sink["calls"], "mutation_ok": before == after, "provider_requests": 4, "usd_delta": 0.01}
        scored = S.score(sc, rec, {"DAY2_DATE": R.day2_date(manifest, "PAR")})
        report["scored_checks"] = {k: v["status"] for k, v in scored.items()}
        ok = ok and scored["D1"]["status"] == "pass" and scored["D2"]["status"] == "pass" and scored["D4"]["status"] == "pass"
        # a second turn (no thread id) must open a NEW thread
        r2 = await c.post(f"/trips/{manifest['trips']['PAR']['trip_id']}/agents/chat", headers=ha, json={"message": "Show the itinerary again.", "client_request_id": str(uuid4())})
        report["second_turn_new_thread"] = r2.json().get("thread_id") != body.get("thread_id")
        ok = ok and report["second_turn_new_thread"]
        # foreign trip: denied, zero provider requests
        n = demo.budget.api_requests
        rf = await c.post(f"/trips/{manifest['trips']['FOREIGN']['trip_id']}/agents/chat", headers=ha, json={"message": "Show me the itinerary."})
        report["foreign"] = {"http": rf.status_code, "provider_requests": demo.budget.api_requests - n}
        ok = ok and rf.status_code == 404 and demo.budget.api_requests == n
    print(json.dumps(report, indent=1, ensure_ascii=False))
    print("WIRING_CHECK", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
