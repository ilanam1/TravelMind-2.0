import asyncio
from copy import deepcopy
import json
import os
from types import SimpleNamespace

import httpx
import pytest

from backend.agents.contracts import ExecutionFailure
from evaluation.agent_stage67b4 import r5b_launcher as r5b, r5b_scoring, runner
import test_local_supabase_b4_evaluation as b4
from test_agents import agent_catalog, setup
from test_b4_r4_cohort_launcher import KEY, rows, scripted_transport
from test_local_supabase_extended_replanning import live_backend_env, planning_catalog
from test_local_supabase_itinerary import local_admin
from test_local_supabase_planning import scenario
from test_local_supabase_trips import live
from test_trips import TRIP_ID, mock_token


@pytest.fixture
def gate(tmp_path, monkeypatch):
    monkeypatch.setattr(r5b, "CONTROL", tmp_path / "control")
    monkeypatch.setattr(r5b, "LOCK", tmp_path / "lock.json")
    monkeypatch.setattr(r5b, "frozen_inputs", lambda: {"synthetic": True})
    r5b.LOCK.write_text('{"synthetic": true}', encoding="utf-8")


def test_exact_proposal_text_and_bounds(tmp_path):
    proposal = json.loads(r5b.MANIFEST.with_name("r5a-development-proposal.json").read_bytes())
    manifest = r5b.load_manifest()
    for current, old in zip(manifest["cases"], proposal["cases"], strict=True):
        assert all(current[key] == old[key] for key in ("id", "language", "message", "expected", "forbidden"))
    assert manifest["forbidden_for_all"] == proposal["forbidden_for_all"]
    assert manifest["cases"][0]["rule"]["legacy"] is False
    ledger = runner.Ledger(tmp_path / "ledger.jsonl", manifest)
    for case in manifest["cases"]:
        for _ in range(3):
            ledger.reserve(case["id"], False)
            ledger.reserve(case["id"], True)
    with pytest.raises(ExecutionFailure):
        ledger.reserve("B3-01", False)
    attempts = rows(ledger.path)
    assert len(attempts) == 36
    assert sum(row["input_reserved"] for row in attempts) == 147456
    assert sum(row["output_reserved"] for row in attempts) == 13824


def test_authorization_refusals(gate):
    digest = r5b.verify_lock()
    with pytest.raises(FileNotFoundError):
        r5b.verify_authorization()
    with pytest.raises(ValueError):
        r5b.authorize("wrong", digest)
    r5b.authorize(r5b.PHRASE, digest)
    r5b.verify_authorization()
    with pytest.raises(FileExistsError):
        r5b.authorize(r5b.PHRASE, digest)
    r5b.LOCK.write_text('{"synthetic": false}', encoding="utf-8")
    with pytest.raises(ValueError, match="frozen"):
        r5b.verify_authorization()
    r5b.write_once(r5b.CONTROL / "consumed.json", {})
    with pytest.raises(ValueError, match="consumed"):
        r5b.verify_authorization()


def test_six_case_runner_stops_on_invalid_generation(gate, setup, monkeypatch, tmp_path):
    r5b.authorize(r5b.PHRASE, r5b.verify_lock())
    monkeypatch.setattr(runner, "create_app", lambda _settings, agent_provider, **_: setup(agent_provider)[0])
    sent = []

    def respond(request):
        sent.append(request.url.path)
        if request.url.path.endswith("/input_tokens"):
            return httpx.Response(200, json={"input_tokens": 1800})
        return httpx.Response(200, json={"status": "completed", "usage": {"input_tokens": 100, "output_tokens": 10},
                                         "output": [{"type": "message", "role": "assistant",
                                                     "content": [{"type": "output_text", "text": KEY}]}]})

    async def snapshot():
        return {"saved": "unchanged"}

    dispatch = r5b.make_dispatch(tmp_path, r5b.verify_authorization(), KEY, lambda _: httpx.MockTransport(respond),
                                 rehearsal=True)
    summary = asyncio.run(dispatch(r5b.Settings(), {"active": f"/trips/{TRIP_ID}"}, mock_token(),
                                   {"days": [runner.paris_today().isoformat()]}, snapshot, ()))
    assert summary["completed"] == 1 and len(summary["unexecuted"]) == 5
    assert summary["stopped"] == "provider_or_accounting_stop" and not summary["automated_gate"]
    assert sent == ["/v1/responses/input_tokens", "/v1/responses"]
    assert rows(tmp_path / "provider-events.jsonl")[-1]["parse_stage"] == "decision_json"
    assert all(KEY not in file.read_text(encoding="utf-8") for file in tmp_path.glob("*.jsonl"))


@pytest.mark.skipif(os.environ.get("TRAVELMIND_RUN_SUPABASE_INTEGRATION") != "1", reason="Local Supabase opt-in")
def test_six_case_local_rehearsal(gate, live, scenario, local_admin, planning_catalog, live_backend_env, tmp_path):
    r5b.authorize(r5b.PHRASE, r5b.verify_lock())
    directory = tmp_path / "six-case-rehearsal"
    directory.mkdir()
    sent = []

    def mocked_provider(case):
        delegate = scripted_transport(case, sent)

        async def respond(request):
            payload = json.loads(request.content)
            assert [tool["name"] for tool in payload["tools"]] == [
                "get_current_itinerary", "search_trip_pois", "preview_trip_changes",
            ]
            return await delegate.handle_async_request(request)

        return httpx.MockTransport(respond)

    run = r5b.make_dispatch(directory, r5b.verify_authorization(), KEY, mocked_provider, rehearsal=True)

    async def dispatch(settings, paths, owner, reference, snapshot, protected):
        summary = await run(settings, paths, owner, reference, snapshot, protected)
        cases = rows(directory / "cases.jsonl")
        assert len(cases) == summary["completed"] == summary["passed"] == 6
        assert summary["automated_gate"] and summary["owner_review_required"]
        assert all(row["unchanged"] for row in cases)
        for case, row in zip(r5b.load_manifest()["cases"], cases, strict=True):
            def evaluate(calls, decisions):
                return r5b_scoring.score(case, row["status"], row["observed"], calls, decisions,
                                         row["attempts"], True, reference)

            assert evaluate(row["calls"], row["decisions"])["semantic"]
            if case["rule"]["kind"] == "itinerary":
                for edit in r5b.load_manifest()["cases"][:3]:
                    finding = r5b_scoring.score(edit, 200, row["observed"], row["calls"], row["decisions"],
                                                row["attempts"], True, reference)
                    assert not finding["semantic"]
                continue
            for key, value in (("operation", "add_poi"), ("day_number", 9), ("time", "17:42")):
                wrong = deepcopy(row["calls"])
                wrong[0]["arguments"]["changes"][0][key] = value
                assert not evaluate(wrong, row["decisions"])["semantic"]
            wrong = deepcopy(row["calls"])
            wrong[0]["arguments"]["scope"] = "localized" if wrong[0]["arguments"]["scope"] == "full_trip" else "full_trip"
            assert not evaluate(wrong, row["decisions"])["semantic"]
            assert not evaluate(row["calls"], [{"decision": "use_results", "evidence": [2]}])["semantic"]
        assert len(rows(directory / "request-attempts.jsonl")) == len(rows(directory / "provider-events.jsonl")) == len(sent) == 24
        assert all(KEY not in file.read_text(encoding="utf-8") for file in directory.glob("*.jsonl"))
        return summary

    b4.test_b4_fixture_cohort(live, scenario, local_admin, planning_catalog, live_backend_env, tmp_path,
                             SimpleNamespace(b4_owner_dispatch=dispatch))
