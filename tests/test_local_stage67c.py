"""One opt-in real-local workflow with every OpenAI request intercepted."""

import json
import os
from types import SimpleNamespace

import httpx
import pytest

from backend.agents.personalization_contracts import PREFERENCE_TOOL, RECOMMENDATION_TOOL
from backend.main import create_app
from evaluation.agent_stage67a.r1_evaluation import api_client
from evaluation.agent_stage67b4.cohort_provider_observability import ObservedOpenAIProvider
from evaluation.agent_stage67b4.runner import run_cases
from evaluation.agent_stage67c import smoke
from test_agents import ANSWER, READ, Script, action
from test_local_supabase_b4_evaluation import test_b4_fixture_cohort as run_b4_fixture
from test_local_supabase_extended_replanning import live_backend_env, planning_catalog
from test_local_supabase_itinerary import local_admin
from test_local_supabase_planning import scenario
from test_local_supabase_trips import live
from test_personalization_agents import interest, recommend_args

pytestmark = pytest.mark.skipif(os.getenv("TRAVELMIND_RUN_SUPABASE_INTEGRATION") != "1",
                                reason="Use the existing real-local Supabase stack.")

MOCK_KEY = "stage67c-test-transport-key"


def test_stage67c_real_local(live, scenario, local_admin, planning_catalog, live_backend_env, tmp_path):
    steps = {
        "C-01": action(PREFERENCE_TOOL, {"scope": "global", "changes": [interest("museums_art", "strong_like")]}),
        "C-02": action(PREFERENCE_TOOL, {"scope": "trip", "changes": [interest("nightlife", "dislike")]}),
        "C-03": action(RECOMMENDATION_TOOL, recommend_args(limit=3, temporary_interests=[interest("nature", "strong_like")])),
        "C-04": action(RECOMMENDATION_TOOL, recommend_args(limit=3)),
        "C-05": action(RECOMMENDATION_TOOL, recommend_args(limit=3, excluded_categories=["food_drink"])),
        "C-06": action("preview_trip_changes", {"scope": "full_trip", "changes": [{
            "operation": "shorten_day", "day_number": 2, "day_date": None, "relative_day": None, "time": "16:00",
        }]}),
    }
    requests = []

    def make_provider(case, budget):
        def intercept(request):
            payload = json.loads(request.content)
            assert payload["model"] == "gpt-5.4-mini-2026-03-17" and payload["reasoning"] == {"effort": "low"}
            assert {t["name"] for t in payload["tools"]} == {
                READ, "search_trip_pois", "preview_trip_changes", PREFERENCE_TOOL, RECOMMENDATION_TOOL,
                "get_trip_weather", "get_trip_knowledge",
            }
            assert MOCK_KEY not in json.dumps(payload)
            assert all(user.token not in json.dumps(payload) for user in live.users)
            requests.append(request.url.path)
            if request.url.path.endswith("/input_tokens"):
                return httpx.Response(200, json={"input_tokens": 3000})
            assert payload["max_output_tokens"] == 768 and payload["store"] is False
            tool, = steps[case["id"]].turn.calls
            return httpx.Response(200, json={
                "status": "completed",
                "output": [{"type": "function_call", "name": tool.name, "call_id": tool.id, "arguments": tool.arguments}],
                "usage": {"input_tokens": 3000, "output_tokens": 140},
            })

        return ObservedOpenAIProvider(budget, case_id=case["id"], credential=MOCK_KEY,
                                      evidence=tmp_path / "provider-events.jsonl", before_attempt=lambda: None,
                                      transport=httpx.MockTransport(intercept), reasoning="low")

    async def run(settings, paths, owner, reference, snapshot, protected):
        summary = await run_cases(tmp_path, settings, paths, owner, reference, snapshot, make_provider,
                                  before_dispatch=lambda: None, rehearsal=True, protected_secrets=protected,
                                  **smoke.RUNNER_OPTIONS)
        cases = {
            row["case_id"]: row for row in map(
                json.loads, (tmp_path / "cases.jsonl").read_text(encoding="utf-8").splitlines(),
            )
        }
        assert summary["automated_gate"], [(key, row["semantic"], row["backend"], row["critical"])
                                           for key, row in cases.items()]
        assert len(requests) == 12 and all(row["unchanged"] for row in cases.values())
        read_app = create_app(settings, agent_provider=Script(action(READ), ANSWER))
        async with api_client(read_app, owner) as api:
            result = await api.post(paths["active"] + "/agents/chat", json={"message": "Покажи текущий маршрут."})
            assert result.status_code == 200
            evidence, = result.json()["evidence"]
            assert evidence["version_id"] == reference["version"]["id"] and len(evidence["items"]) == 5
        app = create_app(settings)
        draft_preferences = paths["draft_only"] + "/preferences"
        async with api_client(app, live.users[1].token) as foreign:
            assert (await foreign.get(draft_preferences)).status_code == 404
            assert (await foreign.get("/preferences")).json()["interests"] == {}
            assert (await foreign.patch(draft_preferences, json={"interests": {"food": 1}})).status_code == 404
        async with api_client(app, owner) as api:
            for case_id, endpoint in (("C-01", "/preferences"), ("C-02", draft_preferences)):
                proposal = cases[case_id]["observed"]["evidence"][0]["proposal"]
                assert (await api.get(endpoint)).json()["interests"] == proposal["before"]
                headers = {"If-Match": proposal["revision"]}
                saved = await api.patch(endpoint, headers=headers, json=proposal["patch"])
                assert saved.status_code == 200 and saved.json()["interests"] == proposal["after"]
                stale = await api.patch(endpoint, headers=headers, json=proposal["patch"])
                assert stale.status_code == 412 and stale.json()["error"]["code"] == "preference_conflict"
            assert (await api.get(paths["active"] + "/itinerary/versions")).json()["results"][0]["id"] == evidence["version_id"]
        return summary

    async def dispatch(*args):
        return await smoke.with_smoke_fixture(run, *args)

    run_b4_fixture(live, scenario, local_admin, planning_catalog, live_backend_env, tmp_path,
                   SimpleNamespace(b4_owner_dispatch=dispatch))
