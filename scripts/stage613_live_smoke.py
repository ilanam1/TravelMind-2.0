"""Run the fixed Stage 6.13 provider cohort after the owner's budget authorization."""

import argparse
import asyncio
import getpass
import json
import logging
import os
import sys
import warnings
from datetime import UTC, datetime
from pathlib import Path

import httpx

from backend.attraction_intelligence import AttractionIntelligence, OpenAIIntelligence, Target
from backend.catalog_identity import SelectionError, TrustedPOICatalog
from backend.config import Settings
from backend.db import DuckDBQueryService
from backend.destinations import DestinationSearchService
from backend.discovery import DiscoveryAgent
from backend.discovery_provider import OpenAIWebDiscovery, read_public_page
from backend.discovery_store import DiscoveryOverlay, km_between
from backend.poi_registry import canonical_anchor
from backend.pois import POISearchService, normalized_poi_name

MODEL = "gpt-5.4-nano"
MAX_ATTEMPTS = 4
DISCOVERY = (("2988507", ()), ("1609350", ("shopping (5/5)", "food (5/5)")))
ATTRACTIONS = (
    ("2988507", (("Eiffel Tower", 48.85826, 2.29450), ("Louvre Museum", 48.86061, 2.33764),
                 ("Musée d'Orsay", 48.85996, 2.32656))),
    ("1609350", (("Grand Palace", 13.75002, 100.49136),)),
)
OPERATOR_HOSTS = frozenset({"www.toureiffel.paris", "www.louvre.fr", "www.musee-orsay.fr", "www.royalgrandpalace.th"})
TOURISM_HOSTS = frozenset({"parisjetaime.com", "www.tourismthailand.org"})
R1_ATTRACTIONS = {
    "2988507": (("wv:wv_0206824", None, ("https://www.sainte-chapelle.fr/en/visite/informations-pratiques",)),),
    "1609350": (
        ("wv:wv_0019091", None, ("https://www.royalgrandpalace.th/en/visit/practical-information",
                                "https://www.royalgrandpalace.th/en/visit/accessibility")),
        ("wv:wv_0019172", "Q3270302", ()),
    ),
}


class EvidenceTransport(httpx.AsyncBaseTransport):
    def __init__(self, directory: Path):
        self.directory = directory
        self.attempts = 0
        self.search_events = 0
        self.stop_reason = None
        self._network = httpx.AsyncHTTPTransport(retries=0)

    async def handle_async_request(self, request):
        if request.url.host != "api.openai.com":
            return await self._network.handle_async_request(request)
        if self.stop_reason is not None:
            raise RuntimeError(self.stop_reason)
        if self.search_events >= MAX_ATTEMPTS:
            self.stop_reason = "Live smoke stopped before another request because the provider reported four search events."
            raise RuntimeError(self.stop_reason)
        body = json.loads(request.content)
        if (self.attempts >= MAX_ATTEMPTS or request.url.path != "/v1/responses"
                or body.get("model") != MODEL or body.get("max_tool_calls") != 1
                or body.get("max_output_tokens") > 2400 or len(request.content) > 20_000):
            raise RuntimeError("The attempted request exceeds the fixed smoke configuration.")
        self.attempts += 1
        prefix = self.directory / f"response-{self.attempts}"
        prefix.with_suffix(".request.json").write_text(json.dumps(body, ensure_ascii=False, indent=2), encoding="utf-8")
        response = await self._network.handle_async_request(request)
        try:
            data = bytearray()
            async for chunk in response.aiter_bytes(chunk_size=16_384):
                data.extend(chunk)
                if len(data) > 256_000:
                    raise httpx.DecodingError("Smoke response exceeded the bounded payload.", request=request)
            if response.is_error:
                error = json.loads(data).get("error", {}) if data.strip().startswith(b"{") else {}
                prefix.with_suffix(".json").write_text(json.dumps({
                    "http_status": response.status_code, "type": error.get("type"), "code": error.get("code"),
                }), encoding="utf-8")
                if response.status_code in {401, 403, 404, 429}:
                    self.stop_reason = f"Live smoke paused after provider HTTP {response.status_code}."
                    raise RuntimeError(self.stop_reason)
            else:
                prefix.with_suffix(".json").write_bytes(data)
                output = json.loads(data).get("output", [])
                self.search_events += sum(item.get("type") == "web_search_call" for item in output)
            return httpx.Response(response.status_code, content=bytes(data), extensions=response.extensions)
        finally:
            await response.aclose()

    async def aclose(self):
        # The providers create short-lived clients around this run-scoped transport.
        pass

    async def close_run(self):
        await self._network.aclose()


async def run(directory: Path, key: str, *, recovery: bool = False):
    settings = Settings.from_env()
    db = DuckDBQueryService()
    destinations = DestinationSearchService(db, settings.geonames_path)
    overlay = DiscoveryOverlay(directory / "observations.sqlite3")
    catalog = TrustedPOICatalog(db, settings.pois_path, overlay)
    nearby = POISearchService(db, settings.pois_path)
    transport = EvidenceTransport(directory)
    discovery = DiscoveryAgent(OpenAIWebDiscovery(key=key, model=MODEL, official_hosts=TOURISM_HOSTS,
                                                  transport=transport), overlay, nearby, catalog)
    sources = []

    async def read(client, url):
        html = await read_public_page(client, url)
        index = len(sources) + 1
        sources.append(url)
        (directory / f"official-{index}.html").write_text(html, encoding="utf-8")
        return html

    operators = OPERATOR_HOSTS | ({"www.sainte-chapelle.fr"} if recovery else set())
    intelligence = AttractionIntelligence(overlay, OpenAIIntelligence(key, MODEL, operators,
                                                                       reader=read, transport=transport))
    report = {"model": MODEL, "discovery": [], "intelligence": [], "official_urls": sources}
    try:
        for geonameid, interests in DISCOVERY:
            destination = destinations.lookup_for_trip(geonameid)
            result = await discovery.refresh(destination, interests)
            report["discovery"].append({
                "destination": destination.name, "interests": interests, "result": result.model_dump(mode="json"),
                "offers": [offer.model_dump(mode="json") for offer in overlay.offers(geonameid)],
            })
        for geonameid, cohort in ATTRACTIONS:
            destination = destinations.lookup_for_trip(geonameid)
            targets = []
            for poi_id, qid, known_pages in R1_ATTRACTIONS[geonameid] if recovery else ():
                poi = catalog.lookup(poi_id, destination_id=geonameid)
                targets.append(Target(canonical_anchor(poi.key), poi.name, poi.latitude, poi.longitude, qid, known_pages))
            for name, latitude, longitude in () if recovery else cohort:
                local = nearby.named_matches(latitude, longitude, .5, name, destination.country_code, 10)
                identifiers = [row.poi_id for row in local
                               if normalized_poi_name(row.name) == normalized_poi_name(name)]
                if not identifiers:
                    identifiers = [
                        offer.catalog_id for offer in overlay.offers(geonameid)
                        if (place := offer.external_place) and normalized_poi_name(place.name) == normalized_poi_name(name)
                        and km_between(latitude, longitude, place.latitude, place.longitude) <= .5
                    ]
                if len(identifiers) > 1:
                    report["intelligence"].append({"attraction": name, "status": "ambiguous catalog identity"})
                    continue
                for poi_id in identifiers:
                    try:
                        poi = catalog.lookup(poi_id, destination_id=geonameid)
                    except SelectionError:
                        continue
                    targets.append(Target(canonical_anchor(poi.key), name, poi.latitude, poi.longitude,
                                          poi.key.record_id if poi.key.namespace == "tm:external:wikidata" else None))
                    break
                else:
                    report["intelligence"].append({"attraction": name, "status": "catalog identity unavailable"})
            if not targets:
                continue
            status = await intelligence.refresh(tuple(targets), destination.name, destination.timezone)
            for target in targets:
                report["intelligence"].append({
                    "attraction": target.name,
                    "identity": str(target.identity),
                    "details": intelligence.details(target.identity, status).model_dump(mode="json"),
                })
    finally:
        report["attempts"] = transport.attempts
        report["search_events"] = transport.search_events
        report["stop_reason"] = transport.stop_reason
        (directory / "observed.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        await transport.close_run()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true", help="Run the four-request plan after owner approval.")
    parser.add_argument("--prompt-key", action="store_true", help="Read the key with input hidden in a local console.")
    parser.add_argument("--r1", action="store_true", help="Use the approved Stage 6.13-R1 recovery cohort.")
    arguments = parser.parse_args()
    if not arguments.execute:
        parser.print_help()
        return
    if arguments.r1:
        contact = os.environ.get("TRAVELMIND_WIKIMEDIA_CONTACT", "").strip()
        if not contact:
            parser.error("The approved TRAVELMIND_WIKIMEDIA_CONTACT is required for the R1 cohort.")
    key = os.environ.get("OPENAI_API_KEY")
    if not key and arguments.prompt_key and sys.stdin.isatty():
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            key = getpass.getpass("OpenAI API key (input hidden): ").strip()
    if not key:
        parser.error("OPENAI_API_KEY is missing from the server environment.")
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    prefix = "stage613r1-live" if arguments.r1 else "stage613-live"
    directory = Path("frontend_web/.generated") / f"{prefix}-{datetime.now(UTC):%Y%m%d-%H%M%S}"
    directory.mkdir(parents=True, exist_ok=False)
    asyncio.run(run(directory, key, recovery=arguments.r1))
    print(f"Evidence stored at {directory.resolve()}")


if __name__ == "__main__":
    main()
