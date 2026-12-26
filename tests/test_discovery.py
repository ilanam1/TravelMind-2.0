import asyncio
import json

import httpx
import pytest

from backend.catalog_identity import SelectionError, TrustedPOICatalog
from backend.db import DuckDBQueryService
from backend.discovery import DiscoveryAgent
from backend.discovery_provider import DiscoveryUnavailable, OpenAIWebDiscovery, SearchHit
from backend.discovery_store import DiscoveryOverlay, VerifiedPlace, public_https_url
from backend.models import TripDestination
from backend.planning.models import PlanningRequest
from backend.planning.service import PlanningService
from backend.planning.evaluation_fixtures import days_for, trip_for
from backend.pois import POISearchService
from backend.recommendation_api import RecommendationRequest, generate_recommendations
from backend.recommendations.catalog import RecommendationCatalog
from backend.recommendations.near_duplicates import alias_duplicate, near_duplicate, recommendation_labels
from backend.recommendations.preferences import resolve_preferences
from backend.recommendations.ranking import Constraints
from test_recommendation_api import write_recommendation_pois
from test_trips import PARIS_FR, TRIP_ID
from dataclasses import replace
from uuid import UUID


DESTINATION = TripDestination.model_validate(PARIS_FR)
SOURCE = "https://tourism.example.test/highlights"
EXTERNAL = "ext:wd:Q900002"
QUOTE = "The Synthetic Garden is one of our most visited attractions."


def pair(identifier, name, latitude, category="nature", **overrides):
    return (
        SearchHit(wikidata_id=identifier, name=name, category=category, source_url=SOURCE,
                  relevance="Destination highlights in the fixture.", popularity_quote=overrides.pop("quote", None)),
        VerifiedPlace(wikidata_id=identifier, name=name, country_code="FR", category=category,
                      latitude=latitude, longitude=2.35, **overrides),
    )


class FixtureProvider:
    def __init__(self, hits):
        self.hits = hits
        self.calls = []

    async def discover(self, destination, interests):
        self.calls.append((destination.geonameid, interests))
        if isinstance(self.hits, Exception):
            raise self.hits
        return self.hits


@pytest.fixture
def hybrid(fixture_settings, tmp_path):
    dataset = tmp_path / "catalog.parquet"
    ids = write_recommendation_pois(dataset)
    settings = replace(fixture_settings, pois_path=dataset, poi_registry_path=tmp_path / "registry.duckdb")
    overlay = DiscoveryOverlay(tmp_path / "overlay.sqlite3")
    db = DuckDBQueryService()
    identities = TrustedPOICatalog(db, dataset, overlay)
    return settings, overlay, identities, POISearchService(db, dataset), ids


def test_hybrid_identity_fallback_ranking_and_optimizer_eligibility(hybrid):
    settings, overlay, identities, search, ids = hybrid
    external = pair("Q900002", "Synthetic Garden", 48.87, quote=QUOTE)
    provider = FixtureProvider([
        pair("Q900001", "Fixture Cafe", 48.851, "food_drink"),
        external, external,
        pair("Q900003", "Too far", 1.0),
        pair("Q900004", "Conflicting Category Cafe", 49.0),
    ])
    agent = DiscoveryAgent(provider, overlay, search, identities)
    assert asyncio.run(agent.refresh(DESTINATION, ("nature (4/5)",))).validated_count == 2
    assert asyncio.run(agent.refresh(DESTINATION, ("nature (4/5)",))).status == "reused"
    assert provider.calls == [(DESTINATION.geonameid, ("nature (4/5)",))]
    reopened = DiscoveryOverlay(overlay.path)
    assert {row.catalog_id for row in reopened.offers(DESTINATION.geonameid)} == {ids[0], EXTERNAL}
    assert identities.lookup(EXTERNAL, destination_id=DESTINATION.geonameid).key.record_id == "Q900002"
    with pytest.raises(SelectionError):
        identities.lookup(EXTERNAL, destination_id="0002")
    with pytest.raises(SelectionError):
        identities.lookup("ext:wd:Q800003", destination_id=DESTINATION.geonameid)
    planner = PlanningService(settings, overlay=reopened)
    catalog = RecommendationCatalog(DuckDBQueryService(), settings.pois_path, overlay=reopened)
    # Verified local highlights outside the nearest-candidate pool must still be fetched, within the radius.
    extras = catalog.discovery_candidates(reopened.offers(DESTINATION.geonameid), DESTINATION.latitude,
                                          DESTINATION.longitude, Constraints(radius_km=5), set())
    assert {candidate.poi_id for candidate in extras} == {ids[0], EXTERNAL}
    request = RecommendationRequest(geonameid=DESTINATION.geonameid, radius_km=5, limit=5)
    result = generate_recommendations(planner.destinations, catalog, 10, UUID(TRIP_ID), request,
                                      resolve_preferences(), resolved=DESTINATION)
    assert result.results[0].poi_id == EXTERNAL
    assert result.discovery_evidence[EXTERNAL].popularity_quote == QUOTE
    result = generate_recommendations(planner.destinations, catalog, 10, UUID(TRIP_ID), request,
                                      resolve_preferences(trip_preferences={"food": 5}), resolved=DESTINATION)
    assert result.results[0].poi_id == ids[0]
    body = PlanningRequest(geonameid=DESTINATION.geonameid, days=days_for(1), mode="selected_visits",
                           mandatory_poi_ids=(EXTERNAL,), candidate_limit=1)
    plan = planner.prepare(trip_for(body.days).model_copy(update={"destination": DESTINATION}), body, resolve_preferences())
    assert [candidate.poi_id for candidate in plan.candidates] == [EXTERNAL]
    features = catalog.feedback_features(identities.lookup(EXTERNAL, destination_id=DESTINATION.geonameid))
    assert any(feature.interest.value == "nature" for feature in features.features)
    failure = DiscoveryAgent(FixtureProvider(DiscoveryUnavailable()), reopened, search, identities)
    assert asyncio.run(failure.refresh(DESTINATION, ())).status == "unavailable"
    assert len(reopened.offers(DESTINATION.geonameid)) == 2
    assert asyncio.run(DiscoveryAgent(None, reopened, search, identities).refresh(DESTINATION, ())).status == "disabled"


def test_ambiguous_match_and_provider_timeout_leave_local_candidates_available(hybrid, monkeypatch):
    _, overlay, identities, search, _ = hybrid
    nearby = search.named_matches(48.851, 2.35, .15, "Fixture Cafe", "FR", 10)
    monkeypatch.setattr(search, "named_matches", lambda *_: nearby * 2)
    agent = DiscoveryAgent(FixtureProvider([pair("Q900001", "Fixture Cafe", 48.851, "food_drink")]),
                           overlay, search, identities)
    assert asyncio.run(agent.refresh(DESTINATION, ())).validated_count == 0
    assert overlay.offers(DESTINATION.geonameid) == []
    timed_out = DiscoveryAgent(FixtureProvider(TimeoutError()), overlay, search, identities)
    assert asyncio.run(timed_out.refresh(DESTINATION, ("nature (5/5)",))).status == "unavailable"
    assert overlay.offers(DESTINATION.geonameid) == []


def test_context_coalesces_across_agents_and_preserves_daily_budget(hybrid):
    _, overlay, identities, search, _ = hybrid

    async def scenario():
        started, release = asyncio.Event(), asyncio.Event()

        class DelayedProvider(FixtureProvider):
            async def discover(self, destination, interests):
                started.set()
                await release.wait()
                return await super().discover(destination, interests)

        provider = DelayedProvider([])
        first = DiscoveryAgent(provider, overlay, search, identities)
        second = DiscoveryAgent(provider, DiscoveryOverlay(overlay.path), search, identities)
        operation = asyncio.create_task(first.refresh(DESTINATION, ()))
        await started.wait()
        assert (await second.refresh(DESTINATION, ())).status == "busy"
        release.set()
        assert (await operation).status == "available"
        assert (await second.refresh(DESTINATION, ())).status == "reused"
        for interest in ("nature", "food", "shopping"):
            assert (await second.refresh(DESTINATION, (interest,))).status == "available"
        assert (await first.refresh(DESTINATION, ("nightlife",))).status == "limit_reached"
        assert len(provider.calls) == 4

    asyncio.run(scenario())


def claim(value):
    return {"rank": "normal", "mainsnak": {"datavalue": {"value": value}}}


def test_source_urls_reject_local_addresses_and_ambiguous_authorities():
    for url in ("https://127.0.0.1/a", "https://0x7f.0.0.1", "https://service.local/",
                "https://user@example.test/", "https://tourism.example.test\\@other.example.test"):
        with pytest.raises(ValueError):
            public_https_url(url)
    assert public_https_url(SOURCE) == SOURCE


def test_suggestion_deduplication_does_not_merge_distinct_locations_or_categories():
    original = [("Notre-Dame de Paris", "sightseeing", 48.853, 2.350)]
    assert near_duplicate(("Notre Dame Cathedral", "sightseeing", 48.8531, 2.3501), original, "Paris")
    assert not near_duplicate(("Notre Dame Cathedral", "sightseeing", 48.854, 2.350), original, "Paris")
    assert not near_duplicate(("Notre Dame Cathedral", "shopping", 48.853, 2.350), original, "Paris")
    assert not near_duplicate(("Notre Dame Museum", "sightseeing", 48.853, 2.350), original, "Paris")


def test_multilingual_aliases_keep_distinct_ids_and_separate_branches():
    aliases, tag, english = recommendation_labels("ตลาดตัวอย่าง", {"name_en": "Example Market", "wikidata": "Q123"})
    left = ("ตลาดตัวอย่าง", "shopping", 13.75, 100.49)
    right = ("Example Market", "shopping", 13.7501, 100.4901)
    assert english == "Example Market"
    assert alias_duplicate(left, aliases, tag, right, {"example market"}, None)
    assert not alias_duplicate(left, aliases, tag, right, {"example market"}, "Q456")
    assert not alias_duplicate(left, aliases, tag, ("Example Market", "shopping", 13.755, 100.49),
                               {"example market"}, "Q123")
    assert not near_duplicate(("ก่า", "shopping", 13.75, 100.49), [("ก้า", "shopping", 13.75, 100.49)])


def test_wikidata_search_alternative_corrects_an_exact_unique_label(monkeypatch):
    monkeypatch.setenv("TRAVELMIND_WIKIMEDIA_CONTACT", "https://example.test/project")
    lead, _ = pair("Q900001", "Synthetic Garden", 48.87)

    def respond(request):
        assert request.headers["User-Agent"] == "TravelMind/2.0 (https://example.test/project)"
        assert "authorization" not in request.headers
        if request.url.params["action"] == "wbsearchentities":
            return httpx.Response(200, json={"search": [{"id": "Q900002", "label": lead.name}]})
        identifier = request.url.params["ids"]
        if identifier == "Q900001":
            return httpx.Response(200, json={"entities": {identifier: {"labels": {"en": {"value": "A different object"}}}}})
        if identifier == "Q900002":
            return httpx.Response(200, json={"entities": {identifier: {
                "labels": {"en": {"value": lead.name}}, "claims": {"P17": [claim({"id": "Q142"})],
                "P625": [claim({"latitude": 48.87, "longitude": 2.35, "globe": "http://www.wikidata.org/entity/Q2"})]},
            }}})
        return httpx.Response(200, json={"entities": {"Q142": {"claims": {"P297": [claim("FR")]}}}})

    provider = OpenAIWebDiscovery(key="", model="fixture", transport=httpx.MockTransport(respond))

    async def check():
        async with provider.client() as client:
            found, = await provider.verify_hits(client, DESTINATION, [lead])
            assert found[0].wikidata_id == found[1].wikidata_id == "Q900002"

    asyncio.run(check())


def test_provider_checks_citations_coordinates_country_and_literal_popularity_quote():
    hit, _ = pair("Q900002", "Synthetic Garden", 48.87, quote=QUOTE)
    other = hit.model_copy(update={"wikidata_id": "Q900003", "name": "Wrong Country"})
    malformed = hit.model_copy(update={"wikidata_id": "Q900004", "name": "Bad Coordinates"})
    uncited = hit.model_copy(update={"wikidata_id": "Q900005", "source_url": "https://uncited.example.test"})
    calls = []

    def intercept(request):
        host = request.url.host
        calls.append(host)
        if host == "api.openai.com":
            assert request.headers["authorization"] == "Bearer synthetic-fixture"
            body = json.loads(request.content)
            assert body["tools"] == [{"type": "web_search"}] and body["max_tool_calls"] == 1
            assert set(json.loads(body["input"])) == {"city", "country", "geonames", "interests"}
            return httpx.Response(200, json={"output": [
                {"type": "web_search_call", "action": {"sources": [{"url": SOURCE}]}},
                {"type": "message", "content": [{"type": "output_text", "text": json.dumps({
                    "attractions": [record.model_dump() for record in (hit, other, malformed, uncited)],
                })}]},
            ]})
        assert "authorization" not in request.headers
        if host == "tourism.example.test":
            return httpx.Response(200, text=f"<p>{QUOTE}</p>")
        assert host == "www.wikidata.org"
        if request.url.params["props"] == "claims":
            return httpx.Response(200, json={"entities": {
                "Q142": {"claims": {"P297": [claim("FR")]}},
                "Q30": {"claims": {"P297": [claim("US")]}},
            }})
        assert "Q900005" not in request.url.params["ids"]
        entities = {}
        for record, latitude, country in ((hit, 48.87, "Q142"), (other, 48.87, "Q30"), (malformed, 987, "Q142")):
            entities[record.wikidata_id] = {
                "labels": {"en": {"value": record.name}}, "claims": {
                    "P17": [claim({"id": country})],
                    "P625": [claim({"latitude": latitude, "longitude": 2.35,
                                    "globe": "http://www.wikidata.org/entity/Q2"})],
                },
            }
        return httpx.Response(200, json={"entities": entities})

    provider = OpenAIWebDiscovery(key="synthetic-fixture", model="fixture",
                                   official_hosts=frozenset({"tourism.example.test"}),
                                   transport=httpx.MockTransport(intercept))
    result, = asyncio.run(provider.discover(DESTINATION, ("nature (4/5)",)))
    validated, place = result
    assert place.catalog_id == EXTERNAL and validated.popularity_quote == QUOTE
    assert calls == ["api.openai.com", "www.wikidata.org", "www.wikidata.org", "tourism.example.test"]
