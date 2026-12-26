"""Local full-application DEMO mode (Stage 6.25): configuration, spending ledger and a free preflight.

The historical `LiveDemo` allowed the assistant for ONE configured trip and 7 turns, which suits a controlled evaluation but not a
manual acceptance session. Full-demo mode keeps every protection (authenticated owner, RLS, loopback-only Supabase, the same
`LiveBudget` reservation/settlement, the per-turn request limits, the controlled provider retry) and only changes WHICH trips and
HOW MANY turns: any trip the authenticated caller owns, up to a configurable turn allowance, with money as the binding limit.

Two independent, separately bounded budgets (their sum is the combined demo ceiling; nothing shares or double-counts):

* assistant (chat generations + RAG query embeddings): `LiveBudget` in this process, plus a small local ledger file so a backend
  restart on the same UTC day does not hand out a fresh allowance (see `AssistantLedger`);
* attraction discovery and visitor intelligence: the persistent shared usage ledger of the discovery overlay (SQLite, atomic
  reservations, daily and monthly USD limits) configured through `TRAVELMIND_INTELLIGENCE_*` variables.

Nothing here talks to a provider, reads or stores an API key, or queries any billing endpoint.
"""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

FULL_DEMO_ENV = "TRAVELMIND_DEMO_FULL"
MANUAL_REFRESH_ENV = "TRAVELMIND_DEMO_MANUAL_REFRESH"
LEDGER_ENV = "TRAVELMIND_DEMO_LEDGER"
DEFAULT_LEDGER = Path("data") / "diagnostics" / "demo_ledger.json"

# Defaults chosen by the owner (Stage 6.25): USD 0.60 assistant + USD 0.40 attractions = USD 1.00 per demo session.
DEFAULT_ASSISTANT_USD = 0.60
DEFAULT_ATTRACTION_DAILY_USD = 0.40
DEFAULT_ATTRACTION_MONTHLY_USD = 0.80  # two sessions
DEFAULT_CAMPAIGN_USD = 1.20  # assistant spend across all demo days (two sessions), unless the owner changes it
DEFAULT_TURNS = 60
TURN_CEILING = 200
ASSISTANT_USD_CEILING = 5.0


def full_demo_enabled(env: Mapping[str, str] | None = None) -> bool:
    return (os.environ if env is None else env).get(FULL_DEMO_ENV) == "1"


def manual_refresh(env: Mapping[str, str] | None = None) -> bool:
    """True when opening a page must never start a paid attraction refresh (the user presses the button instead)."""
    return (os.environ if env is None else env).get(MANUAL_REFRESH_ENV) == "1"


def _positive(raw: str | None, default: float, ceiling: float) -> float:
    try:
        value = float((raw or "").strip())
    except ValueError:
        return default
    return value if 0 < value <= ceiling and value == value else default


@dataclass(frozen=True)
class DemoLimits:
    assistant_usd: float
    campaign_usd: float
    turns: int
    attraction_daily_usd: float
    attraction_monthly_usd: float

    @property
    def combined_session_usd(self) -> float:
        return round(self.assistant_usd + self.attraction_daily_usd, 4)

    def public(self) -> dict:
        return {"assistant_session_usd": self.assistant_usd, "assistant_campaign_usd": self.campaign_usd, "turn_allowance": self.turns,
                "attraction_daily_usd": self.attraction_daily_usd, "attraction_monthly_usd": self.attraction_monthly_usd,
                "combined_session_usd": self.combined_session_usd}


def load_limits(env: Mapping[str, str] | None = None) -> DemoLimits:
    """Demo limits from the process environment; an invalid value falls back to the conservative default, never to 'unlimited'."""
    env = os.environ if env is None else env
    turns_raw = (env.get("TRAVELMIND_AGENT_DEMO_TURNS") or "").strip()
    turns = int(turns_raw) if turns_raw.isdecimal() and 1 <= int(turns_raw) <= TURN_CEILING else DEFAULT_TURNS
    return DemoLimits(
        assistant_usd=_positive(env.get("TRAVELMIND_AGENT_MAX_USD"), DEFAULT_ASSISTANT_USD, ASSISTANT_USD_CEILING),
        campaign_usd=_positive(env.get("TRAVELMIND_DEMO_CAMPAIGN_USD"), DEFAULT_CAMPAIGN_USD, 50.0),
        turns=turns,
        attraction_daily_usd=_positive(env.get("TRAVELMIND_INTELLIGENCE_DAILY_USD"), DEFAULT_ATTRACTION_DAILY_USD, 200.0),
        attraction_monthly_usd=_positive(env.get("TRAVELMIND_INTELLIGENCE_MONTHLY_USD"), DEFAULT_ATTRACTION_MONTHLY_USD, 4000.0),
    )


def _today(now: datetime | None = None) -> str:
    return (now or datetime.now(UTC)).strftime("%Y-%m-%d")


class AssistantLedger:
    """Small local record of the assistant's estimated spend per UTC day (assistant generations and query embeddings).

    It exists because `LiveBudget` is process-local: without it a backend restart would reset the allowance. It holds only counters
    (no keys, ids, prompts or message text) and is advisory local accounting, not an invoice or a provider balance. Deleting the file is
    the owner's explicit way to reconcile/reset; an unreadable file is treated as fully spent for today (fail closed)."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or Path(os.environ.get(LEDGER_ENV) or DEFAULT_LEDGER)

    def _read(self) -> dict | None:
        if not self.path.is_file():
            return {"version": 1, "days": {}}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        days = data.get("days") if isinstance(data, dict) else None
        if not isinstance(days, dict):
            return None
        clean = {}
        for day, row in days.items():
            if isinstance(day, str) and isinstance(row, dict):
                clean[day] = {key: (row.get(key) if isinstance(row.get(key), (int, float)) and row.get(key) >= 0 else 0)
                              for key in ("spent_usd", "turns", "api_requests", "embedding_requests")}
        return {"version": 1, "days": clean}

    def readable(self) -> bool:
        return self._read() is not None

    def today(self, now: datetime | None = None) -> dict:
        data = self._read()
        if data is None:
            return {"spent_usd": float("inf"), "turns": 0, "api_requests": 0, "embedding_requests": 0, "unreadable": True}
        return data["days"].get(_today(now), {"spent_usd": 0.0, "turns": 0, "api_requests": 0, "embedding_requests": 0})

    def total_spent(self) -> float:
        data = self._read()
        return float("inf") if data is None else sum(row["spent_usd"] for row in data["days"].values())

    def record(self, *, spent_usd: float, turns: int, api_requests: int, embedding_requests: int, now: datetime | None = None) -> None:
        data = self._read() or {"version": 1, "days": {}}
        data["days"][_today(now)] = {"spent_usd": round(spent_usd, 6), "turns": turns, "api_requests": api_requests,
                                     "embedding_requests": embedding_requests}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle, name = tempfile.mkstemp(dir=self.path.parent, prefix=".demo_ledger_", suffix=".tmp")
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as stream:
                json.dump(data, stream, indent=2, sort_keys=True)
            os.replace(name, self.path)
        except BaseException:
            Path(name).unlink(missing_ok=True)
            raise

    def allowance(self, limits: DemoLimits, now: datetime | None = None) -> tuple[float, float, int]:
        """(already spent today, remaining assistant USD, turns already used today) under the day AND campaign caps."""
        today = self.today(now)
        spent = today["spent_usd"]
        remaining = min(limits.assistant_usd - spent, limits.campaign_usd - self.total_spent())
        return spent, max(0.0, remaining), int(today["turns"])
