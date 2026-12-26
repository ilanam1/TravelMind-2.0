from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from uuid import UUID

from ..catalog_identity import ProviderKey
from ..models import Trip
from ..recommendations.preferences import resolve_preferences
from .candidates import PlanningCandidate
from .models import Coordinates, LocalDay, MinuteWindow, PlanningIssue, PlanningRequest, VerifiedDestination
from .operational_data import Fact, Observation, OpeningHours, OpeningInterval, WeeklyInterval
from .prepared import prepare_assignments
from .travel_time import TravelCell, TravelMatrix
from .visit_duration import resolve_duration

FIRST = date(2026, 12, 15)
AS_OF = datetime(2026, 12, 8, tzinfo=UTC)
CENTER = Coordinates(latitude=41.89, longitude=12.49)
EAST = Coordinates(latitude=41.89, longitude=12.50)
WEST = Coordinates(latitude=41.89, longitude=12.48)
DESTINATION = VerifiedDestination(geonameid="1", name="Synthetic", coordinates=CENTER, timezone="UTC")
IDS = tuple(f"wv:wv_{n}" for n in range(1, 61))


@dataclass(frozen=True)
class MatrixFixture:
    overrides: dict
    default: int = 5

    def build(self, points, mode):
        def cell(origin, target):
            value = (0 if origin.reference == target.reference else
                     self.overrides.get((origin.reference, target.reference), self.default))
            if isinstance(value, str):
                return TravelCell(status=value)
            return TravelCell(status="available", minutes=value)
        return TravelMatrix(
            point_refs=tuple(point.reference for point in points), mode=mode, provider="synthetic-directed-v1",
            estimated=False, cells=tuple(tuple(cell(origin, target) for target in points) for origin in points),
        )


def trip_for(days):
    return Trip(id=UUID(int=1), user_id=UUID(int=2), title="Synthetic planning evaluation", status="draft",
                start_date=days[0].date, end_date=days[-1].date, travelers_count=1, created_at=AS_OF, updated_at=AS_OF)


def days_for(count, *, start=time(9), end=time(12), max_visits=3, breaks=()):
    return tuple(LocalDay(date=FIRST + timedelta(days=offset), start=start, end=end, max_visits=max_visits, breaks=breaks)
                 for offset in range(count))


def hours(*intervals, reference="synthetic-hours", weekly=None, **kwargs):
    value = OpeningHours(timezone="UTC", weekly=tuple(
        WeeklyInterval(weekday=weekday, start=start, end=end)
        for weekday, start, end in (weekly if weekly is not None else [(2, *slot) for slot in intervals])
    ), **kwargs)
    return Observation(fact=Fact.HOURS, value=value, source_type="other", source_ref="synthetic",
                       observation_ref=reference, scope_key="default", observed_at=AS_OF,
                       verification_status="verified", verified_at=AS_OF, verification_ref="fixture-review")


def candidate(index, *, observations=(), category="sightseeing", similarity=0.5, matched=("history_culture",)):
    return PlanningCandidate(
        poi_id=IDS[index], name=f"Synthetic POI {index + 1}", coordinates=CENTER, category=category,
        catalog_sha256="0" * 64, provider_key=ProviderKey("synthetic", str(index)),
        final_score=70.0, interest_similarity=similarity, matched_interests=matched,
        observations=observations, duration=resolve_duration(pace="moderate", category=category),
    )


def fixture(count=2, *, days=None, candidates=None, mandatory=(), aliases=None, overrides=None, default=5,
            durations=None, opening_policy="allow_unknown", preferences=None, blockers=(), **request_fields):
    days = days or days_for(1)
    candidates = tuple(candidate(index) for index in range(count)) if candidates is None else candidates
    prefs = {"history_culture": 5} if preferences is None else preferences
    request = PlanningRequest(geonameid="1", days=days, mandatory_poi_ids=mandatory, candidate_limit=max(1, count),
                              visit_durations=durations or {}, opening_policy=opening_policy, **request_fields)
    aliases = {poi_id: poi_id for poi_id in mandatory} if aliases is None else aliases
    return prepare_assignments(
        trip_for(days), request, DESTINATION, candidates, aliases, MatrixFixture(overrides or {}, default),
        as_of=AS_OF, blockers=blockers, preferences=resolve_preferences(prefs, {}).vector,
    )


def size_case(day_count, pool_size):
    days = days_for(day_count, end=time(12), max_visits=3)
    points = {poi_id: (index % day_count, index // day_count % 7) for index, poi_id in enumerate(IDS[:pool_size])}
    points.update({f"start:{day.date}": (index, 0) for index, day in enumerate(days)})
    overrides = {(left, right): (2 + 3 * abs(lp[1] - rp[1]) if lp[0] == rp[0] else 30 + (lp[0] + rp[0]) % 17)
                 for left, lp in points.items() for right, rp in points.items() if left != right}
    return fixture(pool_size, days=days, overrides=overrides, durations={poi_id: 35 for poi_id in IDS[:pool_size]})


def synthetic_cases():
    first, second = IDS[:2]
    anchor, end = f"start:{FIRST}", f"end:{FIRST}"
    short = days_for(1, end=time(10))
    distinct = (short[0].model_copy(update={"end_location": EAST}),)
    break_day = days_for(1, end=time(11), breaks=(MinuteWindow(start=570, end=585),))
    overnight = hours(weekly=((1, 1320, 1560),))
    windows = hours((540, 555), (600, 660))
    yield "known_optimum", fixture(3, days=days_for(1, max_visits=2), overrides={
        (anchor, first): 2, (first, second): 3, (second, anchor): 4,
        (anchor, second): 7, (second, first): 6, (first, anchor): 6,
    })
    yield "multi_day_clustering", size_case(2, 6)
    yield "mandatory_time_competition", fixture(2, days=short, mandatory=(first, second))
    yield "conflicting_mandatory_windows", fixture(2, mandatory=(first, second), candidates=tuple(
        candidate(index, observations=(hours((550, 600)),)) for index in range(2)))
    yield "closed_day", fixture(1, candidates=(candidate(0, observations=(hours(closed=True),)),))
    yield "disjoint_windows", fixture(1, candidates=(candidate(0, observations=(windows,)),), mandatory=(first,))
    yield "unknown_permissive", fixture(1, mandatory=(first,))
    yield "unknown_strict", fixture(1, mandatory=(first,), opening_policy="require_verified")
    yield "overnight_opening", fixture(1, days=days_for(1, start=time(0), end=time(3)),
                                       candidates=(candidate(0, observations=(overnight,)),), mandatory=(first,))
    yield "date_exception", fixture(1, candidates=(candidate(0, observations=(
        hours((540, 720), exceptions={FIRST: (OpeningInterval(start=630, end=690),)}),)),), mandatory=(first,))
    yield "asymmetric_matrix", fixture(2, mandatory=(first, second), overrides={
        (anchor, first): 2, (first, second): 4, (second, anchor): 3,
        (anchor, second): 10, (second, first): 11, (first, anchor): 13,
    })
    yield "unreachable_directed_leg", fixture(1, mandatory=(first,), overrides={(anchor, first): "unreachable"})
    yield "unknown_directed_leg", fixture(1, mandatory=(first,), overrides={(anchor, first): "unknown"})
    yield "fixed_breaks", fixture(1, days=break_day, mandatory=(first,), durations={first: 45})
    yield "continuous_leg_break_conflict", fixture(1, days=break_day, mandatory=(first,), durations={first: 10},
                                                  overrides={(anchor, first): 91})
    yield "distinct_anchors", fixture(1, days=distinct, mandatory=(first,), overrides={(anchor, first): 2, (first, end): 7})
    yield "coincident_anchors", fixture(1, mandatory=(first,), default=0)
    two_days = days_for(2, end=time(10))
    other_start = f"start:{two_days[1].date}"
    other_end = f"end:{two_days[1].date}"
    two_days = (two_days[0], two_days[1].model_copy(update={"end_location": EAST}))
    yield "empty_day_anchor_leg", fixture(1, days=two_days, mandatory=(first,), overrides={
        (other_start, first): "unreachable", (other_start, other_end): 12,
    })
    yield "duplicate_effective_identity", fixture(2, candidates=(candidate(0),), mandatory=(first, second),
                                                 aliases={first: first, second: first})
    yield "mandatory_category_exclusion", fixture(1, candidates=(), mandatory=(first,), aliases={},
                                                  excluded_categories=frozenset({"sightseeing"}),
                                                  blockers=(PlanningIssue(code="mandatory_excluded", poi_id=first),))
    yield "no_positive_interests", fixture(1, preferences={})
    yield "unknown_interest_evidence", fixture(1, candidates=(candidate(0, similarity=None, matched=()),))
    yield "unsupported_duration", fixture(1, candidates=(candidate(0, category="activities"),), mandatory=(first,))
    yield "insufficient_time", fixture(1, days=short, mandatory=(first,), durations={first: 61})
    yield "max_days_candidates", size_case(14, 60)
