"""Free, read-only preflight of the local DEMO configuration (Stage 6.25).

`python -m backend.demo_preflight` checks files, configuration and limits only. It sends no provider request, reads no API key
value (only whether one is present when asked to), never prints an environment value, and changes nothing.
Exit code 0 = every required check passed.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping
from dataclasses import dataclass

from .demo_mode import AssistantLedger, load_limits
from .intelligence_policy import load_policy

RAG_DIRECTORIES = ("wikivoyage-chunks-cl100k-v1", "wikivoyage-embeddings-cl100k-v1", "wikivoyage-pinned-v1")


@dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    detail: str
    required: bool = True


def run_checks(env: Mapping[str, str] | None = None, *, ledger: AssistantLedger | None = None) -> list[Check]:
    env = os.environ if env is None else env
    checks: list[Check] = []
    limits = load_limits(env)
    checks.append(Check("limits", limits.assistant_usd + limits.attraction_daily_usd <= 5.0,
                        f"assistant USD {limits.assistant_usd:g}, attractions USD {limits.attraction_daily_usd:g}/day "
                        f"(USD {limits.attraction_monthly_usd:g}/month), combined USD {limits.combined_session_usd:g} per session, "
                        f"assistant campaign cap USD {limits.campaign_usd:g}, {limits.turns} turns"))
    try:
        from .local_runtime import local_settings
        settings = local_settings()
        checks.append(Check("local_settings", True, "loopback Supabase gateway, publishable and server keys, GeoNames and POI catalog present"))
    except RuntimeError as error:
        checks.append(Check("local_settings", False, str(error)))
        settings = None
    if settings is not None:
        overlay = settings.poi_registry_path.with_suffix(".discovery.sqlite3")
        checks.append(Check("attraction_overlay", overlay.is_file(), "persistent discovery overlay and usage ledger"
                            if overlay.is_file() else "not found (it is created on first use; cached visitor information is absent)",
                            required=False))
    if (env.get("TRAVELMIND_KNOWLEDGE_ENABLED") or "") == "1":
        root = env.get("TRAVELMIND_KNOWLEDGE_ARTIFACT_ROOT") or ""
        missing = [name for name in RAG_DIRECTORIES if not os.path.isdir(os.path.join(root, name))] if root else list(RAG_DIRECTORIES)
        checks.append(Check("rag_artifacts", not missing, "all three accepted artifact directories found"
                            if not missing else "missing: " + ", ".join(missing)))
        from .knowledge.config import KnowledgeSettings
        try:
            local = KnowledgeSettings.from_env()
            files = {"lexical index": local.lexical_db, "exact lookup": local.lookup_db}
            absent = [label for label, path in files.items() if not path.is_file()]
            checks.append(Check("rag_indexes", not absent, "lexical index and exact lookup present"
                                if not absent else "missing: " + ", ".join(absent)))
        except ValueError as error:
            checks.append(Check("rag_indexes", False, str(error)))
        strategy = (env.get("TRAVELMIND_KNOWLEDGE_STRATEGY") or "dense").lower()
        checks.append(Check("rag_strategy", strategy in {"dense", "hybrid", "lexical"}, f"strategy {strategy}"))
    else:
        checks.append(Check("rag", True, "retrieval disabled for this configuration", required=False))
    attraction_live = env.get("TRAVELMIND_INTELLIGENCE_ALLOW_LIVE") == "1" or env.get("TRAVELMIND_DISCOVERY_ALLOW_LIVE") == "1"
    policy = load_policy(env)
    explicit = all(env.get(name) for name in ("TRAVELMIND_INTELLIGENCE_DAILY_USD", "TRAVELMIND_INTELLIGENCE_MONTHLY_USD"))
    within = policy.valid and policy.daily_usd <= limits.attraction_daily_usd + 1e-9 and policy.monthly_usd <= limits.attraction_monthly_usd + 1e-9
    if attraction_live:
        checks.append(Check("attraction_policy", within and explicit and policy.profile == "demo" and not policy.problem,
                            f"profile {policy.profile}, daily USD {policy.daily_usd:g}, monthly USD {policy.monthly_usd:g}, "
                            f"{policy.daily_requests} requests/day" + (f", problem {policy.problem}" if policy.problem else "")))
    else:
        checks.append(Check("attraction_policy", True, "paid attraction discovery and visitor intelligence are off", required=False))
    ledger = ledger or AssistantLedger()
    if ledger.readable():
        spent, remaining, turns = ledger.allowance(limits)
        checks.append(Check("assistant_ledger", True, f"today's recorded assistant spend USD {spent:.4f}, remaining USD {remaining:.4f} "
                            f"of the session cap, campaign total USD {ledger.total_spent():.4f} of {limits.campaign_usd:g}; {turns} turns used today"))
    else:
        checks.append(Check("assistant_ledger", False, "the assistant ledger file is unreadable; the assistant stays disabled until it is fixed or removed"))
    return checks


def render(checks: list[Check]) -> str:
    lines = [f"{'OK  ' if item.ok else 'FAIL' if item.required else 'WARN'}  {item.name}: {item.detail}" for item in checks]
    lines.append("No provider request was made; no key value was read or printed.")
    return "\n".join(lines)


def session_limits(env: Mapping[str, str]) -> dict[str, str]:
    """Limits the launcher recorded for the last session (no secrets), so a separate shell reports against the same caps."""
    import json
    from pathlib import Path

    if env.get("TRAVELMIND_AGENT_MAX_USD"):
        return {}
    try:
        data = json.loads(Path("data/diagnostics/demo-session.json").read_text(encoding="utf-8"))["limits"]
        return {"TRAVELMIND_AGENT_MAX_USD": str(data["assistant_usd"]), "TRAVELMIND_DEMO_CAMPAIGN_USD": str(data["campaign_usd"]),
                "TRAVELMIND_AGENT_DEMO_TURNS": str(data["turns"]),
                "TRAVELMIND_INTELLIGENCE_DAILY_USD": str(data["attraction_daily_usd"]),
                "TRAVELMIND_INTELLIGENCE_MONTHLY_USD": str(data["attraction_monthly_usd"]),
                "TRAVELMIND_INTELLIGENCE_PROFILE": "demo", "TRAVELMIND_INTELLIGENCE_DEMO_CONFIRMED": "1"}
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def usage_report(env: Mapping[str, str] | None = None, *, ledger: AssistantLedger | None = None, now: float | None = None) -> str:
    """Estimated spending, shown separately for the assistant and for attraction discovery/visitor intelligence (read-only)."""
    from time import time

    from .config import Settings
    from .discovery_store import DiscoveryOverlay

    env = dict(os.environ if env is None else env)
    env.update(session_limits(env))
    limits = load_limits(env)
    ledger = ledger or AssistantLedger()
    spent, remaining, turns = ledger.allowance(limits)
    lines = ["Estimated usage (local accounting, not an invoice or a provider balance):",
             f"  Assistant + RAG query embeddings, today (UTC): USD {spent:.4f} of {limits.assistant_usd:g}; "
             f"{turns} of {limits.turns} turns; remaining USD {remaining:.4f}; all demo days USD {ledger.total_spent():.4f} of {limits.campaign_usd:g}"]
    try:
        path = Settings.from_env().poi_registry_path.with_suffix(".discovery.sqlite3")
        summary = DiscoveryOverlay(path).usage_summary(int(now if now is not None else time()))
        policy = load_policy(env)
        lines.append(f"  Attraction discovery + visitor intelligence, today (UTC): USD {summary['day_usd']:.4f} of {policy.daily_usd:g} "
                     f"({summary['day_requests']} paid requests); this month USD {summary['month_usd']:.4f} of {policy.monthly_usd:g}")
    except (RuntimeError, OSError, ValueError) as error:
        lines.append(f"  Attraction usage unavailable: {type(error).__name__}")
    lines.append("  The assistant counters reset only on a new UTC day (or when the owner deletes the ledger file); the attraction ledger is persistent.")
    return "\n".join(lines)


def main() -> int:
    if "--usage" in sys.argv[1:]:
        print(usage_report())
        return 0
    checks = run_checks()
    print(render(checks))
    return 0 if all(item.ok or not item.required for item in checks) else 1


if __name__ == "__main__":
    sys.exit(main())
