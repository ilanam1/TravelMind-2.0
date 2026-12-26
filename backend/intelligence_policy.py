"""Runtime usage policy for paid attraction-intelligence requests.

Three profiles share one mechanism (persistent, atomic reservations in the discovery overlay):

* development - the conservative default: 4 paid requests per UTC day, exactly as before this stage.
* demo        - sized for a graduation demonstration; only active after the owner confirms it explicitly.
* production  - every limit must be configured; an incomplete or unlimited configuration disables paid research.

Nothing here enables spending by itself: the provider still needs an API key and TRAVELMIND_INTELLIGENCE_ALLOW_LIVE=1.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass, replace

log = logging.getLogger(__name__)

PROFILES = ("development", "demo", "production")
DEMO_CONFIRMATION_ENV = "TRAVELMIND_INTELLIGENCE_DEMO_CONFIRMED"
# Hard ceilings so a typo in a variable cannot silently remove protection.
CEILINGS = {"daily_requests": 2000, "daily_usd": 200.0, "monthly_requests": 40000, "monthly_usd": 4000.0}
UNKNOWN_COST_RESERVE_USD = 0.05
# Conservative per-request token envelopes used to reserve budget before a request is dispatched.
RESERVE_TOKENS = {"extraction": (14_000, 3_000, 0), "search": (20_000, 2_400, 1), "discovery": (20_000, 2_400, 1)}
SEARCH_CALL_USD = 0.01


@dataclass(frozen=True)
class UsagePolicy:
    profile: str
    daily_requests: int
    daily_usd: float
    monthly_requests: int
    monthly_usd: float
    user_daily_requests: int
    attraction_daily_requests: int
    max_paid_per_refresh: int
    max_concurrent: int
    seed_links: int
    # Attraction Discovery (one web search per destination refresh) has its own daily request counter; its cost
    # still counts against the shared USD, monthly, per-user budget below.
    discovery_daily_requests: int = 4
    valid: bool = True
    problem: str | None = None

    def public(self) -> dict:
        return {key: getattr(self, key) for key in ("profile", "daily_requests", "daily_usd", "monthly_requests",
                                                    "monthly_usd", "user_daily_requests", "attraction_daily_requests",
                                                    "max_paid_per_refresh", "max_concurrent", "discovery_daily_requests", "valid", "problem")}


DEVELOPMENT = UsagePolicy("development", daily_requests=4, daily_usd=0.50, monthly_requests=100, monthly_usd=5.0,
                          user_daily_requests=4, attraction_daily_requests=4, max_paid_per_refresh=2,
                          max_concurrent=1, seed_links=2, discovery_daily_requests=4)
DEMO = UsagePolicy("demo", daily_requests=30, daily_usd=1.00, monthly_requests=300, monthly_usd=10.0,
                   user_daily_requests=20, attraction_daily_requests=6, max_paid_per_refresh=3,
                   max_concurrent=2, seed_links=4, discovery_daily_requests=12)

_NUMBERS = {
    "daily_requests": ("DAILY_REQUESTS", int), "daily_usd": ("DAILY_USD", float),
    "monthly_requests": ("MONTHLY_REQUESTS", int), "monthly_usd": ("MONTHLY_USD", float),
    "user_daily_requests": ("USER_DAILY_REQUESTS", int), "attraction_daily_requests": ("ATTRACTION_DAILY_REQUESTS", int),
    "max_paid_per_refresh": ("MAX_PAID_PER_REFRESH", int), "max_concurrent": ("MAX_CONCURRENT", int),
    "seed_links": ("SEED_LINKS", int), "discovery_daily_requests": ("DISCOVERY_DAILY_REQUESTS", int),
}
_MAXIMUMS = {"max_paid_per_refresh": 4, "max_concurrent": 8, "seed_links": 6,
             "user_daily_requests": 2000, "attraction_daily_requests": 100, "discovery_daily_requests": 200, **CEILINGS}


def _read(env: Mapping[str, str], suffix: str, kind) -> int | float | None:
    raw = (env.get(f"TRAVELMIND_INTELLIGENCE_{suffix}") or "").strip()
    if not raw:
        return None
    try:
        value = kind(raw)
    except ValueError:
        raise ValueError(f"{suffix} is not a number") from None
    if value != value or value <= 0:  # NaN, zero, negative: "unlimited" is never expressed as a number here
        raise ValueError(f"{suffix} must be a positive number")
    return value


def load_policy(env: Mapping[str, str] | None = None) -> UsagePolicy:
    """Resolve the active policy from the environment. Never raises: a bad configuration yields a safe result."""
    env = os.environ if env is None else env
    profile = (env.get("TRAVELMIND_INTELLIGENCE_PROFILE") or "development").strip().lower()
    if profile not in PROFILES:
        return replace(DEVELOPMENT, valid=False, problem="unknown_profile")
    if profile == "demo" and env.get(DEMO_CONFIRMATION_ENV) != "1":
        # The larger demonstration budget is never activated by a profile name alone.
        return replace(DEVELOPMENT, problem="demo_not_confirmed")
    base = {"development": DEVELOPMENT, "demo": DEMO}.get(profile)
    values = {}
    try:
        for field, (suffix, kind) in _NUMBERS.items():
            value = _read(env, suffix, kind)
            if value is not None:
                values[field] = min(value, _MAXIMUMS[field])
    except ValueError as error:
        return replace(DEVELOPMENT, valid=False, problem=f"invalid_configuration:{error}")
    if profile == "production":
        required = ("daily_requests", "daily_usd", "monthly_requests", "monthly_usd", "user_daily_requests",
                    "attraction_daily_requests", "discovery_daily_requests")
        missing = [field for field in required if field not in values]
        if missing:
            return replace(DEVELOPMENT, valid=False, problem="production_requires:" + ",".join(missing))
        base = replace(DEMO, profile="production", max_concurrent=2, seed_links=4)
    return replace(base, **{key: type(getattr(base, key))(value) for key, value in values.items()})


def estimate_usd(model: str, kind: str, prices: Mapping[str, tuple[float, float]]) -> float:
    """Upper-bound cost used to reserve budget before dispatch; unknown models reserve a flat conservative amount."""
    rate = prices.get(model)
    envelope = RESERVE_TOKENS.get(kind)
    if rate is None or envelope is None:
        return UNKNOWN_COST_RESERVE_USD
    tokens_in, tokens_out, calls = envelope
    return round((tokens_in * rate[0] + tokens_out * rate[1]) / 1_000_000 + calls * SEARCH_CALL_USD, 5)


LIMIT_SCOPES = {
    "global_daily_requests": "global", "global_daily_budget": "global", "global_monthly_requests": "global",
    "global_monthly_budget": "global", "user_daily_limit": "user", "attraction_daily_limit": "attraction",
}
