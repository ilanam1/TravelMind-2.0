import logging
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal
from uuid import UUID

from pydantic import BaseModel

from .provider import CONVERSATIONAL_CHAT_API_REQUESTS, LiveBudget, bounded_openai_provider

DEMO_CHAT_LIMIT = 7  # default; the assistant's demo allowance per trip and server process
DEMO_CHAT_CEILING = 40


def demo_chat_limit(env: dict | None = None) -> int:
    """`TRAVELMIND_AGENT_DEMO_TURNS` (1-40) sets the demo allowance; anything invalid keeps the conservative default."""
    raw = (os.environ if env is None else env).get("TRAVELMIND_AGENT_DEMO_TURNS", "")
    return int(raw) if raw.isdecimal() and 1 <= int(raw) <= DEMO_CHAT_CEILING else DEMO_CHAT_LIMIT


DEMO_TURN_USD = 0.05  # default spending allowance per demo turn (the heaviest recorded turn cost about USD 0.015)
MAX_DEMO_USD = 5.0


def demo_spend_cap(limit: int, env: dict | None = None) -> float:
    """`TRAVELMIND_AGENT_MAX_USD` (0 < x <= 5) caps the demo's spending; the default is 0.05 per allowed turn."""
    raw = (os.environ if env is None else env).get("TRAVELMIND_AGENT_MAX_USD", "")
    try:
        value = float(raw)
    except ValueError:
        return round(limit * DEMO_TURN_USD, 4)
    return value if 0 < value <= MAX_DEMO_USD and value == value else round(limit * DEMO_TURN_USD, 4)


class AgentAvailability(BaseModel):
    status: Literal["disabled", "live_demo", "available", "provider_unavailable"]
    remaining_chat_turns: int | None = None
    # Conservative estimate (worst case reserved before each request, replaced by actual usage afterwards).
    estimated_spend_usd: float | None = None
    spend_cap_usd: float | None = None
    # Full-demo mode only (Stage 6.25): the allowance is per server session (any owned trip), and attraction discovery /
    # visitor intelligence spending is reported separately from the assistant's.
    scope: Literal["trip", "session"] | None = None
    attraction_spend_usd: float | None = None
    attraction_spend_cap_usd: float | None = None


@dataclass
class LiveDemo:
    # None = full local demo: any trip the AUTHENTICATED caller owns (ownership is still verified by the trip lookup in the router
    # before availability or claim is consulted). A UUID keeps the historical single-trip evaluation behaviour.
    trip_id: UUID | None
    submitted: int = 0
    limit: int = field(default_factory=demo_chat_limit)
    budget: LiveBudget = field(default=None)  # type: ignore[assignment]
    # Full-demo extras: a persisted assistant ledger (survives restarts on the same UTC day) and a read-only probe of the attraction
    # usage ledger. Both are optional so the historical mode is unchanged.
    ledger: object | None = None
    attraction_usage: Callable[[], dict] | None = None

    def __post_init__(self) -> None:
        if self.budget is None:
            self.budget = LiveBudget(self.limit * CONVERSATIONAL_CHAT_API_REQUESTS, max_usd=demo_spend_cap(self.limit))

    @classmethod
    def full(cls, limits, ledger, attraction_usage: Callable[[], dict] | None = None) -> "LiveDemo":
        """Local full-application demo: any owned trip, `limits.turns` turns, money binding. Carries over today's recorded spend."""
        spent, remaining, turns_used = ledger.allowance(limits)
        spent = spent if spent != float("inf") else 0.0
        budget = LiveBudget(limits.turns * CONVERSATIONAL_CHAT_API_REQUESTS, max_usd=round(spent + remaining, 6), spent_usd=spent)
        budget.stopped = remaining <= 0
        return cls(None, submitted=min(turns_used, limits.turns), limit=limits.turns, budget=budget, ledger=ledger,
                   attraction_usage=attraction_usage)

    def persist(self) -> None:
        """Record the assistant's estimated spend (call after every turn; counters only)."""
        if self.ledger is None:
            return
        try:
            self.ledger.record(spent_usd=self.budget.spent_usd, turns=self.submitted, api_requests=self.budget.api_requests,
                               embedding_requests=self.budget.embedding_requests)
        except OSError:
            logging.getLogger(__name__).warning("demo_ledger_write_failed")  # the in-process budget still applies

    def availability(self, trip_id: UUID) -> AgentAvailability:
        if self.trip_id is not None and trip_id != self.trip_id:
            return AgentAvailability(status="disabled")
        remaining = max(0, self.limit - self.submitted)
        spend = {"estimated_spend_usd": round(self.budget.spent_usd, 4), "spend_cap_usd": self.budget.max_usd}
        if self.trip_id is None:
            spend["scope"] = "session"
            if self.attraction_usage is not None:
                usage = self.attraction_usage()
                spend |= {"attraction_spend_usd": usage.get("day_usd"), "attraction_spend_cap_usd": usage.get("day_cap_usd")}
        room = self.budget.remaining_usd()  # the money limit binds: an exhausted budget is reported, not 'accepted then refused'
        ready = (remaining and not self.budget.stopped and self.budget.api_requests < self.budget.max_api_requests
                 and (room is None or room > 0)
                 and os.environ.get("TRAVELMIND_AGENT_ALLOW_LIVE") == "1" and bool(os.environ.get("OPENAI_API_KEY")))
        return AgentAvailability(status="live_demo" if ready else "provider_unavailable", remaining_chat_turns=remaining, **spend)

    def claim(self, trip_id: UUID) -> bool:
        # This process serves one worker. Check and decrement before any await.
        if self.availability(trip_id).status != "live_demo":
            return False
        self.submitted += 1
        return True

    def provider(self):
        return bounded_openai_provider(authorize_live=True, aggregate_budget=self.budget)
