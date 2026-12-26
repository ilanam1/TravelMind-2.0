"""Stage 6.18-R1 bounded live validation (BILLABLE). Run by the owner in their own terminal; the key is read masked.

Isolated: uses a fresh overlay under evaluation/stage_6_18/live/, never the application's overlay or limits.
The pipeline runs under the real "demo" usage policy, configured for this process only (DAILY_REQUESTS/DAILY_USD set
to the limits below), and a stricter run guard enforces <= MAX_REQUESTS paid requests and <= MAX_USD estimated spend,
checked before every paid request. Stops on provider 401/429. The key is never printed, logged or written.

  --preflight            free: Wikidata identity checks only, no key, no OpenAI request
  --max-requests N --max-usd X   override the proposed limits (still bounded by the approved ceiling you give it)
"""
import asyncio
import getpass
import json
import os
import sqlite3
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import httpx

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

def _option(name: str, default: float) -> float:
    return float(sys.argv[sys.argv.index(name) + 1]) if name in sys.argv else default


MAX_REQUESTS = int(_option("--max-requests", 14))
MAX_USD = _option("--max-usd", 0.50)
RESERVE_USD = 0.05  # worst-case cost of one more request, kept free before it is allowed
OUT = ROOT / "evaluation" / "stage_6_18" / "live"
APP_OVERLAY = ROOT / "data" / "external" / "poi_identity_registry.discovery.sqlite3"

# R1 run (priority: the owner's observed failures first). The Wikidata id is NOT given: the pipeline must resolve it from
# name and coordinates, exactly as it does for a catalog place in the application.
# name, city, zone, latitude, longitude, group
ATTRACTIONS = [
    ("Museo Capitolino", "Rome", "Europe/Rome", 41.8933, 12.4828, "owner failure: no hours/prices/access/booking"),
    ("Colosseum", "Rome", "Europe/Rome", 41.8902, 12.4922, "owner failure: budget message, nothing shown"),
    ("Louvre", "Paris", "Europe/Paris", 48.8606, 2.3376, "problem: hours and general price"),
    ("Eiffel Tower", "Paris", "Europe/Paris", 48.8584, 2.2945, "operator blocked: alternative sources"),
    ("Rijksmuseum", "Amsterdam", "Europe/Amsterdam", 52.3600, 4.8852, "language duplicates"),
    ("Alhambra", "Granada", "Europe/Madrid", 37.1761, -3.5881, "new, never tested"),
]
PREFLIGHT = {"Museo Capitolino": "Q333906", "Colosseum": "Q10285", "Louvre": "Q19675"}


COST_KEYS = ("estimated_usd", "extract_estimated_usd")  # search request / semantic extraction request


class Ledger:
    """Counts every permitted paid request and its cost, whatever happens to the refresh that made it.

    One request is open at a time. When the next request starts, the refresh ends, or the refresh raises, the open
    request is settled: its cost is the trace estimate that changed since the previous request, and when no estimate is
    available (failed request, unpriced model, exception) the full reserve is charged instead.
    """

    def __init__(self, reserve: float = RESERVE_USD):
        self.reserve, self.banked, self.requests, self.unknown = reserve, 0.0, 0, 0
        self.trace: dict | None = None
        self.seen: dict = {}
        self.open = False

    def attach(self, trace: dict | None) -> None:
        if trace is not self.trace:
            self.settle()
            self.trace, self.seen = trace, {}

    def _changed(self) -> list[float]:
        trace = self.trace or {}
        return [float(trace[key]) for key in COST_KEYS if trace.get(key) is not None and trace[key] != self.seen.get(key)]

    def settle(self) -> None:
        if not self.open:
            return
        known = self._changed()
        if known:
            self.banked += sum(known)
        else:
            self.banked += self.reserve
            self.unknown += 1
        self.seen = {key: (self.trace or {}).get(key) for key in COST_KEYS}
        self.open = False

    def can_start(self, max_requests: int, max_usd: float) -> bool:
        self.settle()
        return self.requests < max_requests and self.banked + self.reserve <= max_usd

    def started(self) -> None:
        self.requests += 1
        self.open = True

    def total(self) -> float:
        """Spend so far; an open request counts at least its reserve unless its estimate is already known."""
        known = self._changed() if self.open else []
        return self.banked + (sum(known) if known else self.reserve if self.open else 0.0)


async def run_refresh(agent, ledger: Ledger, target, city: str, zone: str):
    """Refresh one attraction; spend is settled even when the refresh raises."""
    try:
        return await agent.refresh((target,), city, zone), None
    except Exception as error:
        return None, error
    finally:
        ledger.settle()


def summarize_value(value) -> str:
    if hasattr(value, "model_dump"):
        return json.dumps(value.model_dump(mode="json"), ensure_ascii=False)[:700]
    return str(value)[:300]


def load_wikimedia_contact() -> bool:
    """Same source as scripts/start-local.ps1: the process variable, else the Windows user-level variable."""
    if not os.environ.get("TRAVELMIND_WIKIMEDIA_CONTACT", "").strip() and sys.platform == "win32":
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
                os.environ["TRAVELMIND_WIKIMEDIA_CONTACT"] = str(winreg.QueryValueEx(key, "TRAVELMIND_WIKIMEDIA_CONTACT")[0])
        except OSError:
            pass
    return bool(os.environ.get("TRAVELMIND_WIKIMEDIA_CONTACT", "").strip())


def previous_records() -> dict:
    """Read-only summary of what the application's own overlay already cached before this run."""
    if not APP_OVERLAY.is_file():
        return {}
    db = sqlite3.connect(f"file:{APP_OVERLAY.as_posix()}?mode=ro", uri=True)
    try:
        rows = db.execute("SELECT identity, field, source, retrieved FROM operational_record").fetchall()
    except sqlite3.Error:
        return {}
    finally:
        db.close()
    result: dict = {}
    for identity, field, url, at in rows:
        result.setdefault(identity, []).append({"field": field, "source": url,
                                                "retrieved_at": datetime.fromtimestamp(at, UTC).isoformat()})
    return result


async def main() -> None:
    print("Stage 6.18-R1 live validation: up to", MAX_REQUESTS, "paid requests and USD", MAX_USD,
          "(isolated overlay; application limits untouched).")
    if not load_wikimedia_contact():
        raise SystemExit("TRAVELMIND_WIKIMEDIA_CONTACT is not set (process or user level): Wikimedia would reject requests.")
    from backend.discovery_provider import wikimedia_user_agent as _agent
    async with httpx.AsyncClient(timeout=15, headers={"User-Agent": _agent()}) as probe:
        from backend.discovery_provider import resolve_wikidata_place
        for name, city, zone, latitude, longitude, group in ATTRACTIONS:
            try:  # non-billable preflight: no OpenAI request, no key needed yet
                found = await resolve_wikidata_place(probe, name, latitude, longitude)
            except httpx.HTTPError as error:
                raise SystemExit(f"Wikidata preflight failed ({type(error).__name__}); nothing billable happened.")
            expected = PREFLIGHT.get(name)
            print(f"  {name}: {found}" + (f" (expected {expected})" if expected and found != expected else ""))
            if expected and found != expected:
                raise SystemExit(f"Wikidata identity preflight did not resolve {name}; nothing billable happened.")
    print("Wikidata identity preflight OK (non-billable).")
    if "--preflight" in sys.argv:
        return
    if input("Type ENABLE STAGE 6.18 LIVE VALIDATION to continue: ").strip() != "ENABLE STAGE 6.18 LIVE VALIDATION":
        raise SystemExit("Cancelled.")
    key = getpass.getpass("OpenAI API key (masked): ").strip()
    if not key:
        raise SystemExit("A key is required.")
    os.environ["OPENAI_API_KEY"] = key
    os.environ["TRAVELMIND_INTELLIGENCE_ALLOW_LIVE"] = "1"
    # The real demo policy, for this process only, with this run's limits as its daily limits.
    os.environ.update({"TRAVELMIND_INTELLIGENCE_PROFILE": "demo", "TRAVELMIND_INTELLIGENCE_DEMO_CONFIRMED": "1",
                       "TRAVELMIND_INTELLIGENCE_DAILY_REQUESTS": str(MAX_REQUESTS),
                       "TRAVELMIND_INTELLIGENCE_DAILY_USD": str(MAX_USD)})

    import backend.attraction_intelligence as module
    from backend.attraction_intelligence import AttractionIntelligence, OpenAIIntelligence, Target, live_intelligence_provider
    from backend.discovery_provider import TRACE, wikimedia_user_agent
    from backend.discovery_store import DiscoveryOverlay

    state = {"stopped": None}
    ledger = Ledger()

    provider = live_intelligence_provider()
    if provider is None:
        raise SystemExit("Provider unavailable.")

    class Guarded(OpenAIIntelligence):
        async def _spend(self, kind: str = "extraction") -> bool:
            ledger.attach(TRACE.get())
            if state["stopped"] or not ledger.can_start(MAX_REQUESTS, MAX_USD):
                state["stopped"] = state["stopped"] or "budget_guard"
                trace = TRACE.get()
                if trace is not None:
                    trace["limit_reason"] = "global_daily_budget"
                return False
            if not await super()._spend(kind):
                state["stopped"] = state["stopped"] or "usage_policy_limit"
                return False
            ledger.started()
            print(f"  paid request {ledger.requests}/{MAX_REQUESTS}; estimated spend so far USD {ledger.total():.4f}")
            return True

    provider.__class__ = Guarded
    OUT.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    overlay_path = OUT / f"overlay-{stamp}.sqlite"
    agent = AttractionIntelligence(DiscoveryOverlay(overlay_path), provider)
    before = previous_records()
    report = {"started": stamp, "limits": {"max_requests": MAX_REQUESTS, "max_usd": MAX_USD},
              "policy": provider.policy.public(), "model": provider.model, "attractions": []}

    if True:
        for name, city, zone, latitude, longitude, group in ATTRACTIONS:
            row = {"name": name, "group": group, "city": city}
            report["attractions"].append(row)
            if state["stopped"] or not ledger.can_start(MAX_REQUESTS, MAX_USD):
                row["skipped"] = state["stopped"] or "budget_guard"
                continue
            target = Target(uuid4(), name, latitude, longitude, None)
            print(name)
            paid_before, usd_before = ledger.requests, ledger.total()
            outcome, error = await run_refresh(agent, ledger, target, city, zone)
            if error is not None:  # one attraction must not end the evaluation; its spend is already settled
                row.update(result="error", error=type(error).__name__, paid_requests=ledger.requests - paid_before,
                           estimated_usd=round(ledger.total() - usd_before, 5))
                print(f"  refresh failed: {type(error).__name__}")
                continue
            with sqlite3.connect(overlay_path) as db:
                diag = db.execute("SELECT outcome, record FROM diagnostic WHERE identity=? ORDER BY id DESC LIMIT 1",
                                  (str(target.identity),)).fetchone()
            record = json.loads(diag[1]) if diag else {}
            usd = ledger.total() - usd_before
            if record.get("http_status") in (401, 429) or record.get("extract_http_status") in (401, 429) \
                    or record.get("provider_refused") or diag and diag[0] in ("provider_auth_failed", "provider_rate_limited"):
                state["stopped"] = f"provider_refused_{record.get('provider_refused') or diag[0]}"
            details = agent.details(target.identity)
            fields = {}
            for field in ("opening_hours", "price", "accessibility", "booking", "restrictions", "official_website"):
                info = details.fields[field]
                fields[field] = {"status": info.status, "sources": [
                    {"url": s.source_url, "method": s.method, "retrieved_at": s.retrieved_at.isoformat(),
                     "values": [{"value": summarize_value(v.value), "evidence": v.evidence} for v in s.values]}
                    for s in info.sources]}
            row.update(result=outcome, reason=details.reason, paid_requests=ledger.requests - paid_before,
                       estimated_usd=round(usd, 5), diagnostic_outcome=diag[0] if diag else None,
                       provider={k: record.get(k) for k in (
                           "model_configured", "model_actual", "http_status", "limit_reason", "provider_refused", "input_tokens", "output_tokens",
                           "completed_searches", "extract_http_status", "extract_input_tokens", "extract_output_tokens",
                           "official_domain_count", "seed_count", "seed_pages", "semantic", "semantic_claimed",
                           "semantic_verified", "semantic_rejections", "semantic_rejection_samples", "wikidata_resolved", "wikidata_ids",
                           "cited_count", "lead_count", "accepted_source_count", "stage_outcome",
                           "elapsed_ms")},
                       fetches=record.get("fetches"), rejections=record.get("rejections"), fields=fields,
                       newly_retrieved=True)
            # A repeat request must be served from the cache with zero provider requests.
            paid_mid = ledger.requests
            again, again_error = await run_refresh(agent, ledger, target, city, zone)
            if again_error is not None:
                again = f"error:{type(again_error).__name__}"
            row["repeat_refresh"] = {"result": again, "new_paid_requests": ledger.requests - paid_mid}
            print(f"  result={outcome} reason={details.reason} repeat={again} spend=USD {ledger.total():.4f}")

    report.update(total_paid_requests=ledger.requests, total_estimated_usd=round(ledger.total(), 5),
                  requests_with_unknown_cost_charged_at_reserve=ledger.unknown, stopped=state["stopped"],
                  previously_cached_in_application_overlay={
                      "attractions": len(before), "records": sum(len(v) for v in before.values()),
                      "note": "Records already cached by the application; read-only, never imported."},
                  finished=datetime.now(UTC).isoformat())
    path = OUT / f"live_results-{stamp}.json"
    path.write_text(json.dumps(report, indent=1, ensure_ascii=False), encoding="utf-8")
    print(f"Done: {ledger.requests} paid requests, estimated USD {ledger.total():.4f}. Results: {path}")


if __name__ == "__main__":
    asyncio.run(main())
