from datetime import UTC, date, datetime, timedelta
from uuid import uuid4

import pytest
from pydantic import ValidationError

from backend.catalog_identity import ProviderKey, TrustedPOICatalog
from backend.db import DuckDBQueryService
from backend.models import Trip
from backend.planning.candidates import PlanningCandidate, from_trusted_poi, select_candidates
from backend.planning.models import Coordinates, MinuteWindow, Pace, PlanningProposal, PlanningRequest, TransportMode
from backend.planning.operational_data import (
    Admission, DurationRange, EnrichmentRequest, Fact, Observation, OpeningHours, assess_opening, local_day_bounds,
    normalize_observation, opening_windows, reconcile,
)
from backend.planning.travel_time import StraightLineTravelTime, TravelCell, TravelMatrix, TravelPoint
from backend.planning.visit_duration import resolve_duration

NOW = datetime(2026, 12, 7, 12, tzinfo=UTC)
DAY = date(2026, 12, 7)
WEEKDAY = {"date": "2026-12-07", "start": "09:00", "end": "18:00"}
OSM = "osm:Italy:node:7000"
WV = "wv:wv_100"
WV2 = "wv:wv_200"


def request(**extra):
    return PlanningRequest.model_validate({"geonameid": "001234", "days": [WEEKDAY]} | extra)


def test_valid_request_and_owned_trip_range():
    plan = request(days=[WEEKDAY, WEEKDAY | {"date": "2026-12-08", "breaks": [{"start": 660, "end": 690}]}],
                   mandatory_poi_ids=[OSM], visit_durations={OSM: 75})
    assert plan.candidate_limit == 36 and plan.geonameid == "001234"
    assert plan.days[0].window == MinuteWindow(start=540, end=1080)
    trip = Trip(id=uuid4(), user_id=uuid4(), title="Fixture", status="draft", start_date=DAY,
                end_date=DAY + timedelta(days=1), travelers_count=1, created_at=NOW, updated_at=NOW)
    plan.validate_trip_dates(trip)
    with pytest.raises(ValueError, match="within"):
        plan.validate_trip_dates(trip.model_copy(update={"end_date": DAY}))
    with pytest.raises(ValueError, match="requires"):
        plan.validate_trip_dates(trip.model_copy(update={"start_date": None}))


@pytest.mark.parametrize("invalid", [
    {"transport": "public_transit"}, {"transport": "mixed"}, {"candidate_limit": 61}, {"candidate_limit": True},
    {"user_id": "another-user"}, {"budget_amount": 100}, {"trusted_scores": {}}, {"geonameid": 1234},
    {"days": []}, {"days": [WEEKDAY] * 15}, {"days": [WEEKDAY, WEEKDAY | {"date": "2026-12-09"}]},
    {"days": [WEEKDAY | {"end": "09:00"}]}, {"days": [WEEKDAY | {"start": "09:00Z"}]},
    {"days": [WEEKDAY | {"start": "09:00:41"}]}, {"days": [WEEKDAY | {"date": 0}]},
    {"days": [WEEKDAY | {"start_location": {"latitude": float("inf"), "longitude": 0}}]},
    {"days": [WEEKDAY | {"breaks": [{"start": 660, "end": 700}, {"start": 690, "end": 710}]}]},
    {"days": [WEEKDAY | {"breaks": [{"start": 500, "end": 580}]}]},
    {"mandatory_poi_ids": [OSM, OSM]}, {"mandatory_poi_ids": [OSM], "excluded_poi_ids": [OSM]},
    {"mandatory_poi_ids": ["tm:osm:node:7000"]}, {"mandatory_poi_ids": [str(uuid4())]},
    {"mandatory_poi_ids": [OSM, WV], "candidate_limit": 1}, {"visit_durations": {OSM: 0}},
    {"excluded_categories": ["fake"]}, {"mode": "selected_visits"},
])
def test_invalid_plan_rejected_at_public_boundary(invalid):
    with pytest.raises(ValidationError):
        request(**invalid)


def observed(fact, value, **extra):
    return Observation.model_validate({
        "fact": fact, "value": value, "source_type": "official_site", "source_ref": "synthetic",
        "scope_key": "fixture", "observation_ref": "row", "observed_at": NOW - timedelta(days=2),
    } | extra)


def resolve(fact, *observations):
    return reconcile(observations, fact, scope_key="fixture", as_of=NOW, start=NOW, end=NOW + timedelta(hours=2))


def test_unknown_and_negative_values_remain_separate():
    raw = observed(Fact.PRICE, None)
    free = observed(Fact.PRICE, Admission(status="free"))
    assert resolve(Fact.PRICE, raw).state == "unknown"
    price = resolve(Fact.PRICE, free)
    assert price.state == "source_reported" and price.observation.value.status == "free"
    assert not price.suitable_for_hard_constraints
    no = observed(Fact.ACCESSIBILITY, {"status": "no"})
    assert resolve(Fact.ACCESSIBILITY, no).observation.value.status == "no"
    with pytest.raises(ValidationError):
        Admission(status="paid", amount=20, currency="EU")


def test_verified_freshness_conflict_and_rejected_evidence():
    value = DurationRange(min_minutes=60, max_minutes=90)
    old = observed(Fact.DURATION, value, observed_at=NOW - timedelta(days=31), observation_ref="old")
    good = observed(Fact.DURATION, value, verification_status="verified", verified_at=NOW, verification_ref="review")
    assert resolve(Fact.DURATION, old).state == "stale"
    assert resolve(Fact.DURATION, old, good).suitable_for_hard_constraints
    different = observed(Fact.DURATION, {"min_minutes": 50, "max_minutes": 60}, observation_ref="other")
    assert resolve(Fact.DURATION, good, different).state == "conflicting"
    rejected = different.model_copy(update={"verification_status": "rejected"})
    assert resolve(Fact.DURATION, good, rejected).observation == good
    expired = good.model_copy(update={"valid_until": NOW + timedelta(minutes=30)})
    assert resolve(Fact.DURATION, expired).state == "unknown"


def test_migration_006_normalization_and_opening_windows():
    row = {
        "fact_key": "opening_hours", "value_schema_version": 1, "scope_key": "fixture",
        "observation_ref": "window-row", "source_ref": "synthetic", "observed_at": NOW - timedelta(days=2),
        "value": {"status": "open", "timezone": "UTC", "intervals": [
            {"day": 1, "opens": "09:00", "closes": "11:00"},
            {"day": 1, "opens": "13:00", "closes": "16:00"},
            {"day": 1, "opens": "23:00", "closes": "01:00"},
        ]},
    }
    observation = normalize_observation(row, source_type="local_catalog", destination_timezone="UTC")
    hours = observation.value
    assert opening_windows(hours, DAY, destination_timezone="UTC") == (
        MinuteWindow(start=540, end=660), MinuteWindow(start=780, end=960), MinuteWindow(start=1380, end=1440),
    )
    next_day = DAY + timedelta(days=1)
    assert opening_windows(hours, next_day, destination_timezone="UTC") == (MinuteWindow(start=0, end=60),)
    overridden = hours.model_copy(update={"exceptions": {next_day: ()}})
    assert opening_windows(overridden, next_day, destination_timezone="UTC") == ()
    assert opening_windows(hours, next_day + timedelta(days=1), destination_timezone="UTC") is None
    decision = resolve(Fact.HOURS, observation)
    window = MinuteWindow(start=600, end=900)
    tentative = assess_opening(decision, DAY, window, destination_timezone="UTC", require_verified=False)
    assert tentative.eligible and tentative.windows == (MinuteWindow(start=600, end=660), MinuteWindow(start=780, end=900))
    assert not assess_opening(decision, DAY, window, destination_timezone="UTC", require_verified=True).eligible
    for strict in (False, True):
        result = assess_opening(resolve(Fact.HOURS), DAY, window, destination_timezone="UTC", require_verified=strict)
        assert result.windows is None and result.eligible is not strict


def test_local_day_dst_guard_and_unknown_zone():
    assert local_day_bounds(DAY, "Europe/Rome")[0].hour == 23
    with pytest.raises(ValueError, match="24-hour"):
        local_day_bounds(date(2026, 3, 29), "Europe/Rome")
    with pytest.raises(ValueError, match="timezone"):
        opening_windows(OpeningHours(timezone="UTC"), DAY, destination_timezone="Europe/Rome")


def test_duration_precedence_and_pace_effect_only_on_estimates():
    source = resolve(Fact.DURATION, observed(Fact.DURATION, {"min_minutes": 55, "max_minutes": 65}))
    for pace in Pace:
        assert resolve_duration(pace=pace, category="sightseeing", evidence=source).minutes == 65
        assert resolve_duration(pace=pace, category="sightseeing", evidence=source, user_minutes=40).basis == "user"
    assert resolve_duration(pace=Pace.RELAXED, category="sightseeing", trusted_kind="museum").minutes == 113
    assert resolve_duration(pace=Pace.INTENSIVE, category="sightseeing").minutes == 36
    assert resolve_duration(pace=Pace.MODERATE, category="activities").basis == "unknown"


def test_travel_matrix_accepts_asymmetry_and_distinguishes_absent_legs():
    zero = TravelCell(status="available", minutes=0)
    known = TravelCell(status="available", minutes=6)
    absent = TravelCell(status="unknown")
    unreachable = TravelCell(status="unreachable")
    data = dict(point_refs=("a", "b", "c"), mode=TransportMode.WALKING, provider="fixture", estimated=False)
    matrix = TravelMatrix(**data, cells=((zero, known, absent), (unreachable, zero, known), (known, absent, zero)))
    assert matrix.cells[0][1].minutes == 6 and matrix.cells[1][0].minutes is None
    assert matrix.cells[0][2].status == "unknown"
    for invalid in (((zero,),), ((known, known, known),) * 3):
        with pytest.raises(ValidationError):
            TravelMatrix(**data, cells=invalid)
    with pytest.raises(ValidationError):
        TravelCell(status="unreachable", minutes=0)
    with pytest.raises(ValidationError):
        TravelCell(status="available", minutes=float("nan"))


def test_haversine_metadata_and_rounding_across_antimeridian():
    a = TravelPoint(reference="a", coordinates=Coordinates(latitude=0, longitude=179.99))
    b = TravelPoint(reference="b", coordinates=Coordinates(latitude=0, longitude=-179.99))
    provider = StraightLineTravelTime()
    walk = provider.build((a, b), TransportMode.WALKING)
    assert walk.estimated and walk.distance_basis == "straight_line" and walk.retrieved_at is None
    assert walk.cells[0][0].minutes == 0 and 2220 < walk.cells[0][1].distance_meters < 2230
    assert walk.cells[0][1].minutes == 42
    assert provider.build((a, b), TransportMode.CAR).cells[0][1].minutes == 7
    with pytest.raises(ValueError):
        provider.build((a, a), TransportMode.WALKING)
    with pytest.raises(ValueError):
        provider.build((a, b), "public_transit")


def test_candidate_selection_uses_trusted_identity_and_returns_mandatory_conflicts(identity_parquet, tmp_path):
    path = identity_parquet("local.parquet", [{}])
    before = path.read_bytes()
    poi = TrustedPOICatalog(DuckDBQueryService(), path).lookup(OSM)
    effective = uuid4()
    duration = resolve_duration(pace=Pace.MODERATE, category="sightseeing")
    base = from_trusted_poi(poi, category="sightseeing", duration=duration, effective_poi_id=effective)
    data = {"name": base.name, "coordinates": base.coordinates, "category": "sightseeing", "duration": duration,
            "catalog_sha256": base.catalog_sha256}
    alias = PlanningCandidate(poi_id=WV, provider_key=ProviderKey("fixture:listing", "100"), effective_poi_id=effective, **data)
    different = PlanningCandidate(poi_id=WV2, provider_key=ProviderKey("fixture:listing", "200"), **data)
    result = select_candidates(request(mandatory_poi_ids=[WV]), (base, different, alias))
    assert [item.poi_id for item in result.candidates] == [WV, WV2]
    assert "provider_key" not in result.candidates[0].model_dump()
    assert select_candidates(request(mandatory_poi_ids=[OSM, WV]), (base, alias)).conflicts[0].code == "duplicate_identity"
    assert select_candidates(request(mandatory_poi_ids=[WV]), (base,)).conflicts[0].code == "identity_unresolved"
    assert select_candidates(request(mandatory_poi_ids=[WV], excluded_categories=["sightseeing"]),
                             (alias,)).conflicts[0].code == "mandatory_excluded"
    assert select_candidates(request(mode="selected_visits", mandatory_poi_ids=[WV]), (different, alias)).candidates == (alias,)
    with pytest.raises(ValueError, match="one catalog snapshot"):
        select_candidates(request(), (base, alias.model_copy(update={"catalog_sha256": "a" * 64})))
    assert path.read_bytes() == before and list(tmp_path.iterdir()) == [path]


def test_enrichment_budget_and_private_free_proposal_contracts():
    target = {"poi_id": OSM, "name": "Synthetic place", "coordinates": {"latitude": 42, "longitude": 12},
              "fields": ["opening_hours"]}
    inputs = {"targets": [target], "dates": [DAY], "quality": "verified", "tool_call_limit": 3,
              "timeout_seconds": 10, "concurrency": 1, "budget_usd_cents": 0}
    assert EnrichmentRequest.model_validate(inputs).targets[0].fields == {Fact.HOURS}
    with pytest.raises(ValidationError):
        EnrichmentRequest.model_validate(inputs | {"targets": [target, target]})
    with pytest.raises(ValidationError):
        EnrichmentRequest.model_validate(inputs | {"tool_call_limit": 101})
    proposal = PlanningProposal(
        proposal_id=uuid4(), trip_id=uuid4(), trip_revision=NOW, input_sha256="a" * 64,
        destination={"geonameid": "0001", "name": "Synthetic destination", "coordinates": target["coordinates"],
                     "timezone": "Europe/Rome"},
        algorithm_version="synthetic-test", outcome="missing_required_information", solver_outcome="not_run",
        utility_points=0, travel_minutes=0, visit_minutes=0, waiting_minutes=0, break_minutes=0,
        mandatory_poi_ids=(OSM,), omitted=({"code": "hours_unknown", "poi_id": OSM, "date": DAY},),
    )
    assert proposal.schedules == () and proposal.omitted[0].poi_id == OSM
