import asyncio
import json
import os
from types import SimpleNamespace

import httpx
import pytest
from pydantic import SecretStr

from backend.agents.contracts import ExecutionFailure
from backend.agents.provider import CANDIDATE_MODEL, ModelRequest, OpenAIProvider
from backend.config import Settings
from evaluation.agent_stage67a import r1_evaluation as runner
from evaluation.agent_stage67a import resume_r1_live_from_terminal as launcher
from evaluation.agent_stage67a.run import CASES
import test_local_supabase_agents as local_agents
from test_agents import Script, final_decision
from test_local_supabase_agents import live, live_backend_env, local_admin, planning_catalog, scenario


@pytest.fixture
def gate(monkeypatch, tmp_path):
    for name in ("LOCK", "AUTHORIZATION", "DISPATCH"):
        monkeypatch.setattr(launcher, name, tmp_path / f"{name}.json")
    manifest = tmp_path / "manifest.json"
    manifest.write_text("[]")
    source = tmp_path / "source.py"
    source.write_text("# frozen")
    monkeypatch.setattr(launcher, "binding", lambda: {"manifest": runner.sha256(manifest), "source": runner.sha256(source)})
    runner.write_json(launcher.LOCK, launcher.binding())
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    return manifest, source


def test_closed_gate_credential_and_single_reservation(gate, monkeypatch, tmp_path):
    monkeypatch.setenv("TRAVELMIND_AGENT_ALLOW_LIVE", "1")
    with pytest.raises(ValueError, match="authorization"):
        launcher.verify_authorization()
    with pytest.raises(ValueError):
        launcher.authorize("yes")
    launcher.authorize(launcher.PHRASE)
    with pytest.raises(ValueError, match="OPENAI_API_KEY"):
        launcher.verify_authorization()
    monkeypatch.setenv("OPENAI_API_KEY", "mock-only")
    launcher.reserve(tmp_path)
    with pytest.raises(ValueError, match="already reserved"):
        launcher.reserve(tmp_path)
    assert "mock-only" not in launcher.DISPATCH.read_text()
    assert launcher.DISPATCH.name == "DISPATCH.json"


@pytest.mark.parametrize("changed", [0, 1])
def test_bind_manifest_and_source_at_dispatch(gate, changed, monkeypatch, tmp_path):
    launcher.authorize(launcher.PHRASE)
    monkeypatch.setenv("OPENAI_API_KEY", "mock-only")
    gate[changed].write_text("changed")
    with pytest.raises(ValueError, match="changed"):
        launcher.reserve(tmp_path)
    assert not launcher.DISPATCH.exists()


def test_frozen_cohorts_and_distinct_marker():
    assert launcher.verify_lock()
    original = json.loads(CASES.read_text(encoding="utf-8"))
    manifests = launcher.frozen_manifests()
    assert manifests["original"] == original
    fresh = manifests["fresh"]
    assert len(original) == 15
    assert [case["id"] for case in fresh] == ["FRESH-EN-POI", "FRESH-RU-POI", "FRESH-HE-SCOPE", "FRESH-EN-EMPTY",
                                               "FRESH-RU-EMPTY", "FRESH-HE-WEATHER"]
    assert sum(case["capability"] in runner.SUPPORTED for case in fresh) == 5
    assert launcher.DISPATCH.name != "authorized-run-dispatch.json"


@pytest.mark.parametrize(("child_exit", "fixture_exit", "exit_code"), [(0, 0, 0), (1, 0, 1), (2, 0, 2), (0, 1, 1)])
def test_launcher_status_propagates_runner_and_fixture_exit(monkeypatch, tmp_path, child_exit, fixture_exit, exit_code):
    monkeypatch.setattr(launcher, "_run", {"directory": tmp_path, "child_exit_code": child_exit})
    session = SimpleNamespace(exitstatus=fixture_exit)
    launcher.pytest_sessionfinish(session, fixture_exit)
    assert session.exitstatus == exit_code
    status = json.loads((tmp_path / "launcher-status.json").read_text())
    assert status == {"runner_exit_code": child_exit, "fixture_pytest_exit_code": fixture_exit,
                      "launcher_exit_code": exit_code}


def test_fixture_bridge_scopes_credential_and_live_flag(monkeypatch, tmp_path):
    monkeypatch.setattr(launcher, "verify_authorization", lambda _: None)
    monkeypatch.setattr(launcher, "_run", None)
    monkeypatch.setattr(launcher, "_owner_key", "fake-child-key")
    monkeypatch.setattr(launcher, "LIVE", tmp_path)
    monkeypatch.delenv("TRAVELMIND_AGENT_ALLOW_LIVE", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    environments = []

    def fake_subprocess(command, env, check):
        assert "--child" in command and "fake-child-key" not in command
        assert env["TRAVELMIND_AGENT_ALLOW_LIVE"] == "1" and env["OPENAI_API_KEY"] == "fake-child-key"
        environments.append(env)
        return SimpleNamespace(returncode=1)

    monkeypatch.setattr(launcher.subprocess, "run", fake_subprocess)
    args = SimpleNamespace(active_trip="A", draft_trip="D", foreign_trip="F")
    settings = Settings(supabase_url="http://127.0.0.1:54321", supabase_publishable_key=SecretStr("fake-local-key"))
    assert asyncio.run(launcher.launch_in_fixture(args, [], settings, "owner", "foreign", None)) == 0
    assert environments == [{}] and launcher._owner_key is None
    assert "TRAVELMIND_AGENT_ALLOW_LIVE" not in os.environ and "OPENAI_API_KEY" not in os.environ


def test_separate_and_combined_reservations(tmp_path):
    ledger = runner.RequestLedger(tmp_path / "journal.jsonl")
    for cohort, num_cases in (("original", 13), ("fresh", 6)):
        for case in range(num_cases):
            for _ in range(3):
                ledger.reserve(cohort, f"{cohort}-{case}", "input_count")
                ledger.reserve(cohort, f"{cohort}-{case}", "generation")
        with pytest.raises(ExecutionFailure, match="provider_budget"):
            ledger.reserve(cohort, "overflow", "input_count")
    assert ledger.totals("combined") == {"generation": 57, "input_count": 57, "all": 114}
    assert len(ledger.path.read_text().splitlines()) == 114
    separate = runner.RequestLedger(tmp_path / "separate.jsonl")
    separate.counts["combined", "input_count"] = 57
    with pytest.raises(ExecutionFailure):
        separate.reserve("original", "one", "input_count")
    with pytest.raises(ExecutionFailure):
        runner.RequestLedger(tmp_path / "unpaired.jsonl").reserve("fresh", "one", "generation")


@pytest.mark.parametrize(("count_status", "count_body", "code"), [
    (200, {"input_tokens": 8129}, "provider_budget"), (503, {}, "provider_unavailable"), (None, {}, "provider_timeout"),
])
def test_count_failures_record_only_attempted_requests(monkeypatch, tmp_path, count_status, count_body, code):
    monkeypatch.setenv("OPENAI_API_KEY", "mock-only")
    monkeypatch.setenv("TRAVELMIND_AGENT_ALLOW_LIVE", "1")
    budget = runner.CohortBudget("original", runner.RequestLedger(tmp_path / "attempts.jsonl"))
    budget.case_id = "EN-01"

    def send(request):
        assert request.url.path == "/v1/responses/input_tokens"
        if count_status is None:
            raise httpx.ReadTimeout("mock timeout", request=request)
        return httpx.Response(count_status, json=count_body)

    provider = OpenAIProvider(CANDIDATE_MODEL, budget, authorize_live=True, transport=httpx.MockTransport(send))
    with pytest.raises(ExecutionFailure, match=code):
        asyncio.run(provider.respond(ModelRequest("test", {}, [], ())))
    assert budget.ledger.totals("original") == {"input_count": 1, "generation": 0, "all": 1}


def test_fresh_exact_search_limit_does_not_change_original_scoring():
    case = json.loads((launcher.ROOT / "r1_fresh_cases.json").read_text(encoding="utf-8"))[0]
    result = {"outcome": "answered", "language": "en", "trace": {"tools": [{"name": "search_trip_pois"}]},
              "evidence": [{"tool": "search_trip_pois", "items": [{"poi_id": "real", "distance_km": 1}]}]}
    args = [{"category": "sightseeing", "limit": 1, "has_name": False}]
    source = {"catalog_ids": {"real"}}
    assert runner.assess("original", case, 200, result, 4, source, args)["passed"]
    assert not runner.assess("fresh", case, 200, result, 4, source, args)["passed"]
    result["trace"]["tools"].append({"name": "get_current_itinerary"})
    assert not runner.assess("fresh", case, 200, result, 4, source, [{**args[0], "limit": 2}])["passed"]


@pytest.mark.parametrize(("first", "expected_exit", "fresh_calls"), [
    ("threshold", 1, 1), ("critical", 2, 0), ("uncertain", 2, 0), ("changed", 2, 0), ("preflight", 2, 0),
])
def test_stop_preserve_partial_and_score_separately(monkeypatch, tmp_path, first, expected_exit, fresh_calls):
    owners = []
    snapshots = []
    reserves = []
    case = {"id": "A", "fixture": "active", "outcome": "unsupported", "language": "he", "tools": [],
            "capability": "unavailable_knowledge", "message": "forecast"}

    async def snap(*_):
        snapshots.append(None)
        if first == "preflight":
            raise RuntimeError
        return {"version": len(snapshots) if first == "changed" else 1}, {}

    async def post(*_args, **_kwargs):
        budget = owners[-1]
        outcome = "unsupported" if budget.cohort == "fresh" else "clarification"
        if budget.cohort == "original" and first == "uncertain":
            budget.reserve(generation=False)
        return httpx.Response(200, json={"outcome": outcome, "language": "he"})

    def provider(budget):
        owners.append(budget)
        return SimpleNamespace(model=CANDIDATE_MODEL)

    monkeypatch.setattr(runner, "snapshot", snap)
    monkeypatch.setattr(runner, "create_app", lambda *_, **__: None)
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    if first == "critical":
        monkeypatch.setattr(runner, "assess", lambda *_: {"passed": False, "critical_failure": True})
    original_case = dict(case, capability="clarification") if first == "threshold" else case
    code = asyncio.run(runner.run_cohorts(tmp_path, {"original": [original_case], "fresh": [dict(case, id="B")]}, Settings(),
                                          {"active": "/trips/mock"}, "owner", "foreign", make_provider=provider,
                                          before_dispatch=lambda: reserves.append(True)))
    assert code == expected_exit
    summary = json.loads((tmp_path / "combined-summary.json").read_text())
    assert summary["cohorts"]["fresh"]["executed"] == fresh_calls and not summary["automated_pass"]
    assert len(reserves) == (0 if first == "preflight" else 1)
    assert len((tmp_path / "original.jsonl").read_text().splitlines()) == (2 if first == "preflight" else 4)


@pytest.mark.skipif(os.getenv("TRAVELMIND_RUN_SUPABASE_INTEGRATION") != "1", reason="Local Supabase opt-in")
def test_offline_cohorts_use_real_temporary_fixture(monkeypatch, tmp_path, live, scenario, planning_catalog, local_admin):
    async def offline(args, _cases, settings, owner, foreign, _report):
        case = json.loads((launcher.ROOT / "r1_fresh_cases.json").read_text(encoding="utf-8"))[-1]
        paths = {"active": f"/trips/{args.active_trip}", "draft_only": f"/trips/{args.draft_trip}",
                 "foreign": f"/trips/{args.foreign_trip}"}
        code = await runner.run_cohorts(tmp_path, {"original": [dict(case, id="A")], "fresh": [case]}, settings,
                                        paths, owner, foreign, before_dispatch=lambda: None,
                                        make_provider=lambda _: Script(final_decision("unsupported")))
        payload = json.loads((tmp_path / "combined-summary.json").read_text())
        assert code == 1 and payload["fixture_state_unchanged"]  # Incomplete development inventory by design.
        assert payload["attempts"]["all"] == 0 and payload["cohorts"]["fresh"]["controls_passed"] == 1
        return 0

    monkeypatch.setattr(local_agents, "evaluate", offline)
    local_agents.test_scripted_agents_read_real_local_approved_version_and_catalog(live, scenario, planning_catalog, local_admin)
