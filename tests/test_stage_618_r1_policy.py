"""Stage 6.18-R1: usage policy, persistent atomic ledger, field-aware research and reliability (offline, no paid calls)."""
import asyncio
import sqlite3
import sys
import threading
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import attraction_eval_harness as H  # noqa: E402

from backend.agents.attraction_agent import facts_from_details  # noqa: E402
from backend.attraction_extraction import (  # noqa: E402
    REJECTED, SemClosure, SemHours, SemInterval, SemPage, SemPrice, SemSchedule, choose_pages, normalize_currency,
    page_signals, verify_page, visitor_links,
)
from backend.attraction_intelligence import (  # noqa: E402
    AttractionIntelligence, SourceFacts, VerifiedValue, hours_observations,
)
from backend.discovery_provider import WEB_PRICES  # noqa: E402
from backend.discovery_store import DiscoveryOverlay  # noqa: E402
from backend.intelligence_policy import DEMO, DEVELOPMENT, estimate_usd, load_policy  # noqa: E402
from backend.planning.operational_data import OpeningHours  # noqa: E402

CASES = {case["id"]: case for case in H.load_cases()}
NOW = int(datetime.now(UTC).timestamp())
LIMITS = {"daily_requests": 4, "daily_usd": 0.50, "monthly_requests": 100, "monthly_usd": 5.0,
          "user_daily_requests": 4, "attraction_daily_requests": 4}


def reserve(overlay, *, user=None, identity=None, kind="search", estimate=0.03, limits=None, now=NOW):
    return overlay.reserve_spend("intelligence", now, limits or LIMITS, subject=user, identity=identity, kind=kind,
                                 estimate=estimate)


# ---- Policy profiles -----------------------------------------------------------------------------------------------

def test_default_profile_is_the_conservative_development_policy():
    policy = load_policy({})
    assert policy.profile == "development" and policy.daily_requests == 4 and policy.max_paid_per_refresh == 2


def test_demo_profile_is_not_active_without_the_owner_confirmation():
    policy = load_policy({"TRAVELMIND_INTELLIGENCE_PROFILE": "demo"})
    assert policy.profile == "development" and policy.problem == "demo_not_confirmed" and policy.daily_requests == 4


def test_confirmed_demo_profile_uses_the_graduation_budget_and_accepts_overrides():
    env = {"TRAVELMIND_INTELLIGENCE_PROFILE": "demo", "TRAVELMIND_INTELLIGENCE_DEMO_CONFIRMED": "1"}
    policy = load_policy(env)
    assert (policy.profile, policy.daily_requests, policy.daily_usd) == ("demo", 30, 1.0)
    assert load_policy({**env, "TRAVELMIND_INTELLIGENCE_DAILY_REQUESTS": "12"}).daily_requests == 12


def test_limits_are_bounded_and_never_unlimited():
    env = {"TRAVELMIND_INTELLIGENCE_PROFILE": "demo", "TRAVELMIND_INTELLIGENCE_DEMO_CONFIRMED": "1"}
    assert load_policy({**env, "TRAVELMIND_INTELLIGENCE_DAILY_REQUESTS": "999999"}).daily_requests == 2000
    for bad in ("0", "-5", "nan", "inf", "unlimited", "1e999"):
        policy = load_policy({**env, "TRAVELMIND_INTELLIGENCE_DAILY_USD": bad})
        assert not policy.valid or policy.daily_usd <= 200.0, bad
    assert not load_policy({"TRAVELMIND_INTELLIGENCE_PROFILE": "turbo"}).valid


def test_production_requires_every_limit_to_be_configured():
    env = {"TRAVELMIND_INTELLIGENCE_PROFILE": "production"}
    incomplete = load_policy(env)
    assert not incomplete.valid and incomplete.problem.startswith("production_requires:")
    full = {**env, "TRAVELMIND_INTELLIGENCE_DAILY_REQUESTS": "100", "TRAVELMIND_INTELLIGENCE_DAILY_USD": "5",
            "TRAVELMIND_INTELLIGENCE_MONTHLY_REQUESTS": "2000", "TRAVELMIND_INTELLIGENCE_MONTHLY_USD": "80",
            "TRAVELMIND_INTELLIGENCE_USER_DAILY_REQUESTS": "10", "TRAVELMIND_INTELLIGENCE_ATTRACTION_DAILY_REQUESTS": "3",
            "TRAVELMIND_INTELLIGENCE_DISCOVERY_DAILY_REQUESTS": "8"}
    policy = load_policy(full)
    assert policy.valid and policy.profile == "production" and policy.monthly_usd == 80.0 and policy.user_daily_requests == 10


def test_reserve_estimate_uses_the_configured_model_price_and_a_flat_reserve_for_unknown_models():
    mini = estimate_usd("gpt-5.4-mini", "search", WEB_PRICES)
    nano = estimate_usd("gpt-5.4-nano", "search", WEB_PRICES)
    assert 0 < nano < mini < 0.1 and estimate_usd("unknown-model", "search", WEB_PRICES) == 0.05
    assert estimate_usd("gpt-5.4-mini", "extraction", WEB_PRICES) != mini


def test_invalid_production_configuration_never_creates_a_live_provider(monkeypatch):
    from backend.attraction_intelligence import live_intelligence_provider
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    monkeypatch.setenv("TRAVELMIND_INTELLIGENCE_ALLOW_LIVE", "1")
    monkeypatch.setenv("TRAVELMIND_INTELLIGENCE_PROFILE", "production")
    assert live_intelligence_provider() is None
    monkeypatch.setenv("TRAVELMIND_INTELLIGENCE_PROFILE", "demo")
    monkeypatch.delenv("TRAVELMIND_INTELLIGENCE_DEMO_CONFIRMED", raising=False)
    provider = live_intelligence_provider()
    assert provider is not None and provider.policy.profile == "development" and not provider.full_research


# ---- Persistent, atomic ledger -------------------------------------------------------------------------------------

def test_daily_request_limit_names_the_global_scope(tmp_path):
    overlay = DiscoveryOverlay(tmp_path / "o.sqlite")
    assert all(reserve(overlay)[0] for _ in range(4))
    assert reserve(overlay) == (None, "global_daily_requests")


def test_daily_budget_is_enforced_before_dispatch_with_the_conservative_estimate(tmp_path):
    overlay = DiscoveryOverlay(tmp_path / "o.sqlite")
    limits = {**LIMITS, "daily_usd": 0.10}
    assert reserve(overlay, limits=limits, estimate=0.04)[0] and reserve(overlay, limits=limits, estimate=0.04)[0]
    assert reserve(overlay, limits=limits, estimate=0.04) == (None, "global_daily_budget")


def test_settling_replaces_the_estimate_with_the_reported_cost_and_unknown_cost_stays_reserved(tmp_path):
    overlay = DiscoveryOverlay(tmp_path / "o.sqlite")
    limits = {**LIMITS, "daily_usd": 0.12}
    first, _ = reserve(overlay, limits=limits, estimate=0.05)
    second, _ = reserve(overlay, limits=limits, estimate=0.05)
    assert reserve(overlay, limits=limits, estimate=0.05)[1] == "global_daily_budget"
    overlay.settle_spend(first, 0.002)  # the real cost was far lower: capacity returns
    assert reserve(overlay, limits=limits, estimate=0.05)[0]
    overlay.settle_spend(second, None)  # unknown usage: the conservative reserve stays charged
    assert overlay.usage_summary(NOW)["day_usd"] == pytest.approx(0.002 + 0.05 + 0.05)


def test_monthly_limits_and_user_and_attraction_limits_have_distinct_reasons(tmp_path):
    overlay = DiscoveryOverlay(tmp_path / "o.sqlite")
    monthly = {**LIMITS, "daily_requests": 50, "monthly_requests": 2}
    assert reserve(overlay, limits=monthly)[0] and reserve(overlay, limits=monthly)[0]
    assert reserve(overlay, limits=monthly) == (None, "global_monthly_requests")
    overlay = DiscoveryOverlay(tmp_path / "p.sqlite")
    budget = {**LIMITS, "daily_requests": 50, "monthly_usd": 0.05}
    assert reserve(overlay, limits=budget, estimate=0.04)[0]
    assert reserve(overlay, limits=budget, estimate=0.04) == (None, "global_monthly_budget")
    overlay = DiscoveryOverlay(tmp_path / "q.sqlite")
    per_user = {**LIMITS, "daily_requests": 50, "user_daily_requests": 2, "attraction_daily_requests": 3}
    assert reserve(overlay, user="u1", identity="a", limits=per_user)[0] and reserve(overlay, user="u1", identity="b", limits=per_user)[0]
    assert reserve(overlay, user="u1", identity="c", limits=per_user) == (None, "user_daily_limit")
    assert reserve(overlay, user="u2", identity="a", limits=per_user)[0]  # another account is unaffected
    assert reserve(overlay, user="u3", identity="a", limits=per_user)[0]
    assert reserve(overlay, user="u4", identity="a", limits=per_user) == (None, "attraction_daily_limit")


def test_parallel_reservations_never_exceed_the_remaining_allowance(tmp_path):
    overlay = DiscoveryOverlay(tmp_path / "o.sqlite")
    limits = {**LIMITS, "daily_requests": 5, "daily_usd": 100.0}
    outcomes, barrier = [], threading.Barrier(16)

    def worker():
        barrier.wait()
        outcomes.append(reserve(DiscoveryOverlay(overlay.path), limits=limits)[0])

    threads = [threading.Thread(target=worker) for _ in range(16)]
    [thread.start() for thread in threads]
    [thread.join() for thread in threads]
    assert sum(item is not None for item in outcomes) == 5 and overlay.usage_summary(NOW)["day_requests"] == 5


def test_usage_survives_a_restart_and_resets_on_a_new_utc_day(tmp_path):
    path = tmp_path / "o.sqlite"
    assert all(reserve(DiscoveryOverlay(path))[0] for _ in range(4))
    restarted = DiscoveryOverlay(path)  # a new process reads the same persistent counters
    assert reserve(restarted)[1] == "global_daily_requests"
    assert reserve(restarted, now=NOW + 86_400)[0]


def test_legacy_attempt_counter_and_ledger_share_the_same_daily_allowance(tmp_path):
    overlay = DiscoveryOverlay(tmp_path / "o.sqlite")
    assert all(overlay.take_attempt("intelligence", NOW, 4) for _ in range(3))
    assert reserve(overlay)[0] and reserve(overlay)[1] == "global_daily_requests"


# ---- Field-aware research ------------------------------------------------------------------------------------------

def test_development_stops_after_hours_and_price_demo_keeps_researching_missing_fields(tmp_path):
    case = CASES["grand_palace"]
    _, details, dev, *_ = H.run_new(case, tmp_path / "dev" if (tmp_path / "dev").mkdir() is None else tmp_path)
    (tmp_path / "demo").mkdir()
    _, demo_details, demo, *_ = H.run_new(case, tmp_path / "demo", policy=DEMO)
    assert dev.paid == 1 and demo.paid == 2  # hours and price found; accessibility and booking still searched
    assert details.fields["opening_hours"].status == demo_details.fields["opening_hours"].status == "verified"


def test_fully_covered_attraction_triggers_no_extra_paid_search(tmp_path):
    _, details, run, *_ = H.run_new(CASES["eiffel_tower"], tmp_path, policy=DEMO)
    assert run.paid == 1 and all(details.fields[f].status == "verified" for f in ("opening_hours", "price", "accessibility", "booking"))


def test_one_found_field_does_not_prevent_research_of_other_missing_fields(tmp_path):
    # Hours alone were found: before this stage the search ran only when BOTH hours and price were missing.
    _, details, run, *_ = H.run_new(CASES["centralworld"], tmp_path, policy=DEMO)
    assert details.fields["opening_hours"].status == "verified" and details.fields["price"].status == "unknown"
    searches = [body for body in run.bodies if body.get("tools")]
    assert searches or run.paid == 1  # a search ran, or the only attempt was the extraction that found hours


def test_search_names_only_the_missing_fields_and_local_names(tmp_path):
    case = CASES["grand_palace"]
    agent, target, run = H.build(case, tmp_path, policy=DEMO)
    asyncio.run(agent.refresh((target,), case["city"], case["zone"]))
    search = next(body for body in run.bodies if body.get("tools"))
    request = __import__("json").loads(search["input"])["attractions"][0]
    assert set(request["missing_fields"]) >= {"accessibility", "booking"}
    assert "opening_hours" not in request["missing_fields"] and "price" not in request["missing_fields"]


def test_known_fresh_fields_are_not_researched_again(tmp_path):
    case = CASES["grand_palace"]
    agent, target, run = H.build(case, tmp_path, policy=DEMO)
    asyncio.run(agent.refresh((target,), case["city"], case["zone"]))
    first = run.paid
    with sqlite3.connect(agent.overlay.path) as db:
        db.execute("DELETE FROM refresh_context")  # lift the cooldown; the cached facts stay fresh
        db.execute("DELETE FROM operational_record WHERE field IN ('accessibility','booking')")
    asyncio.run(agent.refresh((target,), case["city"], case["zone"]))
    later = [__import__("json").loads(body["input"]) for body in run.bodies[first:] if body.get("tools")]
    for payload in later:
        assert {"opening_hours", "price"}.isdisjoint(payload["attractions"][0]["missing_fields"])


def test_partial_result_is_not_researched_again_within_a_day(tmp_path):
    case = CASES["grand_palace"]
    agent, target, run = H.build(case, tmp_path, policy=DEMO)
    asyncio.run(agent.refresh((target,), case["city"], case["zone"]))
    paid = run.paid
    assert asyncio.run(agent.refresh((target,), case["city"], case["zone"])) == "available"
    assert run.paid == paid  # served from cache: no paid request, no quota consumed
    with sqlite3.connect(agent.overlay.path) as db:
        deadline = db.execute("SELECT deadline FROM refresh_context").fetchone()[0]
    assert deadline - NOW > 20 * 3600


def test_choose_pages_prefers_pages_covering_missing_fields_over_longer_pages():
    filler = ["Welcome to the museum. " * 30]
    pages = [{"url": "home", "lines": filler * 20}, {"url": "hours", "lines": ["Open daily 9:30-19:30", "Closed 25 December"]},
             {"url": "tickets", "lines": ["Adult ticket € 20,50", "Free for under 18"]}]
    chosen = choose_pages(pages, {"opening_hours", "price"}, 2)
    assert {page["url"] for page in chosen} == {"hours", "tickets"}
    assert choose_pages(pages[:1], {"opening_hours"}, 2) == []  # nothing relevant: no paid request is justified
    assert page_signals(pages[1]["lines"])["opening_hours"] >= 1 and page_signals(pages[2]["lines"])["price"] >= 1


def test_visitor_links_reach_hours_prices_accessibility_and_booking_pages():
    base = "https://museum.example.test/en/"
    links = [("/en/news", "News"), ("/en/visit/hours", "Opening hours"), ("/en/visit/tickets", "Tickets and prices"),
             ("/en/visit/accessibility", "Accessibility"), ("/en/visit/booking", "Book a visit"), ("/en/visit", "Visit"),
             ("/en/shop", "Shop")]
    chosen = visitor_links(links, base, lambda host: host == "museum.example.test", 4,
                           wanted={"opening_hours", "price", "accessibility", "booking"})
    assert {url.rsplit("/", 1)[-1] for url in chosen} == {"hours", "tickets", "accessibility", "booking"}
    assert len(visitor_links(links, base, lambda host: True, 2)) == 2


def test_italian_hours_with_closure_days_and_symbol_currency_are_verified():
    lines = ["Orario", "Tutti i giorni ore 9.30-19.30", "Giorni di chiusura", "1 maggio e 25 dicembre", "Intero non residenti € 20,50"]
    quote = "Giorni di chiusura 1 maggio e 25 dicembre"
    page = SemPage(page=0, about_attraction=True, hours=SemHours(
        schedule=[SemSchedule(days=[1, 2, 3, 4, 5, 6, 7], intervals=[SemInterval(open="09:30", close="19:30")],
                              quote="Tutti i giorni ore 9.30-19.30")], closed_days=None, open_24_hours=None, seasons=[],
        annual_closures=[SemClosure(month=5, day=1, quote=quote), SemClosure(month=12, day=25, quote=quote)]),
        prices=[SemPrice(visitor_label="Intero non residenti", free=False, amount="20,50", currency="€",
                         quote="Intero non residenti € 20,50")], accessibility=None, booking=None, restrictions=[])
    facts = {field: value for field, value, _ in verify_page(page, lines, "Europe/Rome", date(2026, 12, 20))}
    assert facts["opening_hours"].weekly and facts["price"].currency == "EUR" and str(facts["price"].amount) == "20.50"


def test_currency_words_and_symbols_normalise_only_when_unambiguous():
    assert normalize_currency("€") == normalize_currency("Euro") == normalize_currency("eur") == "EUR"
    assert normalize_currency("kr") is None and normalize_currency("") is None and normalize_currency("pesos") is None


def test_unsupported_hours_claims_record_a_rejection_reason_instead_of_failing_silently():
    reasons: list[str] = []
    token = REJECTED.set(reasons)
    try:
        page = SemPage(page=0, about_attraction=True, hours=SemHours(
            schedule=[SemSchedule(days=[1], intervals=[SemInterval(open="09:00", close="18:00")], quote="Monday 9:00-18:00")],
            closed_days=None, open_24_hours=None, seasons=[],
            annual_closures=[SemClosure(month=5, day=1, quote="Hours vary")]), prices=[], accessibility=None,
            booking=None, restrictions=[])
        assert verify_page(page, ["Monday 9:00-18:00", "Hours vary"], "Europe/Rome", date(2026, 12, 20)) == []
    finally:
        REJECTED.reset(token)
    assert "opening_hours:closure_not_supported" in reasons


# ---- Budget behaviour, availability and failure classification -----------------------------------------------------

def exhaust(agent, count=4):
    assert all(agent.overlay.take_attempt("intelligence", NOW, count) for _ in range(count))


def test_exhausted_budget_still_stores_free_verified_facts_and_makes_no_paid_request(tmp_path):
    case = CASES["grand_palace"]
    agent, target, run = H.build(case, tmp_path)
    exhaust(agent)
    assert asyncio.run(agent.refresh((target,), case["city"], case["zone"])) == "limit_reached"
    details = agent.details(target.identity)
    assert run.paid == 0 and details.status == "available" and details.fields["official_website"].status == "verified"
    assert details.fields["opening_hours"].status == "verified"  # deterministic extraction needs no paid request


def test_budget_exhaustion_is_a_short_cooldown_not_a_permanent_negative_entry(tmp_path):
    case = CASES["colosseum"]
    agent, target, run = H.build(case, tmp_path)
    exhaust(agent)
    asyncio.run(agent.refresh((target,), case["city"], case["zone"]))
    with sqlite3.connect(agent.overlay.path) as db:
        deadline = db.execute("SELECT deadline FROM refresh_context").fetchone()[0]
    assert deadline - NOW <= 600
    with sqlite3.connect(agent.overlay.path) as db:
        db.execute("DELETE FROM refresh_context")
        db.execute("DELETE FROM provider_attempt")  # a new day or a raised limit
    assert asyncio.run(agent.refresh((target,), case["city"], case["zone"])) == "available" and run.paid >= 1


def test_details_report_which_limit_stopped_the_refresh(tmp_path):
    case = CASES["colosseum"]
    agent, target, run = H.build(case, tmp_path)
    exhaust(agent)
    asyncio.run(agent.refresh((target,), case["city"], case["zone"]))
    assert agent.details(target.identity, "limit_reached").limit_scope == "global"
    user_policy = DEVELOPMENT.__class__(**{**DEVELOPMENT.__dict__, "user_daily_requests": 1, "daily_requests": 50, "daily_usd": 50.0})
    agent2, target2, _ = H.build(CASES["eiffel_tower"], tmp_path, policy=user_policy)
    agent2.policy = user_policy
    asyncio.run(agent2.refresh((target2,), "Paris", "Europe/Paris", user="u1"))
    second = H.build(CASES["louvre"], tmp_path, policy=user_policy)
    second[0].overlay, second[0].policy = agent2.overlay, user_policy
    assert asyncio.run(second[0].refresh((second[1],), "Paris", "Europe/Paris", user="u1")) == "limit_reached"
    assert second[0].details(second[1].identity, "limit_reached").limit_scope == "user"
    assert asyncio.run(second[0].refresh((second[1],), "Paris", "Europe/Paris", user="u2")) in {"available", "limit_reached"}


def test_website_403_is_a_blocked_source_never_a_usage_limit(tmp_path):
    case = CASES["louvre"]
    result, details, run, agent, target = H.run_new(case, tmp_path, status=403)
    assert result == "source_inaccessible" and details.limit_scope is None and details.reason == "source_blocked"
    assert agent.overlay.usage_summary(NOW)["day_requests"] <= 1


@pytest.mark.parametrize(("status", "kind"), [(401, "auth"), (429, "rate")])
def test_provider_refusals_are_classified_and_keep_free_facts(tmp_path, status, kind):
    case = CASES["grand_palace"]
    result, details, run, agent, target = H.run_new(case, tmp_path, openai_status=status, policy=DEMO)
    assert details.fields["opening_hours"].status == "verified"  # official-site pattern facts survive the provider error
    assert details.limit_scope is None and run.paid == 1  # the refused request stops further paid requests
    with sqlite3.connect(agent.overlay.path) as db:
        record = db.execute("SELECT record FROM diagnostic").fetchone()[0]
    assert f'"provider_refused": "{kind}"' in record


def test_provider_refusal_with_no_free_facts_reports_the_provider_not_a_limit(tmp_path):
    case = CASES["centralworld"]
    result, details, *_ = H.run_new(case, tmp_path, openai_status=429, reader=lambda c, u: "<html><body><h1>Shop</h1></body></html>")
    assert result == "unavailable" and details.reason == "provider_rate_limited" and details.limit_scope is None


def test_reported_usage_settles_the_reservation_and_failed_requests_stay_charged(tmp_path):
    case = CASES["eiffel_tower"]
    _, _, run, agent, _ = H.run_new(case, tmp_path, model="gpt-5.4-mini")
    with sqlite3.connect(agent.overlay.path) as db:
        rows = db.execute("SELECT kind, reserved_usd, actual_usd FROM usage_ledger").fetchall()
    assert rows and all(row[2] is not None and row[2] < row[1] for row in rows)  # settled below the conservative estimate
    failed = H.build(CASES["louvre"], tmp_path / "x" if (tmp_path / "x").mkdir() is None else tmp_path, model="gpt-5.4-mini", openai_status=500)
    asyncio.run(failed[0].refresh((failed[1],), "Paris", "Europe/Paris"))
    with sqlite3.connect(failed[0].overlay.path) as db:
        rows = db.execute("SELECT reserved_usd, actual_usd FROM usage_ledger").fetchall()
    assert rows and all(row[1] is None for row in rows) and failed[0].overlay.usage_summary(NOW)["day_usd"] > 0


def test_concurrent_refresh_of_one_attraction_pays_once_and_the_other_caller_waits(tmp_path):
    case = CASES["grand_palace"]
    agent, target, run = H.build(case, tmp_path, policy=DEMO)

    async def both():
        return await asyncio.gather(agent.refresh((target,), case["city"], case["zone"]),
                                    agent.refresh((target,), case["city"], case["zone"]))

    results = asyncio.run(both())
    assert "busy" in results or results.count("available") == 2
    assert agent.overlay.usage_summary(NOW)["day_requests"] == run.paid <= 2


def test_cache_hit_consumes_no_request_for_a_second_user(tmp_path):
    case = CASES["eiffel_tower"]
    agent, target, run = H.build(case, tmp_path)
    asyncio.run(agent.refresh((target,), case["city"], case["zone"], user="user-1"))
    before = (run.paid, agent.overlay.usage_summary(NOW)["day_requests"])
    assert asyncio.run(agent.refresh((target,), case["city"], case["zone"], user="user-2")) == "available"
    assert (run.paid, agent.overlay.usage_summary(NOW)["day_requests"]) == before


# ---- Sources, secondary information and planning -------------------------------------------------------------------

def fact(field, value, kind, ref="https://site.example.test/p"):
    now = datetime.now(UTC)
    return SourceFacts(field=field, source_url=ref, retrieved_at=now, refresh_after=now + timedelta(days=3), source_kind=kind,
                       values=(VerifiedValue(value=value, evidence="e"),))


def test_only_operator_hours_become_planning_constraints():
    hours = OpeningHours(timezone="Europe/Rome", closed_weekdays={1})
    records = [fact("opening_hours", hours, "operator"), fact("opening_hours", hours, "tourism_authority", "https://t.example.test/"),
               fact("opening_hours", hours, "ticketing", "https://tix.example.test/")]
    assert len(hours_observations(records, "Europe/Rome")) == 1


def test_assistant_facts_expose_the_source_kind_and_never_invent_unknown_values(tmp_path):
    agent = AttractionIntelligence(DiscoveryOverlay(tmp_path / "o.sqlite"), None)
    identity = uuid4()
    hours = OpeningHours(timezone="Europe/Rome", closed_weekdays={1})
    agent.overlay.store_operational([(str(identity), "opening_hours", "https://t.example.test/", NOW,
                                      fact("opening_hours", hours, "tourism_authority", "https://t.example.test/").model_dump_json())])
    facts = {item.field: item for item in facts_from_details(agent.details(identity))}
    assert facts["opening_hours"].source_kind == "tourism_authority" and facts["price"].summary is None and facts["price"].source_kind is None


def test_general_price_beside_a_free_category_is_not_a_conflict(tmp_path):
    result, details, *_ = H.run_new(CASES["colosseum"], tmp_path)
    assert details.fields["price"].status == "verified"


@pytest.mark.parametrize("lead", ["https://tickets.partner-tix.test/palace", "https://www.getyourguide.com/palace"])
def test_ticketing_partner_linked_from_the_official_page_is_used_but_resellers_never(tmp_path, lead):
    case = CASES["grand_palace"]
    partner, reseller = "https://tickets.partner-tix.test/palace", "https://www.getyourguide.com/palace"
    home = H.page_html(case, case["home"]).replace("</body>", f'<a href="{partner}">Buy tickets online</a>'
                                                              f'<a href="{reseller}">Buy tickets</a></body>')
    agent, target, run = H.build(case, tmp_path, reader=lambda c, url: home if url == case["home"] else H.page_html(case, case["visit"]),
                                 policy=DEMO, lead_url=lead)
    asyncio.run(agent.refresh((target,), case["city"], case["zone"]))
    fields = agent.details(target.identity).fields
    kinds = {source.source_url: source.source_kind for field in fields.values() for source in field.sources}
    assert partner in run.fetches and reseller not in run.fetches  # a search lead on a reseller is rejected too
    assert kinds[partner] == "ticketing" and kinds[case["visit"]] == "operator"
    # the ticketing partner never becomes the attraction's website
    assert all(source.source_url != partner for source in fields["official_website"].sources)


def test_ordinary_catalog_features_do_not_depend_on_the_paid_enrichment_budget():
    root = Path(__file__).resolve().parents[1] / "backend"
    for name in ("pois.py", "poi_search.py", "recommendations", "catalog_identity.py"):
        target = root / name
        files = [target] if target.is_file() else sorted(target.rglob("*.py")) if target.exists() else []
        for file in files:
            text = file.read_text(encoding="utf-8")
            assert "intelligence_policy" not in text and "reserve_spend" not in text, file.name


def test_search_is_limited_to_tourism_authorities_when_the_operator_blocks_access(tmp_path):
    result, details, run, agent, target = H.run_new(CASES["louvre"], tmp_path, status=403)
    search = next(body for body in run.bodies if body.get("tools"))
    domains = search["tools"][0]["filters"]["allowed_domains"]
    assert result == "source_inaccessible" and "parisjetaime.com" in domains and len(domains) <= 20
    assert all("louvre" not in domain for domain in domains)


def test_amount_with_a_currency_sign_and_dutch_wording_are_read():
    page = SemPage(page=0, about_attraction=True, hours=None, prices=[SemPrice(
        visitor_label="Volwassenen", free=False, amount="\u20ac25", currency="EUR", quote="Volwassenen \u20ac25")],
        accessibility=None, booking=None, restrictions=[])
    facts = verify_page(page, ["Volwassenen \u20ac25"], "Europe/Amsterdam", date(2026, 12, 20))
    assert facts and str(facts[0][1].amount) == "25"
