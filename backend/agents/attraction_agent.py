"""Assistant access to cached, verified attraction operational facts (Attraction Intelligence service)."""

import asyncio
from datetime import time

from starlette.concurrency import run_in_threadpool

from ..attraction_intelligence import AttractionDetails, AttractionIntelligence, Target
from ..catalog_identity import SelectionError, TrustedPOICatalog
from ..discovery_store import km_between
from ..planning.operational_data import Admission, OpeningHours
from ..poi_registry import POIIdentityRegistry, canonical_anchor
from ..pois import POISearchService
from ..supabase import SupabaseSession
from .attraction_contracts import AttractionArgs, AttractionChoice, AttractionFact, AttractionInfoResult
from .contracts import TripContext
from .entity_resolution import itinerary_hints, itinerary_visits, resolve_attraction
from .personalization import verified_destination

CHOICE_LIMIT = 5
RADIUS_KM = 10
WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def _clock(minute: int) -> str:
    return f"{(minute // 60) % 24:02d}:{minute % 60:02d}"


def _dated_runs(value: OpeningHours) -> list[str]:
    """Dated overrides as readable runs (seasons and one-day closures) instead of a bare count."""
    runs: list[list] = []
    for day in sorted(value.exceptions):
        spans = tuple((row.start, row.end) for row in value.exceptions[day])
        if runs and runs[-1][2] == spans and (day - runs[-1][1]).days == 1:
            runs[-1][1] = day
        else:
            runs.append([day, day, spans])
    text = []
    for first, last, spans in runs[:10]:
        label = f"{first:%d %b}" + (f"-{last:%d %b}" if last != first else "")
        text.append(f"{label} " + (", ".join(f"{_clock(start)}-{_clock(end)}" for start, end in spans) or "closed"))
    if len(runs) > 10:
        text.append(f"{len(runs) - 10} more dated change(s)")
    return text


def _value_text(value) -> str:
    if isinstance(value, OpeningHours):
        if value.closed:
            return "closed"
        parts = [f"{WEEKDAYS[row.weekday - 1]} {_clock(row.start)}-{_clock(row.end)}" for row in value.weekly]
        if value.closed_weekdays:
            parts.append("closed " + ", ".join(WEEKDAYS[day - 1] for day in sorted(value.closed_weekdays)))
        parts.extend(_dated_runs(value))
        return "; ".join(parts) or "no schedule published"
    if isinstance(value, Admission):
        audience = f" ({value.audience})" if value.audience else ""
        return "free" + audience if value.status == "free" else f"{value.amount} {value.currency}{audience}"
    return str(value)[:240]


def facts_from_details(details: AttractionDetails) -> tuple[AttractionFact, ...]:
    facts = []
    for field, info in details.fields.items():
        sources = info.sources[:2]
        text = None
        if info.status in {"verified", "conflicting", "stale"} and sources:
            text = " | ".join(dict.fromkeys(_value_text(row.value) for item in sources for row in item.values))[:600] or None
        facts.append(AttractionFact(
            field=field, status=info.status, summary=text,
            source_urls=tuple(dict.fromkeys(item.source_url for item in sources)),
            retrieved_at=max((item.retrieved_at for item in sources), default=None),
            valid_until=min((item.refresh_after for item in sources if getattr(item, "refresh_after", None) is not None), default=None),
            method="semantic" if any(item.method == "semantic" for item in sources) else None,
            source_kind=("tourism_authority" if any(item.source_kind == "tourism_authority" for item in sources) else
                         "ticketing" if any(item.source_kind == "ticketing" for item in sources) else
                         "operator" if sources else None),
        ))
    return tuple(facts)


class AttractionAgent:
    def __init__(self, pois: POISearchService, catalog: TrustedPOICatalog, registry: POIIdentityRegistry,
                 intelligence: AttractionIntelligence) -> None:
        self.pois, self.catalog, self.registry, self.intelligence = pois, catalog, registry, intelligence

    def _identity(self, row) -> str | None:
        """Canonical registry identity of a catalog record, so records of one accepted identity are one place."""
        try:
            key = self.catalog.lookup(row.poi_id).key
        except SelectionError:
            return None
        anchor = canonical_anchor(key)
        return str(self.registry.effective_id(anchor) or anchor)

    async def details(self, session: SupabaseSession, trip: TripContext, args: AttractionArgs) -> AttractionInfoResult:
        scope = await verified_destination(session, trip)
        if scope is None:
            return AttractionInfoResult(status="ambiguous_destination" if trip.destination_status == "ambiguous"
                                        else "destination_required")
        token = itinerary_hints.set(await itinerary_visits(session, trip))
        try:
            resolution = await asyncio.to_thread(
                resolve_attraction, self.pois, scope.latitude, scope.longitude, scope.country_code, args.name,
                identity=self._identity)
        finally:
            itinerary_hints.reset(token)
        if resolution.status == "not_found":
            return AttractionInfoResult(status="attraction_not_found")
        if resolution.status == "ambiguous":
            return AttractionInfoResult(status="ambiguous_attraction", choices=tuple(
                AttractionChoice(name=place.best.poi.name, distance_km=place.best.poi.distance_km,
                                 category=place.best.poi.category, in_itinerary=place.best.in_itinerary)
                for place in resolution.places))
        poi = None
        for member in resolution.place.members:  # any verified record of the one resolved place identifies it
            row = member.poi
            try:
                candidate = await run_in_threadpool(self.catalog.lookup, row.poi_id, destination_id=scope.geonameid)
            except SelectionError:
                continue
            if (candidate.name, candidate.latitude, candidate.longitude) == (row.name, row.latitude, row.longitude):
                poi = candidate
                break
        if poi is None:
            return AttractionInfoResult(status="source_unverified")
        anchor = canonical_anchor(poi.key)
        identity = await run_in_threadpool(self.registry.effective_id, anchor)
        wikidata = poi.key.record_id if poi.key.namespace == "tm:external:wikidata" else None
        target = Target(identity or anchor, poi.name, poi.latitude, poi.longitude, wikidata)
        enrichment = "not_requested"
        if args.refresh:
            if self.intelligence.provider is None or not scope.timezone:
                enrichment = "disabled" if self.intelligence.provider is None else "unavailable"
            else:
                outcome = await self.intelligence.refresh((target,), scope.name, scope.timezone, user=str(session.user.id))
                enrichment = {"available": "performed", "busy": "busy", "limit_reached": "limit_reached",
                              "source_inaccessible": "source_inaccessible"}.get(outcome, "unavailable")
        details = await run_in_threadpool(self.intelligence.details, target.identity, anchor=anchor)
        if enrichment == "not_requested" and details.status in {"disabled", "provider_unconfigured"}:
            enrichment = "disabled"
        return AttractionInfoResult(status="ok", name=poi.name, enrichment=enrichment, facts=facts_from_details(details),
                                    limit_scope=details.limit_scope if enrichment == "limit_reached" else None)
