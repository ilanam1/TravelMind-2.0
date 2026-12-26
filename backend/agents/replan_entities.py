import asyncio
from collections.abc import Iterable
from uuid import UUID

from ..catalog_identity import AcceptedCatalogPOI, SelectionError
from ..models import TripDestination
from ..planning.api import PlanningAPI
from ..planning.persistence import PlanSnapshot, VersionItem, stale
from ..poi_registry import canonical_anchor
from ..pois import POISearchService, normalized_poi_name
from ..supabase import SupabaseSession
from .replan_categories import CategoryRule
from .replan_contracts import POIChoice, ReplanResult, ResolvedPOI

CHOICE_LIMIT = 8


class ReplanRejected(Exception):
    def __init__(self, status, reason, choices: tuple[POIChoice, ...] = ()):
        self.result = ReplanResult(status=status, reason=reason, choices=choices)
        super().__init__(reason)


class ReplanEntities:
    def __init__(self, planning: PlanningAPI, pois: POISearchService, session: SupabaseSession,
                 snapshot: PlanSnapshot, items: list[VersionItem], identities: dict[str, UUID],
                 destination: TripDestination | None = None, suggest=None):
        self.planning, self.pois, self.session = planning, pois, session
        # Stage 6.26: async callable (CategoryRule) -> ranked candidate names; None when category requests are not available.
        self.suggest = suggest
        self.snapshot, self.identities = snapshot, identities
        self.destination = destination
        slots = {(item.day.trip_date, item.position): item.poi.name for item in items}
        self.saved = [(visit.poi_id, day.date, slots[day.date, visit.order])
                      for day in snapshot.proposal.schedules for visit in day.visits]
        self.names = {item.poi_id: item.name for item in snapshot.proposal.selected}
        self.categories = {item.poi_id: item.category for item in snapshot.proposal.selected}

    async def _catalog_identities(self, ids: Iterable[str]) -> list[tuple[AcceptedCatalogPOI, UUID]]:
        try:
            records = await asyncio.to_thread(
                lambda: [
                    self.planning.planner.identity_catalog.lookup(key, destination_id=self.destination.geonameid)
                    if self.destination and key.startswith("ext:") else self.planning.planner.identity_catalog.lookup(key)
                    for key in dict.fromkeys(ids)
                ],
            )
        except SelectionError as error:
            raise ReplanRejected("planning_unavailable", "identity_unavailable") from error
        keys = [{"poi_id": record.catalog_id, "anchor_id": str(canonical_anchor(record.key)),
                 "source_name": record.key.namespace, "source_record_id": record.key.record_id} for record in records]
        state = await self.planning.persistence.state(self.session.user.id, self.snapshot.proposal.trip_id, keys)
        by_id = {row.poi_id: row for row in state.identities}
        if (len(state.identities) != len(keys) or {row.poi_id: str(row.anchor_id) for row in state.identities} !=
                {key["poi_id"]: key["anchor_id"] for key in keys} or any(
                    row.source_effective_id is not None and (row.source_effective_id != row.effective_id
                                                             or row.source_version != 1)
                    for row in state.identities
                )):
            raise ReplanRejected("planning_unavailable", "identity_unavailable")
        return [(record, by_id[record.catalog_id].effective_id) for record in records]

    async def existing(self, name: str) -> ResolvedPOI:
        query = normalized_poi_name(name)
        exact, partial = {}, {}
        for catalog_id, day, saved_name in self.saved:
            label = self.names[catalog_id]
            names = {normalized_poi_name(label), normalized_poi_name(saved_name)}
            row = (catalog_id, POIChoice(name=label, date=day))
            if query and query in names:
                exact.setdefault(self.identities[catalog_id], row)
            elif query and any(query in value for value in names):
                partial.setdefault(self.identities[catalog_id], row)
        matches = exact or partial
        if not matches:
            raise ReplanRejected("planning_unavailable", "poi_not_found")
        if len(matches) > 1:
            raise ReplanRejected("clarification_required", "ambiguous_poi",
                                 tuple(choice for _, choice in list(matches.values())[:CHOICE_LIMIT]))
        identity, (catalog_id, choice) = next(iter(matches.items()))
        (_, current), = await self._catalog_identities([catalog_id])
        if identity != current:
            raise stale()
        return ResolvedPOI(catalog_id=catalog_id, canonical_poi_id=identity, name=choice.name)

    async def existing_by_category(self, rule: CategoryRule, on_date=None) -> ResolvedPOI:
        """One saved visit of a category ("one shopping centre"), preferring optional visits in itinerary order.

        A mandatory visit is chosen only to be refused: when every matching visit is mandatory the request fails with the
        mandatory_poi reason and names them, exactly like a named removal."""
        matches = [(catalog_id, day, label) for catalog_id, day, label in self.saved
                   if (on_date is None or day == on_date) and rule.accepts(self.names[catalog_id], self.categories.get(catalog_id))]
        if not matches:
            raise ReplanRejected("planning_unavailable", "poi_not_found")
        request, proposal = self.snapshot.request, self.snapshot.proposal
        mandatory = {self.identities[proposal.mandatory_aliases[key]] for key in request.mandatory_poi_ids}
        optional = [row for row in matches if self.identities[row[0]] not in mandatory]
        if not optional:
            raise ReplanRejected("invalid_change", "mandatory_poi",
                                 tuple(POIChoice(name=self.names[row[0]], date=row[1]) for row in matches[:CHOICE_LIMIT]))
        return await self.existing(self.names[optional[0][0]])

    async def nearby_by_category(self, rule: CategoryRule) -> ResolvedPOI:
        """The best-ranked catalog place of a category near the destination that is not already in the itinerary."""
        if self.suggest is None:
            raise ReplanRejected("clarification_required", "name_replacement")
        planned = set(self.identities.values())
        for name in await self.suggest(rule):
            try:
                found = await self.nearby(name)
            except ReplanRejected as error:
                if error.result.reason in {"ambiguous_poi", "poi_not_found"}:
                    continue
                raise
            if found.canonical_poi_id not in planned:
                return found
        raise ReplanRejected("planning_unavailable", "poi_not_found")

    async def nearby(self, name: str) -> ResolvedPOI:
        request, destination = self.snapshot.request, self.snapshot.proposal.destination
        geo = self.destination or await asyncio.to_thread(self.planning.planner.destinations.lookup, destination.geonameid)
        if geo is None or (geo.geonameid, geo.latitude, geo.longitude, geo.timezone) != (
            destination.geonameid, destination.coordinates.latitude, destination.coordinates.longitude, destination.timezone,
        ):
            raise ReplanRejected("planning_unavailable", "destination_changed")
        records = await asyncio.to_thread(self.pois.named_matches, geo.latitude, geo.longitude, request.radius_km,
                                          name, geo.country_code, CHOICE_LIMIT + 1)
        if not records:
            raise ReplanRejected("planning_unavailable", "poi_not_found")
        resolved = await self._catalog_identities(record.poi_id for record in records)
        distances = {record.poi_id: round(record.distance_km, 2) for record in records}
        matches = {}
        for record, identity in resolved:
            matches.setdefault(identity, record)
        if len(matches) > 1 or len(records) > CHOICE_LIMIT:
            raise ReplanRejected("clarification_required", "ambiguous_poi", tuple(
                POIChoice(name=record.name, distance_km=distances[record.catalog_id])
                for record in list(matches.values())[:CHOICE_LIMIT]
            ))
        identity, record = next(iter(matches.items()))
        return ResolvedPOI(catalog_id=record.catalog_id, canonical_poi_id=identity, name=record.name)
