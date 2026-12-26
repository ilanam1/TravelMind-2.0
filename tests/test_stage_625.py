"""Stage 6.25: unified local DEMO environment — configuration, budgets, multi-trip access, secrets, launcher (all offline).

No provider request is made anywhere in this file: the provider transport is a local mock and the key is a synthetic sentinel.
"""

import json
import os
import re
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest

from backend import demo_preflight
from backend.agents.runtime import AgentAvailability, LiveDemo
from backend.demo_mode import (
    DEFAULT_ASSISTANT_USD, DEFAULT_ATTRACTION_DAILY_USD, DEFAULT_ATTRACTION_MONTHLY_USD, DEFAULT_CAMPAIGN_USD, DEFAULT_TURNS,
    AssistantLedger, load_limits, manual_refresh,
)
from backend.discovery_store import DiscoveryOverlay
from backend.intelligence_policy import load_policy
from test_agents import agent_catalog, chat, setup  # noqa: F401
from test_trips import TRIP_ID, call, mock_token

ROOT = Path(__file__).resolve().parents[1]
SENTINEL = "sk-test-SENTINEL-0000000000000000000000"


def demo_env(**extra):
    return {"TRAVELMIND_AGENT_MAX_USD": "0.60", "TRAVELMIND_AGENT_DEMO_TURNS": "60", "TRAVELMIND_DEMO_CAMPAIGN_USD": "1.20",
            "TRAVELMIND_INTELLIGENCE_DAILY_USD": "0.40", "TRAVELMIND_INTELLIGENCE_MONTHLY_USD": "0.80",
            "TRAVELMIND_INTELLIGENCE_PROFILE": "demo", "TRAVELMIND_INTELLIGENCE_DEMO_CONFIRMED": "1"} | extra


# ---- Budget configuration ---------------------------------------------------------------------------------------------------

def test_defaults_are_the_owner_budget_and_sum_to_one_dollar_per_session():
    limits = load_limits({})
    assert (limits.assistant_usd, limits.attraction_daily_usd, limits.attraction_monthly_usd) == (0.60, 0.40, 0.80)
    assert (DEFAULT_ASSISTANT_USD, DEFAULT_ATTRACTION_DAILY_USD, DEFAULT_ATTRACTION_MONTHLY_USD) == (0.60, 0.40, 0.80)
    assert limits.combined_session_usd == 1.0 and limits.turns == DEFAULT_TURNS == 60 and DEFAULT_CAMPAIGN_USD == 1.20


@pytest.mark.parametrize("raw", ["", "abc", "-1", "0", "nan", "inf", "99999"])
def test_an_invalid_limit_falls_back_to_the_default_never_to_unlimited(raw):
    limits = load_limits({"TRAVELMIND_AGENT_MAX_USD": raw, "TRAVELMIND_INTELLIGENCE_DAILY_USD": raw,
                          "TRAVELMIND_AGENT_DEMO_TURNS": raw})
    assert limits.assistant_usd == 0.60 and limits.attraction_daily_usd == 0.40 and limits.turns == 60


def test_limits_are_configurable_without_code_changes():
    limits = load_limits({"TRAVELMIND_AGENT_MAX_USD": "0.25", "TRAVELMIND_AGENT_DEMO_TURNS": "30",
                          "TRAVELMIND_INTELLIGENCE_DAILY_USD": "0.10", "TRAVELMIND_INTELLIGENCE_MONTHLY_USD": "0.30"})
    assert (limits.assistant_usd, limits.turns, limits.attraction_daily_usd, limits.attraction_monthly_usd) == (0.25, 30, 0.10, 0.30)


def test_the_attraction_policy_takes_the_demo_caps_and_the_shared_ledger_refuses_beyond_them(tmp_path):
    policy = load_policy(demo_env())
    assert policy.profile == "demo" and policy.valid and policy.daily_usd == 0.40 and policy.monthly_usd == 0.80
    overlay = DiscoveryOverlay(tmp_path / "overlay.sqlite3")
    limits = {"daily_requests": policy.daily_requests, "daily_usd": policy.daily_usd, "monthly_requests": policy.monthly_requests,
              "monthly_usd": policy.monthly_usd, "user_daily_requests": 1000, "attraction_daily_requests": 1000}
    now = int(datetime(2026, 12, 22, 12, tzinfo=UTC).timestamp())
    accepted = []
    for _ in range(12):
        reservation, refusal = overlay.reserve_spend("extraction", now, limits, subject="u", identity=None, kind="extraction", estimate=0.05)
        accepted.append(reservation is not None)
        if refusal:
            assert refusal == "global_daily_budget"
    assert sum(accepted) == 8                                  # 8 x 0.05 = USD 0.40: the combined spend can never reach more
    assert overlay.usage_summary(now)["day_usd"] == pytest.approx(0.40)
    # discovery and extraction share ONE ledger: a discovery reservation after that is refused too
    assert overlay.reserve_spend("discovery", now, limits, subject="u", identity=None, kind="discovery", estimate=0.01)[1] == "global_daily_budget"
    # the persistent ledger survives a "restart" (a new overlay object on the same file)
    assert DiscoveryOverlay(tmp_path / "overlay.sqlite3").usage_summary(now)["day_usd"] == pytest.approx(0.40)


# ---- Assistant ledger: restart behaviour -------------------------------------------------------------------------------------

def test_the_ledger_carries_todays_spend_across_a_backend_restart(tmp_path):
    ledger = AssistantLedger(tmp_path / "ledger.json")
    limits = load_limits({})
    first = LiveDemo.full(limits, ledger)
    assert first.budget.max_usd == pytest.approx(0.60) and first.submitted == 0
    first.submitted, first.budget.spent_usd = 5, 0.21
    first.budget.api_requests, first.budget.embedding_requests = 12, 2
    first.persist()
    restarted = LiveDemo.full(limits, AssistantLedger(tmp_path / "ledger.json"))
    assert restarted.budget.spent_usd == pytest.approx(0.21) and restarted.submitted == 5
    assert restarted.budget.max_usd == pytest.approx(0.60) and restarted.availability(uuid4()).remaining_chat_turns == 55
    stored = json.loads((tmp_path / "ledger.json").read_text(encoding="utf-8"))
    assert set(next(iter(stored["days"].values()))) == {"spent_usd", "turns", "api_requests", "embedding_requests"}


def test_a_new_utc_day_starts_a_new_session_allowance_but_the_campaign_cap_still_applies(tmp_path):
    ledger = AssistantLedger(tmp_path / "ledger.json")
    limits = load_limits({})
    yesterday = datetime.now(UTC) - timedelta(days=1)
    ledger.record(spent_usd=0.60, turns=20, api_requests=40, embedding_requests=3, now=yesterday)
    spent, remaining, turns = ledger.allowance(limits)
    assert spent == 0 and turns == 0 and remaining == pytest.approx(0.60)          # day cap fresh, campaign 1.20 - 0.60 = 0.60
    ledger.record(spent_usd=0.60, turns=20, api_requests=40, embedding_requests=3, now=yesterday - timedelta(days=1))
    assert ledger.allowance(limits)[1] == pytest.approx(0.0)                       # campaign total 1.20 reached: nothing left
    assert LiveDemo.full(limits, ledger).availability(uuid4()).status == "provider_unavailable"


def test_an_unreadable_ledger_fails_closed(tmp_path, monkeypatch):
    path = tmp_path / "ledger.json"
    path.write_text("{not json", encoding="utf-8")
    ledger = AssistantLedger(path)
    assert not ledger.readable() and ledger.allowance(load_limits({}))[1] == 0.0
    monkeypatch.setenv("TRAVELMIND_AGENT_ALLOW_LIVE", "1")
    monkeypatch.setenv("OPENAI_API_KEY", SENTINEL)
    demo = LiveDemo.full(load_limits({}), ledger)
    assert demo.availability(uuid4()).status == "provider_unavailable" and not demo.claim(uuid4())


def test_the_ledger_holds_counters_only(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", SENTINEL)
    ledger = AssistantLedger(tmp_path / "ledger.json")
    demo = LiveDemo.full(load_limits({}), ledger)
    demo.persist()
    text = (tmp_path / "ledger.json").read_text(encoding="utf-8")
    assert SENTINEL not in text and TRIP_ID not in text and re.fullmatch(r"[\s\S]*", text)


# ---- Multi-trip access and security ------------------------------------------------------------------------------------------

def live(monkeypatch):
    monkeypatch.setenv("TRAVELMIND_AGENT_ALLOW_LIVE", "1")
    monkeypatch.setenv("OPENAI_API_KEY", SENTINEL)


def test_full_demo_allows_any_trip_while_the_historical_demo_stays_single_trip(monkeypatch, tmp_path):
    live(monkeypatch)
    full = LiveDemo.full(load_limits({}), AssistantLedger(tmp_path / "l.json"))
    assert full.availability(uuid4()).status == "live_demo" and full.availability(uuid4()).scope == "session"
    historical = LiveDemo(uuid4())
    assert historical.availability(uuid4()).status == "disabled" and historical.availability(historical.trip_id).status == "live_demo"
    assert historical.availability(historical.trip_id).scope is None


def test_ownership_is_still_checked_before_the_demo_is_consulted(setup, monkeypatch, tmp_path):
    live(monkeypatch)
    demo = LiveDemo.full(load_limits({}), AssistantLedger(tmp_path / "l.json"))
    foreign, _ = setup(visible=None, agent_live_demo=demo)           # the caller does not own the trip
    status_path = f"/trips/{TRIP_ID}/agents/status"
    assert call(foreign, "GET", status_path, mock_token()).status_code == 404
    assert chat(foreign, "Hello").status_code == 404 and demo.submitted == 0 and demo.budget.api_requests == 0
    owner, _ = setup(agent_live_demo=demo)
    body = call(owner, "GET", status_path, mock_token()).json()
    assert body["status"] == "live_demo" and body["scope"] == "session" and body["remaining_chat_turns"] == 60


def test_a_turn_is_persisted_and_the_exhausted_budget_blocks_only_the_assistant(setup, monkeypatch, tmp_path):
    live(monkeypatch)
    sent = []
    create_provider = LiveDemo.provider

    def handle(request):
        sent.append(request.url.path)
        if request.url.path.endswith("/input_tokens"):
            return httpx.Response(200, json={"input_tokens": 2500})
        return httpx.Response(200, json={"status": "completed", "output": [{
            "type": "message", "role": "assistant", "phase": "final_answer",
            "content": [{"type": "output_text", "text": json.dumps({
                "decision": "unsupported_knowledge", "evidence": [], "message": "I cannot verify that.", "language": "en",
                "knowledge_basis": "none"})}]}], "usage": {"input_tokens": 2500, "output_tokens": 30}})

    def factory(self):
        provider = create_provider(self)
        provider.transport = httpx.MockTransport(handle)
        return provider

    monkeypatch.setattr(LiveDemo, "provider", factory)
    ledger = AssistantLedger(tmp_path / "l.json")
    demo = LiveDemo.full(load_limits({}), ledger)
    app, calls = setup(agent_live_demo=demo)
    result = chat(app, "When was the building founded?").json()
    assert result["code"] == "unsupported_knowledge" and len(sent) == 2
    stored = ledger.today()
    assert stored["turns"] == 1 and stored["spent_usd"] > 0 and stored["api_requests"] == 2
    assert stored["spent_usd"] == pytest.approx(demo.budget.spent_usd)
    # exhaust the money: further paid turns are refused BEFORE any provider request, and the status says so
    demo.budget.spent_usd = demo.budget.max_usd
    sent.clear()
    blocked = chat(app, "Another question")
    assert blocked.status_code == 503 and sent == []
    status = call(app, "GET", f"/trips/{TRIP_ID}/agents/status", mock_token()).json()
    assert status["status"] == "provider_unavailable"
    # free functions are untouched by the exhausted AI budget
    assert call(app, "GET", "/health", mock_token()).status_code == 200
    # a restart does not hand out a fresh allowance
    demo.persist()
    again = LiveDemo.full(load_limits({}), AssistantLedger(tmp_path / "l.json"))
    assert again.availability(uuid4()).status == "provider_unavailable"


def test_the_status_route_omits_nulls_so_the_historical_payload_is_unchanged(setup):
    demo = LiveDemo(UUID(TRIP_ID))
    app, _ = setup(agent_live_demo=demo)
    body = call(app, "GET", f"/trips/{TRIP_ID}/agents/status", mock_token()).json()
    assert set(body) <= {"status", "remaining_chat_turns", "estimated_spend_usd", "spend_cap_usd"}


# ---- Local runtime factory ----------------------------------------------------------------------------------------------------

def local_env(monkeypatch, tmp_path, **extra):
    from dataclasses import replace

    from backend import local_runtime
    from backend.config import Settings

    settings = replace(Settings(), poi_registry_path=tmp_path / "registry.duckdb")
    monkeypatch.setattr(local_runtime, "local_settings", lambda: settings)
    monkeypatch.setenv("TRAVELMIND_DEMO_LEDGER", str(tmp_path / "ledger.json"))
    for name in ("TRAVELMIND_AGENT_ALLOW_LIVE", "OPENAI_API_KEY", "TRAVELMIND_DISCOVERY_ALLOW_LIVE", "TRAVELMIND_INTELLIGENCE_ALLOW_LIVE",
                 "TRAVELMIND_INTELLIGENCE_PROFILE", "TRAVELMIND_INTELLIGENCE_DEMO_CONFIRMED", "TRAVELMIND_INTELLIGENCE_DAILY_USD",
                 "TRAVELMIND_INTELLIGENCE_MONTHLY_USD", "TRAVELMIND_DEMO_MANUAL_REFRESH", "TRAVELMIND_DEMO_FULL"):
        monkeypatch.delenv(name, raising=False)
    for key, value in extra.items():
        monkeypatch.setenv(key, value)
    return local_runtime


def test_the_demo_factory_refuses_to_start_without_the_launcher_flag(monkeypatch, tmp_path):
    runtime = local_env(monkeypatch, tmp_path)
    with pytest.raises(RuntimeError, match="start-demo"):
        runtime.create_demo_app()


def test_a_free_demo_has_no_paid_capability_and_no_provider(monkeypatch, tmp_path):
    runtime = local_env(monkeypatch, tmp_path, TRAVELMIND_DEMO_FULL="1")
    app = runtime.create_demo_app()
    assert app is not None and manual_refresh()
    assert os.environ.get("OPENAI_API_KEY") is None


@pytest.mark.parametrize("missing", ["TRAVELMIND_INTELLIGENCE_DAILY_USD", "TRAVELMIND_INTELLIGENCE_MONTHLY_USD"])
def test_paid_attractions_are_refused_without_explicit_usd_caps(monkeypatch, tmp_path, missing):
    env = demo_env(TRAVELMIND_DEMO_FULL="1", TRAVELMIND_INTELLIGENCE_ALLOW_LIVE="1", TRAVELMIND_DISCOVERY_ALLOW_LIVE="1",
                   OPENAI_API_KEY=SENTINEL, TRAVELMIND_AGENT_ALLOW_LIVE="1")
    env.pop(missing)
    runtime = local_env(monkeypatch, tmp_path, **env)
    monkeypatch.delenv(missing, raising=False)
    with pytest.raises(RuntimeError, match=missing):
        runtime.create_demo_app()


def test_the_attraction_policy_must_not_exceed_the_demo_caps(monkeypatch, tmp_path):
    env = demo_env(TRAVELMIND_DEMO_FULL="1", TRAVELMIND_INTELLIGENCE_ALLOW_LIVE="1", OPENAI_API_KEY=SENTINEL, TRAVELMIND_AGENT_ALLOW_LIVE="1",
                   TRAVELMIND_INTELLIGENCE_DEMO_CONFIRMED="0")   # profile not confirmed -> the development policy (USD 0.50/day) applies
    runtime = local_env(monkeypatch, tmp_path, **env)
    with pytest.raises(RuntimeError, match="does not match"):
        runtime.create_demo_app()


def test_a_live_demo_app_starts_with_every_limit_explicit_and_the_key_stays_out_of_responses(monkeypatch, tmp_path):
    env = demo_env(TRAVELMIND_DEMO_FULL="1", TRAVELMIND_INTELLIGENCE_ALLOW_LIVE="1", TRAVELMIND_DISCOVERY_ALLOW_LIVE="1",
                   OPENAI_API_KEY=SENTINEL, TRAVELMIND_AGENT_ALLOW_LIVE="1")
    runtime = local_env(monkeypatch, tmp_path, **env)
    app = runtime.create_demo_app()
    schema = json.dumps(app.openapi())
    assert SENTINEL not in schema
    assert not (tmp_path / "ledger.json").exists()           # nothing is written merely by starting


# ---- Free preflight -----------------------------------------------------------------------------------------------------------

def preflight_env(tmp_path, **extra):
    root = tmp_path / "builds"
    for name in demo_preflight.RAG_DIRECTORIES:
        (root / name).mkdir(parents=True)
    env = demo_env(TRAVELMIND_KNOWLEDGE_ENABLED="1", TRAVELMIND_KNOWLEDGE_ARTIFACT_ROOT=str(root), TRAVELMIND_KNOWLEDGE_STRATEGY="dense",
                   TRAVELMIND_INTELLIGENCE_ALLOW_LIVE="1", TRAVELMIND_DISCOVERY_ALLOW_LIVE="1")
    return env | extra


@pytest.fixture
def stub_settings(monkeypatch, tmp_path):
    from dataclasses import replace

    from backend.config import Settings
    monkeypatch.setattr("backend.local_runtime.local_settings", lambda: replace(Settings(), poi_registry_path=tmp_path / "registry.duckdb"))


def names(checks):
    return {item.name: item for item in checks}


def test_preflight_reports_limits_rag_and_policy_without_values_or_requests(monkeypatch, tmp_path, stub_settings):
    monkeypatch.setenv("OPENAI_API_KEY", SENTINEL)
    checks = demo_preflight.run_checks(preflight_env(tmp_path), ledger=AssistantLedger(tmp_path / "l.json"))
    by = names(checks)
    assert by["limits"].ok and by["assistant_ledger"].ok and by["rag_artifacts"].ok and by["rag_strategy"].ok
    assert by["attraction_policy"].ok and "profile demo" in by["attraction_policy"].detail
    text = demo_preflight.render(checks)
    assert SENTINEL not in text and "No provider request was made" in text


def test_preflight_fails_for_missing_rag_artifacts_and_an_oversized_attraction_policy(tmp_path, stub_settings):
    env = preflight_env(tmp_path, TRAVELMIND_KNOWLEDGE_ARTIFACT_ROOT=str(tmp_path / "nowhere"))
    env["TRAVELMIND_INTELLIGENCE_DAILY_USD"] = "0.40"
    checks = names(demo_preflight.run_checks(env | {"TRAVELMIND_INTELLIGENCE_DEMO_CONFIRMED": "0"}, ledger=AssistantLedger(tmp_path / "l.json")))
    assert not checks["rag_artifacts"].ok and not checks["attraction_policy"].ok


def test_preflight_reports_an_unreadable_ledger_as_a_failure(tmp_path, stub_settings):
    path = tmp_path / "l.json"
    path.write_text("[]", encoding="utf-8")
    assert not names(demo_preflight.run_checks(demo_env(), ledger=AssistantLedger(path)))["assistant_ledger"].ok


def test_usage_is_reported_separately_for_the_assistant_and_attractions(tmp_path, monkeypatch):
    ledger = AssistantLedger(tmp_path / "l.json")
    ledger.record(spent_usd=0.123, turns=4, api_requests=9, embedding_requests=1)
    monkeypatch.chdir(tmp_path)
    report = demo_preflight.usage_report(demo_env(), ledger=ledger)
    assert "Assistant + RAG query embeddings" in report and "USD 0.1230 of 0.6" in report and "4 of 60 turns" in report
    assert "Attraction discovery + visitor intelligence" in report and "not an invoice" in report


# ---- RAG and manual refresh flags -------------------------------------------------------------------------------------------

def test_rag_is_configured_dense_from_the_launcher_environment(monkeypatch, tmp_path):
    from backend.agents.knowledge_rag import RagSettings
    from backend.knowledge.config import KnowledgeSettings
    env = preflight_env(tmp_path)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    settings = KnowledgeSettings.from_env()
    assert settings.enabled and settings.artifact_root == (tmp_path / "builds").resolve()
    assert RagSettings.from_env().strategy == "dense"
    monkeypatch.delenv("TRAVELMIND_KNOWLEDGE_ENABLED")
    assert not KnowledgeSettings.from_env().enabled            # disabled by default everywhere else


def test_manual_refresh_flag_marks_discovery_and_visitor_information_responses(monkeypatch):
    from backend.attraction_intelligence import AttractionDetails
    from backend.discovery import DiscoveryStatus
    assert AttractionDetails.model_fields["auto_refresh"].default is True and DiscoveryStatus.model_fields["auto_refresh"].default is True
    monkeypatch.delenv("TRAVELMIND_DEMO_MANUAL_REFRESH", raising=False)
    assert not manual_refresh()
    monkeypatch.setenv("TRAVELMIND_DEMO_MANUAL_REFRESH", "1")
    assert manual_refresh()


# ---- Launcher scripts ----------------------------------------------------------------------------------------------------------

START = (ROOT / "scripts" / "start-demo.ps1").read_text(encoding="utf-8")
STOP = (ROOT / "scripts" / "stop-demo.ps1").read_text(encoding="utf-8")
POWERSHELL = shutil.which("powershell.exe") or shutil.which("powershell")


def test_the_launcher_never_persists_or_prints_the_key():
    for script in (START, STOP):
        assert not re.search(r"setx|SetEnvironmentVariable\([^)]*'(User|Machine)'\)|\$PROFILE|Add-Content|Out-File.*(env|key)", script, re.IGNORECASE)
        assert "\\.env" not in script and ".env`" not in script
        assert not re.search(r"Write-Host[^\n]*\$keyText|Write-Host[^\n]*OPENAI_API_KEY\s*=|Write-Output[^\n]*\$keyText", script)
    assert "-AsSecureString" in START and START.count("Read-Host 'OpenAI API key") == 1       # exactly one masked prompt
    assert "ZeroFreeBSTR" in START and "$keyText = $null" in START


def test_the_key_goes_only_to_the_backend_environment_not_to_arguments_or_the_frontend():
    assert START.count("$backendEnv['OPENAI_API_KEY'] = $keyText") == 1
    assert "OPENAI_API_KEY" not in re.search(r"\$backendArgs = .*", START).group(0)
    frontend = START[START.index("$frontendEnv = @{"):START.index("$frontend = Start-Child")]
    assert "'OPENAI_API_KEY' = $null" in frontend and "SECRET_KEY' = $null" in frontend
    assert START.index("$backend = Start-Child") < START.index("$frontend = Start-Child")        # backend first, then the frontend


def test_the_launcher_asks_for_confirmation_before_the_key_and_has_a_free_dry_run():
    assert START.index("Type $confirmation") < START.index("Read-Host 'OpenAI API key")
    assert "ENABLE TRAVELMIND DEMO SESSION" in START and "-Preflight" in START and "-NoLive" in START
    assert "if ($Preflight) {" in START and START.index("if ($Preflight) {") < START.index("Read-Host 'OpenAI API key")


def test_the_launcher_never_resets_or_installs_and_never_kills_unrelated_processes():
    for forbidden in ("supabase db reset", "db reset", "migration up", "npm install", "npm.cmd install", "Stop-Process", "Remove-Item -Recurse"):
        assert forbidden not in START.replace("Run: npm.cmd install --prefix frontend_web (not done automatically)", "")
    assert "taskkill" in START and START.count("taskkill") == 3                      # only for children it created itself
    assert "Stop-Process" not in STOP and "StartTime" in STOP and "CommandLine" in STOP   # stop verifies identity before killing


def test_default_ports_and_budget_defaults_match_the_documentation():
    for text in ("$AssistantUsd = 0.60", "$AttractionDailyUsd = 0.40", "$AttractionMonthlyUsd = 0.80", "$CampaignUsd = 1.20", "$Turns = 60",
                 "$BackendPort = 8000", "$FrontendPort = 5173", "C:\\TravelMindBuilds"):
        assert text in START


@pytest.mark.skipif(POWERSHELL is None, reason="Windows PowerShell is required")
@pytest.mark.parametrize("script", ["start-demo.ps1", "stop-demo.ps1"])
def test_the_scripts_parse(script):
    command = (f"$e=$null;$t=$null;[void][System.Management.Automation.Language.Parser]::ParseFile('{ROOT / 'scripts' / script}',[ref]$t,[ref]$e);"
               "if($e.Count){$e|%{$_.Message};exit 1}")
    done = subprocess.run([POWERSHELL, "-NoProfile", "-Command", command], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stdout


@pytest.mark.skipif(POWERSHELL is None, reason="Windows PowerShell is required")
def test_invalid_limits_are_rejected_before_anything_runs():
    done = subprocess.run([POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ROOT / "scripts" / "start-demo.ps1"),
                           "-Preflight", "-AssistantUsd", "50"], capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
    assert done.returncode != 0 and "AssistantUsd" in (done.stderr + done.stdout)


@pytest.mark.skipif(POWERSHELL is None, reason="Windows PowerShell is required")
def test_stop_without_a_session_record_touches_nothing(tmp_path):
    state = ROOT / "data" / "diagnostics" / "demo-session.json"
    if state.exists():
        pytest.skip("a real demo session record exists")
    done = subprocess.run([POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ROOT / "scripts" / "stop-demo.ps1")],
                          capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
    assert done.returncode == 0 and "No process was touched" in done.stdout


# ---- Stop script: only the recorded, verified launcher processes are stopped ---------------------------------------------------

def _start_time(pid):
    done = subprocess.run([POWERSHELL, "-NoProfile", "-Command", f"(Get-Process -Id {pid}).StartTime.ToUniversalTime().ToString('o')"],
                          capture_output=True, text=True, timeout=60)
    return done.stdout.strip()


def _stop(state):
    path = ROOT / "data" / "diagnostics" / "demo-session.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state), encoding="utf-8")
    return subprocess.run([POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ROOT / "scripts" / "stop-demo.ps1")],
                          capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL), path


@pytest.mark.skipif(POWERSHELL is None, reason="Windows PowerShell is required")
@pytest.mark.parametrize("matches", [True, False])
def test_stop_kills_a_recorded_process_only_when_its_identity_still_matches(matches):
    real = ROOT / "data" / "diagnostics" / "demo-session.json"
    if real.exists():
        pytest.skip("a real demo session record exists")
    dummy = subprocess.Popen(["cmd.exe", "/c", "ping -n 120 127.0.0.1 > nul & rem uvicorn"], creationflags=0x08000000)
    try:
        started = _start_time(dummy.pid)
        entry = {"pid": dummy.pid, "started": started if matches else "2000-01-01T00:00:00.0000000Z", "port": 8000}
        done, path = _stop({"backend": entry, "frontend": {"pid": None, "port": 5173, "owned": False}, "supabase_started_by_launcher": False})
        assert done.returncode == 0 and not path.exists()                      # the record is consumed either way
        assert "left running" in done.stdout                                   # the reused/foreign frontend is never touched
        if matches:
            dummy.wait(timeout=20)
            assert "backend: stopped" in done.stdout
        else:
            assert dummy.poll() is None and "NOT stopped" in done.stdout       # a recycled/foreign PID is not killed
    finally:
        if dummy.poll() is None:
            dummy.kill()
        (ROOT / "data" / "diagnostics" / "demo-session.json").unlink(missing_ok=True)
