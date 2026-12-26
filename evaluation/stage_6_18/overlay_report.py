"""Read-only report of the application's attraction-intelligence overlay (no network, no secrets, no writes).

Shows today's paid-request count and ledger (requests, charged cost), every stored operational record (field, source, method, verifier version,
freshness) and the latest diagnostics, so a manual end-to-end test can tell fresh pipeline results from old records.
"""
import json
import sqlite3
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

OVERLAY = Path(__file__).resolve().parents[2] / "data" / "external" / "poi_identity_registry.discovery.sqlite3"
KEYS = ("outcome", "wikidata_resolved", "wikidata_ids", "seed_pages", "semantic", "semantic_claimed", "semantic_verified",
        "semantic_rejections", "semantic_rejection_samples", "stage_outcome", "rejections", "fetches", "elapsed_ms",
        "input_tokens", "output_tokens", "extract_input_tokens", "extract_output_tokens", "estimated_usd",
        "extract_estimated_usd", "limit_reason", "provider_refused", "http_status")


def iso(value) -> str:
    return datetime.fromtimestamp(int(value), UTC).strftime("%Y-%m-%d %H:%M:%SZ")


def main() -> None:
    if not OVERLAY.is_file():
        print("No overlay file yet.")
        return
    limit = int(sys.argv[1]) if len(sys.argv) > 1 else 6
    db = sqlite3.connect(f"file:{OVERLAY.as_posix()}?mode=ro", uri=True)
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    day = int(time.time()) // 86_400
    if "provider_attempt" in tables:
        for operation, stored_day, attempts in db.execute("SELECT operation, day, attempts FROM provider_attempt"):
            if operation == "intelligence":
                used = attempts if stored_day == day else 0
                print(f"Paid requests counted today (UTC): {used} (limit comes from the active usage profile)")
    if "usage_ledger" in tables:
        month = datetime.now(UTC).strftime("%Y-%m")
        cost = "COALESCE(actual_usd, reserved_usd)"
        d = db.execute(f"SELECT COUNT(*), COALESCE(SUM({cost}),0) FROM usage_ledger WHERE day=?", (day,)).fetchone()
        m = db.execute(f"SELECT COUNT(*), COALESCE(SUM({cost}),0) FROM usage_ledger WHERE month=?", (month,)).fetchone()
        print(f"Ledger today: {d[0]} requests, USD {d[1]:.4f} charged; this month: {m[0]} requests, USD {m[1]:.4f}")
        for kind, reserved, actual, at in db.execute(
                "SELECT kind, reserved_usd, actual_usd, at FROM usage_ledger ORDER BY id DESC LIMIT 6"):
            print(f"  {iso(at)} {kind:10} reserved {reserved:.4f} settled {'unknown (reserve kept)' if actual is None else f'{actual:.4f}'}")
    print("\nStored records (identity, field, method, verifier, retrieved, refresh_after, source):")
    now = time.time()
    for identity, field, source, retrieved, record in db.execute(
            "SELECT identity, field, source, retrieved, record FROM operational_record ORDER BY retrieved DESC"):
        data = json.loads(record)
        refresh = datetime.fromisoformat(data["refresh_after"]).timestamp()
        print(f"  {identity[:8]} {field:16} {data.get('method', 'pattern'):9} v{data.get('verifier', 0)} "
              f"{iso(retrieved)} {'FRESH' if refresh > now else 'STALE'} {source}")
    if "diagnostic" in tables:
        print(f"\nLatest {limit} diagnostics:")
        for at, identity, outcome, record in db.execute(
                "SELECT at, identity, outcome, record FROM diagnostic ORDER BY id DESC LIMIT ?", (limit,)):
            data = json.loads(record)
            print(f"  {iso(at)} {identity[:8]} {outcome}")
            print("    " + json.dumps({key: data[key] for key in KEYS if key in data}, ensure_ascii=False)[:1500])
    db.close()


main()
