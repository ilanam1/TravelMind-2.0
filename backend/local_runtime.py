"""Explicit Uvicorn factories for the local graduation application."""

import os
import re
from time import time
from uuid import UUID

from .agents.runtime import LiveDemo
from .config import Settings
from .demo_mode import FULL_DEMO_ENV, MANUAL_REFRESH_ENV, AssistantLedger, load_limits
from .discovery_store import DiscoveryOverlay
from .intelligence_policy import load_policy
from .main import create_app
from .supabase import SupabaseError, local_supabase_origin


def local_settings() -> Settings:
    settings = Settings.from_env()
    try:
        local_supabase_origin(settings.supabase_url)
    except SupabaseError:
        raise RuntimeError("Set TRAVELMIND_SUPABASE_URL to the local Supabase loopback gateway.") from None
    for field, prefix, name in (
        (settings.supabase_publishable_key, "sb_publishable_", "TRAVELMIND_SUPABASE_PUBLISHABLE_KEY"),
        (settings.supabase_server_secret, "sb_secret_", "TRAVELMIND_SUPABASE_SECRET_KEY"),
    ):
        if field is None or not re.fullmatch(prefix + r"[A-Za-z0-9_-]{10,}", field.get_secret_value()):
            raise RuntimeError(f"Set {name} to the matching local Supabase key.")
    if not settings.geonames_path.is_file() or not settings.pois_path.is_file():
        raise RuntimeError("The configured GeoNames and POI Parquet catalog files are required.")
    return settings


def create_local_app():
    return create_app(local_settings())


def create_live_demo_app():
    settings = local_settings()
    if os.environ.get("TRAVELMIND_AGENT_ALLOW_LIVE") != "1" or not os.environ.get("OPENAI_API_KEY"):
        raise RuntimeError("The owner must explicitly enable live demo and supply its backend-only API key.")
    try:
        trip_id = UUID(os.environ.get("TRAVELMIND_DEMO_TRIP_ID", ""))
    except ValueError:
        raise RuntimeError("Set TRAVELMIND_DEMO_TRIP_ID to the dedicated local demonstration trip UUID.") from None
    return create_app(settings, agent_live_demo=LiveDemo(trip_id))


def paid_attraction_flags_on() -> bool:
    return os.environ.get("TRAVELMIND_DISCOVERY_ALLOW_LIVE") == "1" or os.environ.get("TRAVELMIND_INTELLIGENCE_ALLOW_LIVE") == "1"


def create_demo_app():
    """Local full-application DEMO (Stage 6.25). Any trip the authenticated caller owns; money, not a trip id, is the limit.

    Local only (`local_settings` requires the loopback Supabase gateway); authentication, ownership checks and RLS are the normal ones.
    Without the live switch the same app runs with every paid capability off (free functions only). Paid attraction features are
    refused unless their USD limits were set explicitly, so no component can inherit a larger default than the owner chose."""
    settings = local_settings()
    if os.environ.get(FULL_DEMO_ENV) != "1":
        raise RuntimeError("Full demo mode is started only by scripts/start-demo.ps1 (TRAVELMIND_DEMO_FULL=1).")
    os.environ[MANUAL_REFRESH_ENV] = "1"  # opening a page never starts a paid attraction refresh in the demo
    limits = load_limits()
    live = os.environ.get("TRAVELMIND_AGENT_ALLOW_LIVE") == "1" and bool(os.environ.get("OPENAI_API_KEY"))
    if paid_attraction_flags_on():
        for name in ("TRAVELMIND_INTELLIGENCE_DAILY_USD", "TRAVELMIND_INTELLIGENCE_MONTHLY_USD"):
            if not os.environ.get(name):
                raise RuntimeError(f"Paid attraction features need an explicit {name} in demo mode.")
        policy = load_policy()
        if not policy.valid or policy.daily_usd > limits.attraction_daily_usd + 1e-9 or policy.monthly_usd > limits.attraction_monthly_usd + 1e-9:
            raise RuntimeError("The attraction usage policy does not match the demo limits.")
        if not os.environ.get("OPENAI_API_KEY"):
            raise RuntimeError("Paid attraction features need the backend-only API key.")
    if not live:
        return create_app(settings)
    overlay = DiscoveryOverlay(settings.poi_registry_path.with_suffix(".discovery.sqlite3"))

    def attraction_usage() -> dict:
        summary = overlay.usage_summary(int(time()))
        return {**summary, "day_cap_usd": load_policy().daily_usd if paid_attraction_flags_on() else 0.0}

    return create_app(settings, agent_live_demo=LiveDemo.full(limits, AssistantLedger(), attraction_usage))
