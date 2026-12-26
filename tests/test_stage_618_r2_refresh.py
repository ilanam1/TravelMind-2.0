"""Stage 6.18-R2: discovery inside the usage policy and ledger; slow refreshes that outlive the client request
(offline, deterministic, no paid calls)."""
import asyncio
import sqlite3
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from backend.attraction_intelligence import (
    LEASE_SECONDS, SPEND, AttractionIntelligence, SourceFacts, VerifiedValue,
)
from backend.attraction_intelligence_api import create_intelligence_router
from backend.catalog_identity import ProviderKey
from backend.discovery import DiscoveryAgent
from backend.discovery_provider import DiscoveryUnavailable, trace_update
from backend.discovery_store import DiscoveryOverlay
from backend.intelligence_policy import _MAXIMUMS, DEMO, DEVELOPMENT, load_policy
from backend.models import TripDestination
from backend.planning.operational_data import Admission, OpeningHours
from test_trips import PARIS_FR

DESTINATION = TripDestination.model_validate(PARIS_FR)
NOW = int(datetime.now(UTC).timestamp())


class Discovering:
    """Discovery provider fixture: counts calls, optionally reports a cost like the real provider does."""
    model = "gpt-5.4-mini"

    def __init__(self, cost=None):
        self.calls, self.cost = 0, cost

    async def discover(self, destination, interests):
        self.calls += 1
        if self.cost is not None:
            trace_update(estimated_usd=self.cost)
        raise DiscoveryUnavailable  # keeps the test independent of the catalog; the attempt is still charged


def agent_for(tmp_path, policy, provider=None):
    provider = provider or Discovering()
    return DiscoveryAgent(provider, DiscoveryOverlay(tmp_path / "overlay.sqlite3"), None, None, policy), provider


def refresh(agent, label, user=None):
    return asyncio.run(agent.refresh(DESTINATION, (label,), user=user))


# ---- Discovery inside the usage policy and the shared ledger -------------------------------------------------------

def test_discovery_limit_comes_from_the_policy_profile_not_a_constant():
    assert DEVELOPMENT.discovery_daily_requests == 4 and DEMO.discovery_daily_requests == 12
    env = {"TRAVELMIND_INTELLIGENCE_PROFILE": "demo", "TRAVELMIND_INTELLIGENCE_DEMO_CONFIRMED": "1"}
    assert load_policy({**env, "TRAVELMIND_INTELLIGENCE_DISCOVERY_DAILY_REQUESTS": "7"}).discovery_daily_requests == 7
    assert load_policy({**env, "TRAVELMIND_INTELLIGENCE_DISCOVERY_DAILY_REQUESTS": "999999"}).discovery_daily_requests == 200
    for bad in ("0", "-1", "nan", "unlimited"):
        assert not load_policy({**env, "TRAVELMIND_INTELLIGENCE_DISCOVERY_DAILY_REQUESTS": bad}).valid


def test_development_keeps_four_sourced_searches_and_reports_the_discovery_scope(tmp_path):
    agent, provider = agent_for(tmp_path, DEVELOPMENT)
    assert [refresh(agent, str(n)).status for n in range(4)] == ["unavailable"] * 4
    result = refresh(agent, "fifth")
    assert (result.status, result.limit_scope) == ("limit_reached", "discovery") and provider.calls == 4
    assert agent.overlay.usage_summary(NOW)["day_requests"] == 4


def test_demo_profile_allows_twelve_and_every_search_is_in_the_shared_ledger(tmp_path):
    agent, provider = agent_for(tmp_path, DEMO)
    assert all(refresh(agent, str(n)).status == "unavailable" for n in range(12))
    assert refresh(agent, "thirteenth").limit_scope == "discovery" and provider.calls == 12
    kinds = sqlite3.connect(agent.overlay.path).execute("SELECT DISTINCT kind FROM usage_ledger").fetchall()
    assert kinds == [("discovery",)]


def test_discovery_and_intelligence_counters_are_separate_but_money_is_shared(tmp_path):
    policy = DEMO.__class__(**{**DEMO.__dict__, "daily_usd": 0.30})
    agent, provider = agent_for(tmp_path, policy)
    overlay = agent.overlay
    limits = {name: getattr(policy, name) for name in (
        "daily_requests", "daily_usd", "monthly_requests", "monthly_usd", "user_daily_requests",
        "attraction_daily_requests")}
    # Intelligence has used its whole request allowance: discovery is not affected by that counter.
    for _ in range(policy.daily_requests):
        reservation, refusal = overlay.reserve_spend("intelligence", NOW, {**limits, "daily_usd": 100}, subject=None,
                                                     identity=None, kind="search", estimate=0.001)
        assert refusal is None
        overlay.settle_spend(reservation, 0.001)
    assert refresh(agent, "a").status == "unavailable" and provider.calls == 1
    # The shared USD budget covers both: reserve most of it with an intelligence request, discovery is refused.
    reservation, _ = overlay.reserve_spend("intelligence", NOW, {**limits, "daily_requests": 99}, subject=None,
                                           identity=None, kind="search", estimate=0.20)
    result = refresh(agent, "b")
    assert (result.status, result.limit_scope) == ("limit_reached", "global") and provider.calls == 1
    overlay.settle_spend(reservation, 0.001)  # the reported cost replaces the reserve: room again
    assert refresh(agent, "c").status == "unavailable" and provider.calls == 2


def test_discovery_cost_is_settled_from_the_reported_usage_and_failures_keep_the_reserve(tmp_path):
    agent, _ = agent_for(tmp_path, DEMO, Discovering(cost=0.0123))
    refresh(agent, "reported")
    other, _ = agent_for(tmp_path, DEMO, Discovering(cost=None))
    refresh(other, "unknown")
    rows = sqlite3.connect(agent.overlay.path).execute(
        "SELECT actual_usd, reserved_usd FROM usage_ledger ORDER BY id").fetchall()
    assert rows[0][0] == pytest.approx(0.0123) and rows[1][0] is None and rows[1][1] > 0.0123


def test_per_user_limit_is_scoped_to_the_user_and_not_reused_for_others(tmp_path):
    policy = DEMO.__class__(**{**DEMO.__dict__, "user_daily_requests": 1})
    agent, provider = agent_for(tmp_path, policy)
    assert refresh(agent, "one", user="alice").status == "unavailable"
    refused = refresh(agent, "two", user="alice")
    assert (refused.status, refused.limit_scope) == ("limit_reached", "user")
    assert refresh(agent, "two", user="bob").status == "unavailable"  # alice's personal limit was not cached for bob
    assert provider.calls == 2


def test_an_invalid_production_policy_disables_discovery_without_a_request(tmp_path):
    policy = load_policy({"TRAVELMIND_INTELLIGENCE_PROFILE": "production"})
    agent, provider = agent_for(tmp_path, policy)
    assert refresh(agent, "x").status == "disabled" and provider.calls == 0


# ---- Slow refresh that outlives the client request -----------------------------------------------------------------

def fact(field, value):
    now = datetime.now(UTC)
    return SourceFacts(field=field, source_url="https://museum.example.test/visit", retrieved_at=now,
                       refresh_after=now + timedelta(days=3), values=(VerifiedValue(value=value, evidence="Page text"),))


class SlowProvider:
    """A metered provider whose paid request stays in flight until the test releases it."""
    model, metered, full_research, policy = "gpt-5.4-mini", True, True, DEMO

    def __init__(self):
        self.gate, self.started, self.calls = asyncio.Event(), asyncio.Event(), 0

    async def find(self, targets, city, zone):
        self.calls += 1
        settle = await SPEND.get()("search")
        self.started.set()
        await self.gate.wait()
        await settle(0.0185)
        rows = (("opening_hours", OpeningHours(timezone=zone, closed_weekdays={1})), ("price", Admission(status="free")),
                ("accessibility", "yes"), ("booking", "recommended"))
        return [(target.identity, fact(field, value)) for target in targets for field, value in rows]


def app_for(agent):
    user = SimpleNamespace(id=uuid4())
    destination = SimpleNamespace(geonameid="1", name="Amsterdam", timezone="Europe/Amsterdam", latitude=52.37, longitude=4.89)

    class Session:
        def __init__(self):
            self.user = user

        async def trip(self, trip_id):
            return SimpleNamespace(destination=destination)

    poi = SimpleNamespace(key=ProviderKey("tm:external:wikidata", "Q190804"), name="Rijksmuseum", latitude=52.36,
                          longitude=4.885, catalog_id="ext:wd:Q190804")
    catalog = SimpleNamespace(lookup=lambda poi_id, destination_id=None: poi)
    registry = SimpleNamespace(effective_id=lambda anchor: None)

    async def authenticated():
        yield Session()

    app = FastAPI()
    app.include_router(create_intelligence_router(agent, catalog, registry, authenticated))
    return app


def test_slow_refresh_is_followed_without_a_second_paid_request_and_data_is_kept(tmp_path):
    overlay = DiscoveryOverlay(tmp_path / "overlay.sqlite3")
    provider = SlowProvider()
    agent = AttractionIntelligence(overlay, provider, DEMO)
    url = f"/trips/{uuid4()}/attraction-intelligence"
    query = {"poi_id": "ext:wd:Q190804"}

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_for(agent)), base_url="http://test") as client:
            first = (await client.get(url, params=query)).json()
            assert first["status"] == "available" and first["refresh_recommended"] and not first["fields"]["price"]["sources"]
            # The refresh starts; the browser gives up waiting (the server keeps working, as uvicorn does).
            running = asyncio.create_task(client.post(url, params=query))
            await asyncio.wait_for(provider.started.wait(), 5)
            # Reads while it runs say so and cost nothing.
            followed = (await client.get(url, params=query)).json()
            assert followed["status"] == "busy"
            # A second click or another tab cannot start another paid refresh.
            duplicate = (await client.post(url, params=query)).json()
            assert duplicate["status"] == "busy" and provider.calls == 1
            provider.gate.set()
            finished = await asyncio.wait_for(running, 5)
            assert finished.json()["status"] == "available"
            # What the lost request produced is there for the next read, and nothing more is bought.
            saved = (await client.get(url, params=query)).json()
            assert saved["status"] == "available" and not saved["refresh_recommended"]
            assert {name: saved["fields"][name]["status"] for name in ("opening_hours", "price", "accessibility", "booking")} \
                == dict.fromkeys(("opening_hours", "price", "accessibility", "booking"), "verified")
            again = (await client.post(url, params=query)).json()
            assert again["status"] == "available" and provider.calls == 1

    asyncio.run(scenario())
    rows = sqlite3.connect(overlay.path).execute("SELECT kind, actual_usd FROM usage_ledger").fetchall()
    assert rows == [("search", pytest.approx(0.0185))]


def test_reading_busy_status_ends_with_the_lease_and_a_crashed_refresh_is_retried(tmp_path):
    overlay = DiscoveryOverlay(tmp_path / "overlay.sqlite3")
    key = "intelligence:v1:" + str(uuid4())
    assert overlay.claim(key, NOW - LEASE_SECONDS - 5, LEASE_SECONDS) == (True, None)
    assert not overlay.in_progress((key,), NOW)  # the lease of a crashed process has expired
    assert overlay.claim(key, NOW, LEASE_SECONDS) == (True, None)
    assert overlay.in_progress((key,), NOW)
    overlay.finish(key, NOW + LEASE_SECONDS, NOW + 60, "available")
    assert not overlay.in_progress((key,), NOW)


def test_server_deadline_is_inside_the_lease_and_inside_the_client_wait():
    for max_paid in range(1, _MAXIMUMS["max_paid_per_refresh"] + 1):
        policy = DEMO.__class__(**{**DEMO.__dict__, "max_paid_per_refresh": max_paid})
        deadline = AttractionIntelligence(DiscoveryOverlay.__new__(DiscoveryOverlay), None, policy).refresh_deadline
        assert deadline + 10 <= LEASE_SECONDS and deadline + 5 <= 60  # React waits 60 s (refreshDeadlineMs)
