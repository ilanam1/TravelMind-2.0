"""Stage 6.13-R3: source policy, structured diagnostics and field-level behavior (offline, deterministic)."""
import asyncio
import json
import sqlite3
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest

from backend.attraction_intelligence import (
    AttractionIntelligence, OpenAIIntelligence, SourceFacts, Target, VerifiedValue, registrable_domain,
)
from backend.discovery_store import DiscoveryOverlay
from backend.planning.operational_data import OpeningHours

ZONE = "Europe/Rome"
OFFICIAL = "https://colosseo.it/en/visit"
TICKETS = "https://ticketing.colosseo.it/en/visit"


SEED = "https://colosseo.it/en/"


def page(name="Colosseum", hours="Daily 08:30 - 19:15"):
    return f"<title>Visit</title><h1>{name}</h1><p>Opening hours</p><p>{hours}</p>"


def claim(value):
    return {"rank": "normal", "mainsnak": {"datavalue": {"value": value}}}


def responses(urls, *, status="completed", incomplete=None, text=None, searches=1, http=200):
    def handler(request):
        if request.url.host == "www.wikidata.org":
            ids = request.url.params["ids"].split("|")
            entity = {"claims": {"P856": [claim("https://colosseo.it/en/")]}}
            return httpx.Response(200, json={"entities": {identifier: entity for identifier in ids}})
        if http != 200:
            return httpx.Response(http, json={"error": "x"})
        leads = {"sources": [{"target": 0, "url": url, "excerpts": []} for url in urls]}
        output = [{"type": "web_search_call", "status": "completed",
                   "action": {"sources": [{"url": url} for url in urls]}}] * searches
        output.append({"type": "message", "content": [{"type": "output_text", "text": text or json.dumps(leads)}]})
        body = {"status": status, "model": "fixture-actual", "usage": {"input_tokens": 100, "output_tokens": 20},
                "output": output}
        if incomplete:
            body["incomplete_details"] = {"reason": incomplete}
        return httpx.Response(200, json=body)
    return handler


def agent(tmp_path, handler, reader):
    provider = OpenAIIntelligence("fixture", "fixture-configured", frozenset(), transport=httpx.MockTransport(handler),
                                  reader=reader, discover=False)
    return AttractionIntelligence(DiscoveryOverlay(tmp_path / "overlay.sqlite"), provider), provider


def target():
    return Target(uuid4(), "Colosseum", 41.89, 12.49, "Q10285")


def diagnostics(agent_):
    with sqlite3.connect(agent_.overlay.path) as db:
        return [(outcome, json.loads(record)) for outcome, record in db.execute(
            "SELECT outcome, record FROM diagnostic ORDER BY id")]


def run(agent_, item):
    return asyncio.run(agent_.refresh((item,), "Rome", ZONE))


def test_registrable_domain_is_conservative():
    assert registrable_domain("ticketing.colosseo.it") == "colosseo.it"
    assert registrable_domain("www.museum.co.uk") == "museum.co.uk"
    assert registrable_domain("official.blogspot.com") is None and registrable_domain("1.2.3.4") is None
    assert registrable_domain("localhost") is None


def test_official_site_and_subdomain_are_verified_and_partial_fields_are_independent(tmp_path):
    visited = []

    async def read(_client, url):
        visited.append(url)
        return page()

    item = target()
    ai, _ = agent(tmp_path, responses([OFFICIAL, TICKETS]), read)
    assert run(ai, item) == "available"
    assert visited == [OFFICIAL, TICKETS]
    details = ai.details(item.identity)
    assert details.fields["opening_hours"].status == "verified"
    assert details.fields["official_website"].status == "verified"
    # No price, accessibility, booking or restriction evidence: unknown, never inferred.
    assert [details.fields[name].status for name in ("price", "accessibility", "booking", "restrictions")] == ["unknown"] * 4
    outcome, record = diagnostics(ai)[-1]
    assert outcome == "partial_verified_result"
    assert record["model_configured"] == "fixture-configured" and record["model_actual"] == "fixture-actual"
    assert record["input_tokens"] == 100 and record["completed_searches"] == 1 and record["http_status"] == 200
    assert "opening_hours" in record["fields_found"] and record["correlation_id"] and record["elapsed_ms"] >= 0
    assert "fixture" not in json.dumps(record).replace("fixture-configured", "").replace("fixture-actual", "")  # no key


@pytest.mark.parametrize("url", [
    "https://colosseo.it.evil.example/visit", "https://evil-colosseo.it/visit", "https://colosseo.blogspot.com/x",
    "https://attacker.example/colosseo.it", "http://colosseo.it/en",
])
def test_unrelated_or_lookalike_sources_are_rejected_without_fetching(tmp_path, url):
    async def read(_client, _url):
        raise AssertionError("an unverified host must never be fetched")

    item = target()
    ai, _ = agent(tmp_path, responses([url]), read)
    assert run(ai, item) == "unavailable"
    outcome, record = diagnostics(ai)[-1]
    assert outcome == "source_rejected" and record["rejections"]
    assert ai.details(item.identity).reason == "source_rejected"


def test_blocked_source_does_not_hide_an_accessible_official_alternative(tmp_path):
    async def read(_client, url):
        if url == OFFICIAL:
            raise httpx.HTTPStatusError("blocked", request=httpx.Request("GET", url),
                                        response=httpx.Response(403, request=httpx.Request("GET", url)))
        return page()

    item = target()
    ai, _ = agent(tmp_path, responses([OFFICIAL, TICKETS]), read)
    assert run(ai, item) == "available"
    record = diagnostics(ai)[-1][1]
    assert {fetch["outcome"] for fetch in record["fetches"]} == {"blocked", "facts"}
    assert ai.details(item.identity).fields["opening_hours"].sources[0].source_url == TICKETS


def test_all_sources_blocked_is_reported_as_blocked_not_generic(tmp_path):
    async def read(_client, url):
        raise httpx.HTTPStatusError("blocked", request=httpx.Request("GET", url),
                                    response=httpx.Response(403, request=httpx.Request("GET", url)))

    item = target()
    ai, _ = agent(tmp_path, responses([OFFICIAL]), read)
    assert run(ai, item) == "source_inaccessible"
    assert diagnostics(ai)[-1][0] == "source_blocked"


def test_identity_mismatch_and_no_facts_are_distinguished(tmp_path):
    async def other(_client, _url):
        return page(name="Some Other Place")

    async def bare(_client, _url):
        return page(hours="Visit us")

    for name, urls, reader, expected in (("a", [OFFICIAL], other, "identity_mismatch"),
                                         ("b", [TICKETS], bare, "no_verified_facts")):
        (tmp_path / name).mkdir()
        item = target()
        ai, _ = agent(tmp_path / name, responses(urls), reader)
        assert run(ai, item) == "unavailable"
        assert diagnostics(ai)[-1][0] == expected


@pytest.mark.parametrize("handler_args, expected", [
    ({"http": 500}, "provider_failed"),
    ({"status": "incomplete", "incomplete": "max_output_tokens"}, "response_incomplete"),
    ({"searches": 2}, "response_incomplete"),
    ({"text": "not json"}, "parse_failed"),
    ({"urls": []}, "no_usable_sources"),
])
def test_provider_failures_have_structured_causes(tmp_path, handler_args, expected):
    async def read(_client, _url):
        raise AssertionError("no source should be read")

    urls = handler_args.pop("urls", [OFFICIAL])
    item = target()
    ai, _ = agent(tmp_path, responses(urls, **handler_args), read)
    assert run(ai, item) == "unavailable"
    outcome, record = diagnostics(ai)[-1]
    assert outcome == expected
    assert ai.details(item.identity).reason == expected
    if expected == "provider_failed":
        assert record["http_status"] == 500


def test_exhausted_daily_budget_never_invokes_the_provider(tmp_path):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(500)

    async def read(_client, _url):
        return page()

    item = target()
    ai, _ = agent(tmp_path, handler, read)
    now = int(datetime.now(UTC).timestamp())
    assert all(ai.overlay.take_attempt("intelligence", now, 4) for _ in range(4))
    assert run(ai, item) == "limit_reached"
    assert not [call for call in calls if call.url.host == "api.openai.com"]  # free reads may run; nothing is billed
    assert diagnostics(ai)[-1][0] == "budget_exhausted"
    assert ai.details(item.identity).reason == "budget_exhausted"


def test_failed_refresh_preserves_previous_verified_facts(tmp_path):
    item = target()
    now = datetime.now(UTC)
    ai, _ = agent(tmp_path, responses([OFFICIAL], http=500), None)
    hours = SourceFacts(field="opening_hours", source_url=OFFICIAL, retrieved_at=now, refresh_after=now + timedelta(days=2),
                        values=(VerifiedValue(value=OpeningHours(timezone=ZONE, closed_weekdays={1}), evidence="Prior"),))
    ai.overlay.store_operational([(str(item.identity), "opening_hours", OFFICIAL, int(now.timestamp()), hours.model_dump_json())])
    assert run(ai, item) == "unavailable"
    details = ai.details(item.identity)
    assert details.fields["opening_hours"].status == "verified" and details.reason == "provider_failed"


def test_disabled_and_missing_credential_reasons(tmp_path, monkeypatch):
    ai = AttractionIntelligence(DiscoveryOverlay(tmp_path / "o.sqlite"), None)
    monkeypatch.delenv("TRAVELMIND_INTELLIGENCE_ALLOW_LIVE", raising=False)
    assert ai.details(uuid4()).reason == "disabled"
    monkeypatch.setenv("TRAVELMIND_INTELLIGENCE_ALLOW_LIVE", "1")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    assert ai.details(uuid4()).reason == "missing_credential"
