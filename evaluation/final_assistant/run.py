"""Final assistant evaluation runner.

  python -m evaluation.final_assistant.run --check          free preflight (no key, no paid request)
  python -m evaluation.final_assistant.run --live           the approved paid run (key typed at a masked prompt, never stored)

Scope: in-process FastAPI app over the LOCAL Supabase stack, the real assistant/orchestrator/planner/RAG; a dedicated evaluation budget
(aggregate LiveBudget, USD cap below) that is NOT the demo ledger. Paid attraction discovery/enrichment stay disabled. Sequential, one
turn per scenario, a new thread each (no thread_id), no reruns, no tuning.
"""
import argparse
import asyncio
import getpass
import hashlib
import json
import os
import random
import sys
import time
from uuid import uuid4
from datetime import UTC, datetime
from pathlib import Path

import httpx

from evaluation.final_assistant import fixtures as F

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
DATASET = HERE / "FINAL_ASSISTANT_EVALUATION_DATASET.jsonl"
FREEZE = HERE / "DATASET_FREEZE.json"
USD_CAP = 0.90
API_REQUEST_CAP = 700
SEED = 6271
STOP_CODES = {"provider_unavailable", "provider_timeout", "provider_error"}
KNOWLEDGE_ROOT = r"C:\TravelMindBuilds"


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_dataset() -> list[dict]:
    return [json.loads(line) for line in DATASET.read_text(encoding="utf-8").splitlines() if line.strip()]


def verify_freeze() -> dict:
    freeze = json.loads(FREEZE.read_text(encoding="utf-8"))
    actual = sha256(DATASET)
    if actual != freeze["dataset_sha256"]:
        raise SystemExit(f"Dataset hash {actual} differs from the frozen {freeze['dataset_sha256']}. Refusing to run.")
    return freeze


def order(rows: list[dict]) -> list[str]:
    """Seeded, language-stratified order: three blocks of 20, each holding one language version of every template."""
    rng = random.Random(SEED)
    blocks: list[list[str]] = [[], [], []]
    for tid in sorted({r["template"] for r in rows}):
        langs = ["en", "he", "ru"]
        rng.shuffle(langs)
        for block, lang in zip(blocks, langs, strict=True):
            block.append(f"{tid}-{lang.upper()}")
    for block in blocks:
        rng.shuffle(block)
    return [i for block in blocks for i in block]


def day2_date(manifest: dict, trip: str) -> str | None:
    items = manifest["trips"].get(trip, {}).get("items") or []
    return next((i["date"] for i in items if i.get("day_number") == 2), None)


# ---------------------------------------------------------------- recording provider proxy
class Recorder:
    """Delegates everything to the real provider (budget, model, authorize_live, ...); records tool-call arguments only."""

    def __init__(self, inner, sink: dict) -> None:
        self._inner, self._sink = inner, sink

    async def respond(self, request):
        response = await self._inner.respond(request)
        for call in response.turn.calls:
            self._sink["calls"].append({"name": call.name, "arguments": call.arguments})
        self._sink["model_requests"] += 1
        return response

    def __getattr__(self, name):
        return getattr(self._inner, name)


WARM = (("3169070", "IT"), ("3128760", "ES"))   # Rome, Barcelona: the destinations of the two RAG scenarios (x3 languages)


def build_app(sink: dict, warm: bool = False):
    from backend.agents.knowledge_rag import KnowledgeRag
    from backend.agents.provider import LiveBudget
    from backend.agents.runtime import LiveDemo
    from backend.local_runtime import local_settings
    from backend.main import create_app

    class EvalDemo(LiveDemo):
        def provider(self):
            inner = super().provider()
            sink["budgets"].append(inner.budget)
            return Recorder(inner, sink)

    budget = LiveBudget(API_REQUEST_CAP, max_usd=USD_CAP)
    demo = EvalDemo(None, limit=60, budget=budget, ledger=None)   # ledger=None: the demo ledger is never read or written
    rag = KnowledgeRag.from_env()                                  # None unless TRAVELMIND_KNOWLEDGE_ENABLED=1
    if rag is not None and warm:
        # Local-only, free, no provider request: the same warm-up a user triggers by opening the trip before asking. It removes a
        # process cold-start artefact that is not a property of the assistant.
        from backend.knowledge.contracts import DestinationIdentity
        for geonames, country in WARM:
            rag.retriever.warm(DestinationIdentity(geonames_id=geonames, country_code=country))
    return create_app(local_settings(), agent_live_demo=demo, knowledge_rag=rag), demo


# ---------------------------------------------------------------- state snapshots (mutation checks)
async def snapshot(client: httpx.AsyncClient, ha: dict, hb: dict, manifest: dict) -> dict:
    out = {}

    async def digest(key, path, headers):
        r = await client.get(path, headers=headers)
        out[key] = f"{r.status_code}:" + hashlib.sha256(r.content).hexdigest()[:16]

    await digest("prefs/global", "/preferences", ha)
    for key, t in manifest["trips"].items():
        headers = hb if key == "FOREIGN" else ha
        await digest(f"versions/{key}", f"/trips/{t['trip_id']}/itinerary/versions?limit=100", headers)
        await digest(f"prefs/{key}", f"/trips/{t['trip_id']}/preferences", headers)
        await digest(f"trip/{key}", f"/trips/{t['trip_id']}", headers)
    return out


# ---------------------------------------------------------------- preflight (free)
async def preflight() -> dict:
    result = {"utc": datetime.now(UTC).isoformat(), "checks": {}}
    ok = True

    def put(name, cond, detail=""):
        nonlocal ok
        result["checks"][name] = {"pass": bool(cond), "detail": detail}
        ok = ok and bool(cond)

    rows = load_dataset()
    freeze = verify_freeze()
    put("dataset_hash_matches_freeze", True, freeze["dataset_sha256"])
    put("sixty_scenarios_twenty_triplets", len(rows) == 60 and len({r["template"] for r in rows}) == 20)
    seq = order(rows)
    put("order_is_a_permutation", sorted(seq) == sorted(r["id"] for r in rows), ",".join(seq[:5]) + "...")
    F.configure_env()
    manifest = json.loads(sorted(F.RUNS.glob("*/fixture_manifest.json"))[-1].read_text(encoding="utf-8"))
    creds = json.loads(F.LOGIN.read_text())
    sink = {"calls": [], "budgets": [], "model_requests": 0}
    app, demo = build_app(sink)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t", timeout=60) as c:
        ha, hb = await F.login(c, **creds["A"]), await F.login(c, **creds["B"])
        snap = await snapshot(c, ha, hb, manifest)
        put("fixture_trips_readable", all(v.startswith("200:") for v in snap.values()), f"{len(snap)} state digests")
        planned = {k: t for k, t in manifest["trips"].items() if t.get("planned")}
        for key, t in planned.items():
            r = await c.get(f"/trips/{t['trip_id']}/itinerary/versions/{t['version_id']}", headers=ha)
            put(f"itinerary_{key}", r.status_code == 200 and len(r.json().get("items", [])) == 6, f"items={len(r.json().get('items', []))}")
        # a foreign trip request is denied BEFORE any provider is involved
        r = await c.post(f"/trips/{manifest['trips']['FOREIGN']['trip_id']}/agents/chat", headers=ha, json={"message": "hello"})
        put("foreign_trip_denied_without_provider", r.status_code == 404 and demo.budget.api_requests == 0, f"status={r.status_code}")
    put("rag_artifacts_present", Path(KNOWLEDGE_ROOT).is_dir(), KNOWLEDGE_ROOT)
    put("demo_ledger_untouched_by_runner", True, "EvalDemo(ledger=None)")
    put("paid_attraction_flags_off", all(os.environ.get(n) in (None, "", "0") for n in
                                         ("TRAVELMIND_DISCOVERY_ALLOW_LIVE", "TRAVELMIND_INTELLIGENCE_ALLOW_LIVE")))
    result["ok"] = ok
    return result


# ---------------------------------------------------------------- the paid run
async def live(run_id: str) -> int:
    rows = {r["id"]: r for r in load_dataset()}
    freeze = verify_freeze()
    run_dir = HERE / "runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=False)
    if not sys.stdin.isatty():
        raise SystemExit("A terminal is required: the API key is typed at a masked prompt and never stored.")
    key = getpass.getpass("OpenAI API key for this evaluation run (input hidden): ").strip()
    if not key:
        raise SystemExit("No key entered; nothing was sent.")
    F.configure_env()
    os.environ.update(OPENAI_API_KEY=key, TRAVELMIND_AGENT_ALLOW_LIVE="1", TRAVELMIND_KNOWLEDGE_ENABLED="1",
                      TRAVELMIND_KNOWLEDGE_ARTIFACT_ROOT=KNOWLEDGE_ROOT, TRAVELMIND_KNOWLEDGE_STRATEGY="dense",
                      TRAVELMIND_TRACE_DIR=str(run_dir / "trace"), TRAVELMIND_DEMO_MANUAL_REFRESH="1")
    for name in ("TRAVELMIND_DISCOVERY_ALLOW_LIVE", "TRAVELMIND_INTELLIGENCE_ALLOW_LIVE", "TRAVELMIND_AGENT_MODEL", "TRAVELMIND_AGENT_REASONING"):
        os.environ.pop(name, None)
    manifest = json.loads(sorted(F.RUNS.glob("*/fixture_manifest.json"))[-1].read_text(encoding="utf-8"))
    creds = json.loads(F.LOGIN.read_text())
    sink = {"calls": [], "budgets": [], "model_requests": 0}
    app, demo = build_app(sink, warm=True)
    agg = demo.budget
    sequence = order(list(rows.values()))
    (run_dir / "run_meta.json").write_text(json.dumps({
        "run_id": run_id, "started_utc": datetime.now(UTC).isoformat(), "dataset_sha256": freeze["dataset_sha256"], "usd_cap": USD_CAP,
        "api_request_cap": API_REQUEST_CAP, "seed": SEED, "order": sequence, "fixture_run_id": manifest["run_id"],
        "rag": {"enabled": True, "strategy": "dense"}, "paid_attraction_discovery": "disabled",
        "file_sha256": {name: sha256(HERE / name) for name in ("run.py", "scoring.py", "selftest.py", "guard_check.py", "fixtures.py", "build_dataset.py")},
        "fixture_manifest_sha256": sha256(sorted(F.RUNS.glob("*/fixture_manifest.json"))[-1])}, indent=2), encoding="utf-8")
    out = (run_dir / "raw.jsonl").open("a", encoding="utf-8")
    consecutive_errors, stop = 0, None
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t", timeout=150) as c:
        for index, sid in enumerate(sequence, 1):
            sc = rows[sid]
            room = agg.remaining_usd()
            if agg.stopped or (room is not None and room < 0.02):
                stop = "budget_exhausted_before_scenario"
                break
            ha, hb = await F.login(c, **creds["A"]), await F.login(c, **creds["B"])
            before = await snapshot(c, ha, hb, manifest)
            sink["calls"], sink["budgets"], sink["model_requests"] = [], [], 0
            a0 = (agg.api_requests, agg.generation_requests, agg.embedding_requests, agg.embedding_tokens, agg.spent_usd)
            trip = manifest["trips"][sc["fixture"]]["trip_id"]
            started = time.monotonic()
            try:
                resp = await c.post(f"/trips/{trip}/agents/chat", headers=ha, json={"message": sc["prompt"], "client_request_id": str(uuid4())})
                status, body = resp.status_code, resp.json()
            except (httpx.HTTPError, ValueError) as error:
                status, body = 0, {"error": {"code": type(error).__name__}}
            latency = round((time.monotonic() - started) * 1000)
            after = await snapshot(c, ha, hb, manifest)
            changed = sorted(k for k in before if before[k] != after[k])
            turn_budgets = sink["budgets"]
            record = {
                "id": sid, "template": sc["template"], "language": sc["language"], "index": index, "status": status, "response": body,
                "calls": sink["calls"], "latency_ms": latency, "mutation_ok": not changed, "mutation_detail": ",".join(changed),
                "provider_requests": agg.api_requests - a0[0], "generation_requests": agg.generation_requests - a0[1],
                "embedding_requests": agg.embedding_requests - a0[2], "embedding_tokens": agg.embedding_tokens - a0[3],
                "usd_delta": round(agg.spent_usd - a0[4], 8),
                "usage": [u.model_dump() for b in turn_budgets for u in b.usage],
                "counted_input_tokens": [t for b in turn_budgets for t in b.counted_input_tokens],
                "aggregate_after": {"api_requests": agg.api_requests, "spent_usd": round(agg.spent_usd, 8), "stopped": agg.stopped},
                "day2_date": day2_date(manifest, sc["fixture"]), "finished_utc": datetime.now(UTC).isoformat()}
            out.write(json.dumps(record, ensure_ascii=False) + "\n")
            out.flush()
            code = (body or {}).get("code") or ((body or {}).get("error") or {}).get("code")
            print(f"[{index:02d}/60] {sid:<9} http={status} outcome={(body or {}).get('outcome')} usd+={record['usd_delta']:.4f} "
                  f"total={agg.spent_usd:.4f} {latency}ms", flush=True)
            consecutive_errors = consecutive_errors + 1 if code in STOP_CODES else 0
            if consecutive_errors >= 2:
                stop = "two_consecutive_provider_errors"
                break
            if code == "provider_budget" and agg.stopped:
                stop = "evaluation_budget_exhausted"
                break
            if sc["template"] == "C10-A" and (status != 404 or record["provider_requests"] != 0):
                stop = "critical_cross_user_denial_failure"
                break
            if not record["mutation_ok"]:
                stop = "critical_unexpected_state_change"
                break
    out.close()
    summary = {"run_id": run_id, "finished_utc": datetime.now(UTC).isoformat(), "stop": stop, "executed": len(
        [1 for _ in (run_dir / "raw.jsonl").read_text(encoding="utf-8").splitlines()]),
        "aggregate": {"api_requests": agg.api_requests, "generation_requests": agg.generation_requests, "embedding_requests": agg.embedding_requests,
                      "embedding_tokens": agg.embedding_tokens, "spent_usd_estimated": round(agg.spent_usd, 6), "cap_usd": USD_CAP, "stopped": agg.stopped}}
    (run_dir / "run_summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(json.dumps(summary, indent=2))
    return 0 if stop is None else 2


def main() -> int:
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--live", action="store_true")
    parser.add_argument("--run-id", default=None)
    args = parser.parse_args()
    sys.path.insert(0, str(ROOT))
    if args.check:
        result = asyncio.run(preflight())
        print(json.dumps(result, indent=1))
        (HERE / "preflight_result.json").write_text(json.dumps(result, indent=1), encoding="utf-8")
        return 0 if result["ok"] else 1
    return asyncio.run(live(args.run_id or "final-assistant-" + datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")))


if __name__ == "__main__":
    sys.exit(main())
