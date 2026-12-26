import asyncio
import json
import socket
from datetime import UTC, date, datetime, timedelta
from uuid import uuid4

import httpx
import pytest

from backend.attraction_intelligence import (
    AttractionIntelligence, OpenAIIntelligence, SourceFacts, Target, VerifiedValue, hours_observations,
)
from backend.attraction_sources import extract_facts
from backend.discovery_provider import DiscoveryUnavailable, read_public_page
from backend.discovery_store import DiscoveryOverlay
from backend.planning.operational_data import Admission, OpeningHours, WeeklyInterval, opening_windows

URL = "https://official.example.test/visitor"
ZONE = "Europe/Paris"
TUESDAY = date(2027, 5, 11)


def fixture_page():
    return """
        <title>Visit Fixture Museum</title>
        <script type="application/ld+json">
        {"@type":"Museum","name":"Fixture Museum","openingHoursSpecification":[
          {"dayOfWeek":"Monday","opens":"10:00","closes":"12:00"},
          {"dayOfWeek":"Monday","opens":"14:00","closes":"17:00"},
          {"dayOfWeek":"Tuesday","opens":"00:00","closes":"00:00"},
          {"dayOfWeek":"Tuesday","opens":"10:00","closes":"15:00",
           "validFrom":"2027-05-10","validThrough":"2027-05-16"}
        ],"specialOpeningHoursSpecification":[
          {"opens":"11:00","closes":"13:00","validFrom":"2027-05-11","validThrough":"2027-05-11"},
          {"opens":"00:00","closes":"00:00","validFrom":"2027-05-17","validThrough":"2027-05-17"}
        ],
        "offers":{"price":"15.00","priceCurrency":"EUR"}}
        </script>
        <p>Wheelchair access is available</p>
        <p>Advance booking is recommended</p>
        <p>No large bags permitted</p>
        <p>Free admission for children</p>
    """


def fact(field, value, *, source=URL, days=3):
    now = datetime.now(UTC)
    return SourceFacts(field=field, source_url=source, values=(VerifiedValue(value=value, evidence="Fixture source"),),
                       retrieved_at=now, refresh_after=now + timedelta(days=days))


class FixtureIntelligence:
    def __init__(self, rows):
        self.rows = rows
        self.calls = []

    async def find(self, targets, city, zone):
        self.calls.append((targets, city, zone))
        if isinstance(self.rows, Exception):
            raise self.rows
        return [(target.identity, row) for target in targets for row in self.rows]


def test_extraction_preserves_hours_closures_exceptions_prices_and_sources():
    facts = {field: (value, evidence) for field, value, evidence in extract_facts(
        fixture_page(), URL, "Fixture Museum", ZONE,
        ["Wheelchair access is available", "Advance booking is recommended", "No large bags permitted",
         "Admission is free", "Free admission"],
    )}
    hours = facts["opening_hours"][0]
    assert [(slot.start, slot.end) for slot in opening_windows(hours, date(2027, 5, 10), destination_timezone=ZONE)] == [
        (600, 720), (840, 1020),
    ]
    assert [(slot.start, slot.end) for slot in opening_windows(hours, TUESDAY, destination_timezone=ZONE)] == [(660, 780)]
    assert opening_windows(hours, date(2027, 5, 17), destination_timezone=ZONE) == ()
    assert opening_windows(hours, date(2027, 5, 18), destination_timezone=ZONE) == ()
    assert opening_windows(hours, date(2027, 5, 19), destination_timezone=ZONE) is None
    assert facts["price"][0] == Admission(status="paid", amount="15.00", currency="EUR")
    assert facts["accessibility"] == ("yes", "Wheelchair access is available")
    assert facts["booking"] == ("recommended", "Advance booking is recommended")
    assert facts["restrictions"][0] == "No large bags permitted"
    assert facts["official_website"][0] == "https://official.example.test/"
    assert not extract_facts(fixture_page(), URL, "Another Museum", ZONE, [])


def test_explicit_free_and_unsupported_terms():
    facts = extract_facts("<h1>Fixture Museum</h1><p>Admission is free</p><p>Wheelchairs at ticket desk</p>",
                          URL, "Fixture Museum", ZONE, ["Admission is free", "Wheelchairs at ticket desk"])
    assert facts[0] == ("price", Admission(status="free"), "Admission is free")
    assert {field for field, _, _ in facts} == {"price", "official_website"}


def test_operator_hours_separate_closing_time_from_ticket_sales_and_scope_the_admission():
    html = """<title>Practical Information | The Grand Palace</title>
        <p>500 baht for Foreigners. Includes the temple.</p>
        <p>Free admission <span>for residents</span></p>
        <p>Opening Hours</p><p>Daily 8:30 AM - 4:30 PM</p>
        <p>Price</p><p>Tickets sold until 3:30 PM</p>"""
    facts = {field: value for field, value, _ in extract_facts(
        html, URL, "Grand Palace", "Asia/Bangkok", ["Free admission"],
    )}
    assert facts["price"] == Admission(status="paid", amount=500, currency="THB", audience="International visitors")
    assert [(slot.start, slot.end) for slot in opening_windows(
        facts["opening_hours"], TUESDAY, destination_timezone="Asia/Bangkok",
    )] == [(510, 990)]


def test_operator_seasons_and_scoped_tickets_retain_closures(tmp_path):
    html = """<title>Practical Information | Fixture Chapel</title>
    <h2>Opening times</h2><p>1 April to 30 September: 9am - 7pm</p>
    <p>1 October to 31 March: 9am - 5pm</p><p>Closed on 1 January, 1 May and 25 December.</p>
    <h2>Prices</h2><p>From 12 January 2026, prices will change:</p>
    <p>Neither nationals nor residents of a European Economic Area country</p><p>Individual ticket: €22</p>
    <p>Nationals and regular residents (over 4 months) of a European Economic Area country</p>
    <p>Individual ticket: €16</p>"""
    facts = extract_facts(html, URL, "Fixture Chapel", ZONE, [], local_today=date(2026, 12, 19))
    hours = next(value for field, value, _ in facts if field == "opening_hours")
    assert opening_windows(hours, date(2026, 12, 25), destination_timezone=ZONE) == ()
    assert opening_windows(hours, date(2026, 12, 26), destination_timezone=ZONE)[0].end == 1020
    assert opening_windows(hours, date(2027, 5, 2), destination_timezone=ZONE)[0].end == 1140
    assert opening_windows(hours, date(2028, 5, 2), destination_timezone=ZONE) is None
    prices = [VerifiedValue(value=value, evidence=evidence) for field, value, evidence in facts if field == "price"]
    assert [value.value.amount for value in prices] == [22, 16]
    target = uuid4()
    overlay = DiscoveryOverlay(tmp_path / "operational.sqlite3")
    now = datetime.now(UTC)
    record = SourceFacts(field="price", source_url=URL, retrieved_at=now,
                         refresh_after=now + timedelta(days=3), values=prices)
    overlay.store_operational([(str(target), "price", URL, int(now.timestamp()), record.model_dump_json())])
    assert AttractionIntelligence(overlay, None).details(target).fields["price"].status == "verified"


def test_provider_checks_search_output_and_independent_source(tmp_path):
    target = Target(uuid4(), "Fixture Museum", 48.85, 2.35)
    visits = []

    def transport(request):
        if request.url.host == "www.wikidata.org":  # free identity lookup finds nothing for this fixture
            return httpx.Response(200, json={"search": [], "entities": {}})
        assert request.url.host == "api.openai.com"
        config = json.loads(request.content)
        assert config["max_tool_calls"] == 1 and config["store"] is False
        assert str(target.identity) not in config["input"]
        return httpx.Response(200, json={"usage": {"input_tokens": 50, "output_tokens": 10}, "output": [
            {"type": "web_search_call", "status": "completed", "action": {"sources": [
                {"url": URL}, {"url": "https://private.internal/"},
            ]}},
            {"type": "web_search_call", "status": "searching", "action": {"sources": []}},
            {"type": "message", "content": [{"type": "output_text", "text": json.dumps({"sources": [
                {"target": 0, "url": URL, "excerpts": []},
                {"target": 0, "url": "https://private.internal/", "excerpts": []},
                {"target": 0, "url": URL + "/uncited", "excerpts": []},
            ]})}]},
        ]})

    async def read(_client, url):
        visits.append(url)
        return fixture_page()

    provider = OpenAIIntelligence("fixture", "fixture", frozenset({"official.example.test", "private.internal"}),
                                  transport=httpx.MockTransport(transport), reader=read)
    agent = AttractionIntelligence(DiscoveryOverlay(tmp_path / "intelligence.sqlite"), provider)
    assert asyncio.run(agent.refresh((target,), "Paris", ZONE)) == "available"
    assert visits == [URL]
    details = agent.details(target.identity)
    assert details.fields["opening_hours"].status == "verified"
    assert details.fields["accessibility"].status == "unknown"
    assert details.fields["price"].sources[0].source_url == URL
    assert agent.overlay.offers("2988507") == []


def test_dns_rejects_nonpublic_results_before_fetch(monkeypatch):
    async def scenario():
        async def addresses(*_args, **_kwargs):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))]

        monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", addresses)
        async with httpx.AsyncClient() as client:
            with pytest.raises(DiscoveryUnavailable):
                await read_public_page(client, URL)

    asyncio.run(scenario())


def test_durable_cache_conflicts_and_stale_observations(tmp_path):
    overlay = DiscoveryOverlay(tmp_path / "intelligence.sqlite")
    target = Target(uuid4(), "Fixture Museum", 48.85, 2.35)
    provider = FixtureIntelligence([
        fact("opening_hours", OpeningHours(timezone=ZONE, closed_weekdays={2})),
        fact("opening_hours", OpeningHours(timezone=ZONE, weekly=(WeeklyInterval(weekday=2, start=600, end=720),)),
             source="https://other.example.test"),
        fact("price", Admission(status="free"), days=-1),
    ])
    assert asyncio.run(AttractionIntelligence(overlay, provider).refresh((target,), "Paris", ZONE)) == "available"
    reopened = AttractionIntelligence(DiscoveryOverlay(overlay.path), provider)
    assert asyncio.run(reopened.refresh((target,), "Paris", ZONE)) == "available"
    assert len(provider.calls) == 1
    details = reopened.details(target.identity)
    assert details.fields["opening_hours"].status == "conflicting"
    assert details.fields["price"].status == "stale"
    assert len(hours_observations(reopened.records((target.identity,))[target.identity], ZONE)) == 2


@pytest.mark.parametrize("error", [TimeoutError(), DiscoveryUnavailable(), ValueError()])
def test_failed_refresh_has_durable_cooldown(tmp_path, error):
    overlay = DiscoveryOverlay(tmp_path / "intelligence.sqlite")
    target = Target(uuid4(), "Fixture Museum", 48.85, 2.35)
    provider = FixtureIntelligence(error)
    for _ in range(2):
        agent = AttractionIntelligence(overlay, provider)
        assert asyncio.run(agent.refresh((target,), "Paris", ZONE)) == "unavailable"
        assert agent.details(target.identity).fields["opening_hours"].status == "unknown"
    assert len(provider.calls) == 1
