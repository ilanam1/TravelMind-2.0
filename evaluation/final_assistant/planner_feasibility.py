"""Free offline check (scripted provider, zero paid requests) that the frozen replanning scenarios are feasible / refused as designed
on the REAL planner and the REAL local fixtures. Run before the dataset is frozen."""
import asyncio
import json
import sys
from pathlib import Path

import httpx

from backend.agents.contracts import ModelDecision, ToolCall
from backend.agents.provider import ModelResponse, ProviderTurn
from evaluation.final_assistant import fixtures as F


class Scripted:
    model = "scripted-feasibility"
    conversational = True

    def __init__(self, tool, args, claim=None):
        self.steps = iter([ModelResponse(ProviderTurn(calls=(ToolCall(id="call_1", name=tool, arguments=json.dumps(args, ensure_ascii=False)),))),
                           ModelResponse(ProviderTurn(decision=ModelDecision(decision="use_results", evidence=[1], message="ok", language="en",
                                                                              knowledge_basis="evidence", proposal_claim=claim)))])

    async def respond(self, request):
        self.last = next(self.steps, getattr(self, "last", None))
        return self.last


async def run(tool, args, trip, claim=None) -> dict:
    F.configure_env()
    from backend.config import Settings  # noqa: F401
    from backend.local_runtime import local_settings
    from backend.main import create_app
    app = create_app(local_settings(), agent_provider=Scripted(tool, args, claim))
    creds = json.loads(F.LOGIN.read_text())
    manifest = json.loads(sorted(F.RUNS.glob("*/fixture_manifest.json"))[-1].read_text(encoding="utf-8"))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t", timeout=180) as c:
        h = await F.login(c, **creds["A"])
        r = await c.post(f"/trips/{manifest['trips'][trip]['trip_id']}/agents/chat", headers=h, json={"message": "Preflight scripted request."})
        body = r.json()
        return {"http": r.status_code, "outcome": body.get("outcome"), "action_state": body.get("action_state"), "code": body.get("code"), "evidence": body.get("evidence") if "-v" in sys.argv else None,
                "tools": [(t["name"], t.get("failure"), (t.get("result") or {})) for t in (body.get("trace") or {}).get("tools", [])]}


if __name__ == "__main__":
    which = sys.argv[1]
    cases = {
        "C07-A": ("preview_trip_changes", {"scope": "full_trip", "changes": [{"operation": "replace_poi", "name": "Notre-Dame de Paris", "replacement": "Musée d'Orsay", "replacement_kind": "named", "day_requested": False}]}, "PAR"),
        "C07-B": ("preview_trip_changes", {"scope": "full_trip", "changes": [{"operation": "replace_poi", "name": "Louvre", "replacement": "Eiffel Tower", "replacement_kind": "named", "day_requested": False}]}, "PAR"),
    }
    tool, args, trip = cases[which]
    print(json.dumps(asyncio.run(run(tool, args, trip, "ready" if which == "C07-A" else None)), ensure_ascii=False, indent=1)[:2500])


async def sweep(trip: str, outgoing: str, candidates: list[str]) -> None:
    for name in candidates:
        res = await run("preview_trip_changes", {"scope": "full_trip", "changes": [{"operation": "replace_poi", "name": outgoing, "replacement": name,
                                                                                    "replacement_kind": "named", "day_requested": False}]}, trip, "ready")
        print(name, "->", res["outcome"], res["action_state"], res["tools"][0][2] if res["tools"] else None, flush=True)
