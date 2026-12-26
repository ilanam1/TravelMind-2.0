"""Resolve a named attraction to one physical place near the trip destination.

The catalog often holds several records for the same attraction (different source names, same coordinates). Candidates
are scored against the requested name, clustered with the recommendation near-duplicate rules, boosted by trip context
(itinerary membership) and category, and reported as ambiguous only when distinct places remain equally plausible.
"""

from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Callable, Literal

from ..discovery_store import km_between
from ..models import POI
from ..planning.persistence import read_version_items
from ..pois import POISearchService
from ..supabase import SupabaseError, SupabaseSession
from ..recommendations.near_duplicates import DESCRIPTORS, STOPWORDS, alias_label, names_compatible

ATTRACTION_CATEGORIES = frozenset({"sightseeing", "nature", "activities"})
RADIUS_KM = 12
CANDIDATE_LIMIT = 80
CHOICE_LIMIT = 5
SAME_PLACE_KM = 0.5  # records this close sharing a name or canonical identity are one place (landmark extent)
ITINERARY_MATCH_KM = 0.15
SAME_CORE_KM = 0.1
# Saved-itinerary visits (name, latitude, longitude) of the trip being discussed: a strong signal of which place is meant.
itinerary_hints: ContextVar[tuple[tuple[str, float | None, float | None], ...]] = ContextVar("itinerary_hints", default=())
# Match tiers: exact label, same distinctive words, query words contained in a longer name, similar spelling.
EXACT, SAME_CORE, CONTAINED, SIMILAR = 4, 3, 2, 1


@dataclass(frozen=True)
class Candidate:
    poi: POI
    labels: tuple[str, ...]
    tier: int
    in_itinerary: bool


@dataclass(frozen=True)
class Place:
    members: tuple[Candidate, ...]  # best representative first

    @property
    def best(self) -> Candidate:
        return self.members[0]

    @property
    def key(self) -> tuple[int, int, int, int]:
        best = self.best
        category = (best.poi.category or "").lower()
        # A lodging never competes with a visitable place of the same name; then what the user NAMED comes first (how closely a
        # record's names match the request), then "is a visitable attraction", and only then itinerary context. Context breaks
        # ties between equally good matches; it must never replace the requested place with a different one that merely sits in
        # the itinerary ("Louvre Museum" is not "Le Carrousel du Louvre").
        return (int(category != "accommodation"), max(item.tier for item in self.members), int(category in ATTRACTION_CATEGORIES),
                int(any(item.in_itinerary for item in self.members)))


@dataclass(frozen=True)
class Resolution:
    status: Literal["resolved", "not_found", "ambiguous"]
    places: tuple[Place, ...] = field(default=())

    @property
    def place(self) -> Place:
        return self.places[0]


async def itinerary_visits(session: SupabaseSession, trip) -> tuple[tuple[str, float | None, float | None], ...]:
    """Names and coordinates of the active itinerary; context only, so any read problem simply yields no hints."""
    if trip.active_version is None:
        return ()
    try:
        rows = await read_version_items(session, trip.id, trip.active_version.id, 31)
    except SupabaseError as exc:
        if exc.status == 401:
            raise
        return ()
    return tuple((row.poi.name, row.poi.latitude, row.poi.longitude) for row in rows)


def query_tokens(name: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """(all tokens, distinctive tokens): articles and generic words like museum/cathedral never identify a place."""
    label = alias_label(name)
    every = tuple(dict.fromkeys(label.split()))
    core = tuple(token for token in every if token not in STOPWORDS and token not in DESCRIPTORS)
    return every, core or tuple(token for token in every if token not in STOPWORDS) or every


def _core(label: str) -> frozenset[str]:
    tokens = [token for token in label.split() if token not in STOPWORDS and token not in DESCRIPTORS]
    return frozenset(tokens or label.split())


def _tier(query: str, core: frozenset[str], labels: tuple[str, ...], fuzzy: bool) -> int:
    if query in labels:
        return EXACT
    if any(_core(label) == core for label in labels):
        return SAME_CORE
    return SIMILAR if fuzzy else CONTAINED


def _same_place(first: Candidate, second: Candidate, identity: Callable[[POI], str | None] | None) -> bool:
    meters = km_between(first.poi.latitude, first.poi.longitude, second.poi.latitude, second.poi.longitude)
    if meters > SAME_PLACE_KM:
        return False
    if identity is not None and (one := identity(first.poi)) is not None and one == identity(second.poi):
        return True
    if (first.poi.category or "").lower() != (second.poi.category or "").lower():
        return False
    if set(first.labels) & set(second.labels):
        return True
    # The same distinctive words with only the generic word translated (museum / musée) within a building's extent.
    if meters <= SAME_CORE_KM and {_core(a) for a in first.labels} & {_core(b) for b in second.labels}:
        return True
    return any(names_compatible(a, b, meters) for a in first.labels for b in second.labels)


def resolve_attraction(pois: POISearchService, latitude: float, longitude: float, country_code: str | None, name: str,
                       *, identity: Callable[[POI], str | None] | None = None) -> Resolution:
    if identity is not None:
        memo: dict[str, str | None] = {}
        lookup = identity
        identity = lambda poi: memo.setdefault(poi.poi_id, lookup(poi)) if poi.poi_id not in memo else memo[poi.poi_id]  # noqa: E731
    query = alias_label(name)
    every, core_tokens = query_tokens(name)
    if not query:
        return Resolution("not_found")
    rows = pois.entity_candidates(latitude, longitude, RADIUS_KM, core_tokens, country_code, CANDIDATE_LIMIT)
    fuzzy = not rows
    if fuzzy and len(query) >= 4:
        rows = pois.entity_candidates(latitude, longitude, RADIUS_KM, (), country_code, CANDIDATE_LIMIT,
                                      fuzzy_query=query)
    core = frozenset(core_tokens)
    visits = itinerary_hints.get()

    def planned(row: dict) -> bool:
        for visit, visit_latitude, visit_longitude in visits:
            if visit_latitude is None or visit_longitude is None:
                continue
            meters = km_between(row["latitude"], row["longitude"], visit_latitude, visit_longitude)
            if meters <= ITINERARY_MATCH_KM and any(alias_label(visit) == label or names_compatible(visit, label, meters)
                                               for label in row["labels"]):
                return True
        return False

    candidates = [Candidate(poi=POI.model_validate({key: value for key, value in row.items() if key != "labels"}),
                            labels=tuple(dict.fromkeys(row["labels"])), tier=_tier(query, core, tuple(row["labels"]), fuzzy),
                            in_itinerary=planned(row)) for row in rows]
    if not candidates:
        return Resolution("not_found")
    # Cluster records of one physical place (single linkage over compatible neighbours).
    groups: list[list[Candidate]] = []
    for candidate in sorted(candidates, key=lambda item: (-item.tier, item.poi.distance_km, item.poi.poi_id)):
        linked = [group for group in groups if any(_same_place(candidate, other, identity) for other in group)]
        merged = [candidate] + [member for group in linked for member in group]
        groups = [group for group in groups if group not in linked] + [merged]
    places = [Place(members=tuple(sorted(group, key=lambda item: (
        -item.tier, -int(item.in_itinerary), abs(len(item.labels[0].split()) - len(every)), item.poi.distance_km,
        item.poi.poi_id)))) for group in groups]
    places.sort(key=lambda place: (place.key, -place.best.poi.distance_km), reverse=True)
    top = [place for place in places if place.key == places[0].key]
    # A place that only mentions the query inside a longer, different name (a hotel on "Louvre street") never competes
    # with one that is named by it: ambiguity requires equally strong evidence.
    if len(top) == 1:
        return Resolution("resolved", (places[0], *places[1:CHOICE_LIMIT]))
    return Resolution("ambiguous", tuple(top[:CHOICE_LIMIT]))
