"""Lightweight, privacy-preserving trace of every assistant turn (Stage 6.22, B2).

One JSON line per turn is appended to `agent_traces.jsonl` in the directory named by `TRAVELMIND_TRACE_DIR` (nothing is written
when the variable is unset, so tests and ordinary runs create no files). A record contains identifiers, counts, durations,
tool names and statuses, token counts, an ESTIMATED cost and retry events. It never contains the user's message, the answer,
prompts, model reasoning, tool payloads, credentials or the raw user id (only a short hash). Costs are estimates computed from
the token usage the provider reported; they are not invoiced amounts.

Read it with the local report:  python -m backend.agents.tracing [--limit 20] [--failed] [--trace <id-prefix>] [--dir <path>]
Tracing is best effort: any failure is logged and swallowed, and it never changes the answer.
"""

import argparse
import hashlib
import json
import logging
import os
import sys
import threading
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

from .contracts import ExecutionTrace, Usage
from .provider import actual_usd

logger = logging.getLogger(__name__)
TRACE_FILE = "agent_traces.jsonl"
MAX_FILE_BYTES = 2_000_000
SCHEMA = 1
LIMIT_CODES = frozenset({"provider_budget", "execution_budget"})


def user_ref(user_id: UUID | str) -> str:
    """Stable short pseudonym; the raw account id is never written."""
    return hashlib.sha256(f"travelmind-trace:{user_id}".encode()).hexdigest()[:12]


def estimated_usd(model: str | None, usage: list[Usage]) -> float | None:
    """Estimate from reported token usage, or None when the model or usage is unavailable."""
    if not model or not usage:
        return None
    try:
        return round(sum(actual_usd(model, item) for item in usage), 6)
    except Exception:  # noqa: BLE001 - an unknown price table must not break tracing
        return None


def knowledge_trace(trace: ExecutionTrace, answer=None) -> dict | None:
    """Non-sensitive summary of the turn's knowledge retrievals: no query, no reformulation, no passage text, no identifiers."""
    if not trace.knowledge:
        return None
    return {
        "retrievals": [{
            "state": item.state, "strategy": item.strategy, "mode": item.mode, "degraded": item.degraded,
            "degraded_reason": item.degraded_reason, "query_basis": item.query_basis, "reformulation": item.reformulation,
            "embedding": item.embedding, "embedding_requests": item.embedding_requests, "embedding_tokens": item.embedding_tokens,
            "embedding_usd": item.embedding_usd, "embedding_ms": item.embedding_ms, "scope_ms": item.scope_ms,
            "retrieval_ms": item.retrieval_ms, "total_ms": item.total_ms, "scope_chunks": item.scope_chunks,
            "returned": item.returned} for item in trace.knowledge],
        "evidence_status": answer.evidence_status if answer is not None else None,
        "sources": len(answer.sources) if answer is not None else 0,
        "overhead_ms": round(sum(item.total_ms for item in trace.knowledge), 1),
    }


def build_record(*, trace_id: UUID, trip_id: UUID, user_id: UUID, thread_id: str | None, trace: ExecutionTrace,
                 reasoning: str | None, started_at: datetime, outcome: str, code: str | None, action_state: str,
                 language: str, retries: list[dict], provider_requests: int | None, proposal_created: bool,
                 knowledge: dict | None = None, proposal: dict | None = None) -> dict:
    finished = datetime.now(UTC)
    usage = trace.usage
    tools = [{"name": item.name, "status": ("timeout" if item.failure == "execution_timeout" else
                                            "failed" if item.failure else "ok"),
              "duration_ms": item.duration_ms, **({"failure": item.failure} if item.failure else {}),
              **({"result": item.result} if item.result else {})}
             for item in trace.tools]
    return {
        "schema": SCHEMA, "trace_id": str(trace_id), "trip_id": str(trip_id), "thread_id": thread_id,
        "user_ref": user_ref(user_id), "started_at": started_at.isoformat(), "finished_at": finished.isoformat(),
        "duration_ms": trace.duration_ms, "model": trace.model, "reasoning": reasoning, "language": language,
        "model_calls": trace.model_calls, "tool_calls": trace.tool_calls, "tools": tools,
        "provider_requests": provider_requests,
        "usage": {"reported_generations": len(usage), "input_tokens": sum(item.input_tokens for item in usage),
                  "cached_input_tokens": sum(item.cached_input_tokens for item in usage),
                  "output_tokens": sum(item.output_tokens for item in usage)},
        "estimated_usd": estimated_usd(trace.model, usage), "cost_basis": "estimate_from_reported_usage",
        "retry_count": sum(1 for item in retries if item.get("retried")), "retries": retries,
        "outcome": outcome, "code": code, "action_state": action_state, "proposal_created": proposal_created,
        "blocked_by_limit": code in LIMIT_CODES,
        **({"failure_stage": trace.failure_stage} if trace.failure_stage else {}),
        **({"proposal": proposal} if proposal else {}),
        **({"knowledge": knowledge} if knowledge else {}),
    }


class TraceSink:
    def __init__(self, directory: Path, max_bytes: int = MAX_FILE_BYTES) -> None:
        self.path = Path(directory) / TRACE_FILE
        self.max_bytes = max_bytes
        self._lock = threading.Lock()

    def write(self, record: dict) -> None:
        try:
            line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
            with self._lock:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                if self.path.is_file() and self.path.stat().st_size + len(line.encode()) > self.max_bytes:
                    self.path.replace(self.path.with_suffix(".jsonl.1"))  # keep one previous generation
                with self.path.open("a", encoding="utf-8", newline="\n") as handle:
                    handle.write(line)
        except Exception:  # noqa: BLE001 - tracing must never break a conversation
            logger.warning("agent trace not written")


def sink_from_env(env: dict | None = None) -> TraceSink | None:
    directory = (os.environ if env is None else env).get("TRAVELMIND_TRACE_DIR", "").strip()
    return TraceSink(Path(directory)) if directory else None


def read_records(directory: Path) -> list[dict]:
    records: list[dict] = []
    base = Path(directory) / TRACE_FILE
    for path in (base.with_suffix(".jsonl.1"), base):
        if path.is_file():
            for line in path.read_text(encoding="utf-8").splitlines():
                try:
                    value = json.loads(line)
                except ValueError:
                    continue
                if isinstance(value, dict):
                    records.append(value)
    return records


def _row(record: dict) -> str:
    usage = record.get("usage") or {}
    cost = record.get("estimated_usd")
    return (f"{str(record.get('started_at', ''))[:19]}  {str(record.get('trace_id', ''))[:8]}  "
            f"{record.get('outcome', '?'):<13}{str(record.get('code') or '-'):<24}{record.get('duration_ms', 0):>7} ms  "
            f"m{record.get('model_calls', 0)}/t{record.get('tool_calls', 0)}  "
            f"tok {usage.get('input_tokens', 0)}+{usage.get('output_tokens', 0)}(c{usage.get('cached_input_tokens', 0)})  "
            f"{'~$' + format(cost, '.4f') if cost is not None else 'cost n/a':<10} retry {record.get('retry_count', 0)}"
            f"{'  BLOCKED' if record.get('blocked_by_limit') else ''}")


def render(records: list[dict], *, failed: bool = False, trace: str | None = None, limit: int = 20) -> str:
    if trace:
        records = [item for item in records if str(item.get("trace_id", "")).startswith(trace)]
    elif failed:
        records = [item for item in records if item.get("outcome") == "failed" or item.get("blocked_by_limit")]
    records = records[-limit:]
    if not records:
        return "No matching assistant turns."
    lines = [_row(item) for item in records]
    if trace:
        for item in records:
            lines += ["", f"trace {item.get('trace_id')}  model {item.get('model')} reasoning {item.get('reasoning')}  "
                          f"lang {item.get('language')}  action {item.get('action_state')}  "
                          f"proposal {item.get('proposal_created')}  provider requests {item.get('provider_requests')}"]
            lines += [f"  tool {tool.get('name')}: {tool.get('status')} {tool.get('duration_ms')} ms"
                      f"{' (' + tool['failure'] + ')' if tool.get('failure') else ''}"
                      f"{' -> ' + tool['result'] if tool.get('result') else ''}" for tool in item.get("tools", [])]
            if item.get("proposal"):
                plan = item["proposal"]
                lines.append(f"  proposal attempted {plan.get('attempted')} failed {plan.get('failed')} created {plan.get('created')} "
                             f"returned {plan.get('returned')} approval {plan.get('approval')} applied {plan.get('applied')}")
            lines += [f"  retry {entry.get('attempt')}: {entry.get('endpoint')} {entry.get('reason')} "
                      f"{'retried after ' + str(entry.get('delay_ms')) + ' ms' if entry.get('retried') else 'not retried: ' + str(entry.get('not_retried'))}"
                      for entry in item.get("retries", [])]
            lines.append("  cost is an estimate from reported token usage, not an invoiced amount")
    else:
        costs = [item["estimated_usd"] for item in records if item.get("estimated_usd") is not None]
        lines.append(f"\n{len(records)} turn(s); estimated cost ~${sum(costs):.4f} (estimate, not invoiced); "
                     f"failed {sum(item.get('outcome') == 'failed' for item in records)}; "
                     f"retries {sum(item.get('retry_count', 0) for item in records)}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only report of recent TravelMind assistant turns.")
    parser.add_argument("--dir", default=os.environ.get("TRAVELMIND_TRACE_DIR", ""), help="trace directory")
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--failed", action="store_true", help="only failed or limit-blocked turns")
    parser.add_argument("--trace", help="trace id prefix for the detailed view")
    args = parser.parse_args(argv)
    if not args.dir:
        print("Set TRAVELMIND_TRACE_DIR or pass --dir.")
        return 2
    sys.stdout.reconfigure(encoding="utf-8")
    print(render(read_records(Path(args.dir)), failed=args.failed, trace=args.trace, limit=args.limit))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
