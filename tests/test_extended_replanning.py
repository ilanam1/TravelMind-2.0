import asyncio
from datetime import UTC, datetime
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from pydantic import ValidationError

from backend.agents.orchestrator import render_evidence
from backend.agents.provider import ModelResponse, ProviderTurn
from backend.agents.replan_changes import resolve_changes, resolve_window
from backend.agents.replan_contracts import ChangeSet, ChangeWindow, POIChoice, ReplanResult, ResolvedPOI
from backend.agents.replan_entities import ReplanEntities, ReplanRejected
from backend.planning.api import PlanningAPI
from backend.planning.evaluation_fixtures import IDS, days_for, fixture
from backend.planning.models import MinuteWindow, Pace
from backend.supabase import SupabaseError
from test_agents import ANSWER, Script, action, agent_catalog, chat, setup
from test_replan_approval import held_replan

CHANGES = "preview_trip_changes"


def changes(*items, scope="full_trip"):
    return {"scope": scope, "changes": list(items)}


def window(operation, *, day_number=2, day_date=None, relative_day=None, at="11:00"):
    return {"operation": operation, "day_number": day_number, "day_date": day_date, "relative_day": relative_day, "time": at}


def attraction(operation, name, *, day_requested=False):
    return {"operation": operation, "name": name, "day_requested": day_requested}


def replacement(name, new, *, kind="named", day_requested=False):
    return attraction("replace_poi", name, day_requested=day_requested) | {"replacement": new, "replacement_kind": kind}


def test_provider_schema_uses_strict_objects_and_nested_any_of(setup):
    provider = Script(action(CHANGES, changes({"operation": "change_pace", "pace": "relaxed"})), ANSWER)
    app, _ = setup(provider, active=False)
    payload = chat(app, "Make this trip more relaxed.").json()
    assert payload["evidence"][0]["tool"] == CHANGES
    schema = next(item["parameters"] for item in provider.requests[0].tools if item["name"] == CHANGES)
    assert schema["type"] == "object" and "anyOf" not in schema
    assert set(schema["required"]) == set(schema["properties"]) and not schema["additionalProperties"]
    edits = schema["properties"]["changes"]
    assert edits["minItems"] == 1 and edits["maxItems"] == 3
    assert {ref["$ref"].rsplit("/", 1)[1] for ref in edits["items"]["anyOf"]} == {
        "ChangeWindow", "ChangePOI", "ReplacePOI", "ChangePace",
    }
    for variant in schema["$defs"].values():
        assert variant["type"] == "object" and not variant["additionalProperties"]
        assert set(variant["required"]) == set(variant["properties"])
    assert schema["$defs"]["ReplacePOI"]["properties"]["operation"]["enum"] == ["replace_poi"]


@pytest.mark.parametrize("arguments", [changes(), changes(*[window("extend_day")] * 4),
    changes({"operation": "move_poi", "name": "Museum"}), changes({"operation": "change_pace", "pace": "fast"}),
    changes({"operation": "change_pace"}), changes(window("change_day_start") | {"time": "08:30Z"}),
    changes(window("extend_day") | {"day_number": "2"}), changes(attraction("add_poi", " ")),
    changes(attraction("remove_poi", "Museum") | {"canonical_poi_id": str(UUID(int=5))}),
    changes(replacement("Museum", "Park") | {"latitude": 34.5}),
    changes(replacement("Museum", "Park")) | {"trip_id": "other"},
])
def test_invalid_operation_groups_reject_the_entire_input(arguments):
    with pytest.raises(ValidationError):
        ChangeSet.model_validate(arguments)


def test_today_and_tomorrow_are_resolved_in_the_destination_timezone():
    plan = fixture(days=days_for(2))
    first = plan.request.days[0].date
    utc_late = datetime.combine(first, datetime.min.time(), UTC).replace(hour=23, minute=30)
    utc_early = utc_late.replace(hour=20)
    edit = ChangeWindow.model_validate(window("extend_day", day_number=None, relative_day="tomorrow", at="16:00"))
    assert resolve_window(plan.request, plan.trip, edit, "Europe/Paris", utc_early).date == plan.request.days[1].date
    with pytest.raises(ReplanRejected) as error:
        resolve_window(plan.request, plan.trip, edit, "Europe/Paris", utc_late)
    assert error.value.result.reason == "day_unavailable"
    with pytest.raises(ReplanRejected) as error:
        resolve_window(plan.request, plan.trip, edit)
    assert error.value.result.reason == "day_or_time_needed"


def test_group_combines_compatible_windows_and_pace_with_original_hard_constraints():
    plan = fixture(count=4, days=days_for(2, breaks=(MinuteWindow(start=640, end=660),)), mandatory=(IDS[0],),
                   durations={IDS[0]: 45}, excluded_poi_ids=(IDS[4],), opening_policy="require_verified")
    args = ChangeSet.model_validate(changes(window("change_day_start", at="09:30"), window("extend_day", at="13:00"),
                                          {"operation": "change_pace", "pace": "relaxed"}))
    resolved, revised = asyncio.run(resolve_changes(plan.request, plan.trip, args, plan.destination.timezone, None))
    assert resolved.operation == "group" and revised.pace == Pace.RELAXED
    assert revised.days[0] == plan.request.days[0]
    assert revised.days[1].start.isoformat() == "09:30:00" and revised.days[1].end.isoformat() == "13:00:00"
    assert revised.days[1].breaks == plan.request.days[1].breaks
    assert revised.mandatory_poi_ids == plan.request.mandatory_poi_ids and revised.opening_policy == "require_verified"
    assert revised.visit_durations == plan.request.visit_durations and revised.excluded_poi_ids == (IDS[4],)


@pytest.mark.parametrize(("edits", "reason"), [
    ([window("shorten_day", at="10:00"), window("extend_day", at="14:00")], "conflicting_changes"),
    ([window("change_day_start", at="11:30"), window("shorten_day", at="11:00")], "day_start_conflict"),
    ([window("change_day_start", at="10:50")], "break_conflict"),
    ([window("extend_day", at="11:00")], "not_longer"),
    ([attraction("add_poi", "Park", day_requested=True)], "day_assignment_unsupported"),
    ([replacement("Museum", "park", kind="category")], "name_replacement"),
])
def test_controlled_window_and_scope_conflicts(edits, reason):
    plan = fixture(days=days_for(2, breaks=(MinuteWindow(start=640, end=660),)))
    with pytest.raises(ReplanRejected) as error:
        asyncio.run(resolve_changes(plan.request, plan.trip, ChangeSet.model_validate(changes(*edits)),
                                    plan.destination.timezone, None))
    assert error.value.result.reason == reason


def test_group_checks_canonical_aliases_and_preserves_mandatory_visits():
    plan = fixture(count=4, days=days_for(2), mandatory=(IDS[0],), durations={IDS[1]: 50})
    required = ResolvedPOI(catalog_id=IDS[0], canonical_poi_id=UUID(int=1), name="Museum")
    outgoing = ResolvedPOI(catalog_id=IDS[1], canonical_poi_id=UUID(int=2), name="Gallery")
    incoming = ResolvedPOI(catalog_id=IDS[3], canonical_poi_id=UUID(int=3), name="Park")
    identities = {poi.catalog_id: poi.canonical_poi_id for poi in (required, outgoing)}
    proposal = SimpleNamespace(mandatory_aliases={IDS[0]: IDS[0]})
    resolver = SimpleNamespace(identities=identities, snapshot=SimpleNamespace(proposal=proposal),
                               existing=AsyncMock(return_value=outgoing), nearby=AsyncMock(return_value=incoming))

    def apply(*edits):
        return asyncio.run(resolve_changes(plan.request, plan.trip, ChangeSet.model_validate(changes(*edits)),
                                           plan.destination.timezone, resolver))

    _, revised = apply(replacement("Gallery", "Park"), window("extend_day", at="13:00"))
    assert revised.mandatory_poi_ids == (IDS[0], IDS[3]) and revised.excluded_poi_ids == (IDS[1],)
    assert IDS[1] not in revised.visit_durations and plan.request.visit_durations[IDS[1]] == 50
    resolver.nearby.return_value = outgoing.model_copy(update={"catalog_id": IDS[2]})
    with pytest.raises(ReplanRejected) as conflict:
        apply(attraction("remove_poi", "Gallery"), attraction("add_poi", "Alias"))
    assert conflict.value.result.reason == "conflicting_changes"
    resolver.existing.return_value = required
    with pytest.raises(ReplanRejected) as conflict:
        apply(attraction("remove_poi", "Museum"))
    assert conflict.value.result.reason == "mandatory_poi"


def test_named_candidates_deduplicate_canonical_aliases_and_keep_grounded_choices(monkeypatch):
    plan = fixture(days=days_for(2))
    center = plan.destination.coordinates
    geo = SimpleNamespace(latitude=center.latitude, longitude=center.longitude, timezone=plan.destination.timezone,
                          country_code="FR", geonameid=plan.destination.geonameid)
    destination = SimpleNamespace(lookup=lambda _: geo)
    records = [SimpleNamespace(poi_id=key, distance_km=index + 0.1) for index, key in enumerate(IDS[:2])]
    pois = SimpleNamespace(named_matches=lambda *args: records)
    resolver = ReplanEntities.__new__(ReplanEntities)
    resolver.destination = None
    resolver.planning = SimpleNamespace(planner=SimpleNamespace(destinations=destination))
    resolver.pois = pois
    resolver.snapshot = SimpleNamespace(request=plan.request, proposal=SimpleNamespace(destination=plan.destination))
    catalog = [SimpleNamespace(catalog_id=key, name=name) for key, name in zip(IDS, ("Café", "Café Annex"))]
    identities = AsyncMock(return_value=[(item, UUID(int=1)) for item in catalog])
    monkeypatch.setattr(resolver, "_catalog_identities", identities)
    assert asyncio.run(resolver.nearby("CAFE")).canonical_poi_id == UUID(int=1)
    identities.return_value = [(item, UUID(int=index + 1)) for index, item in enumerate(catalog)]
    with pytest.raises(ReplanRejected) as error:
        asyncio.run(resolver.nearby("Café"))
    assert error.value.result.choices == (POIChoice(name="Café", distance_km=0.1),
                                          POIChoice(name="Café Annex", distance_km=1.1))
    records.clear()
    with pytest.raises(ReplanRejected) as missing:
        asyncio.run(resolver.nearby("Café"))
    assert missing.value.result.reason == "poi_not_found"


def test_duplicate_preview_calls_are_rejected_before_execution(setup):
    first = action(CHANGES, changes({"operation": "change_pace", "pace": "relaxed"}))
    second = action(CHANGES, changes(window("extend_day", at="13:00")), id="second")
    app, _ = setup(Script(ModelResponse(ProviderTurn(calls=first.turn.calls + second.turn.calls))), active=False)
    result = chat(app, "Relax the pace and extend day two.").json()
    assert result["code"] == "invalid_model_output" and result["trace"]["tool_calls"] == 0


@pytest.mark.parametrize(("language", "expected"), [("en", "Which attraction"), ("he", "לאיזה אתר"), ("ru", "Какое место")])
def test_ambiguous_attraction_choices_are_rendered_from_grounded_labels(language, expected):
    result = ReplanResult(tool=CHANGES, status="clarification_required", reason="ambiguous_poi",
                          choices=(POIChoice(name="Café", distance_km=1.2), POIChoice(name="Café Annex", distance_km=1.7)))
    rendered = render_evidence(language, result)
    assert expected in rendered and "Café Annex" in rendered and "1.20" in rendered


def test_review_digest_binds_every_group_member_with_the_same_candidate(held_replan):
    test = held_replan
    group = {"operation": "group", "changes": [
        {"operation": "extend_day", "time": "18:00"}, {"operation": "change_pace", "pace": "relaxed"},
    ]}

    def hold(change):
        return PlanningAPI(None, test.persistence).hold_replan(test.session, test.plan.trip.id, test.baseline,
                                                               test.plan.request, test.solved, {"change": change})

    original = hold(group)
    edited = hold(group | {"changes": [group["changes"][0], {"operation": "change_pace", "pace": "intensive"}]})
    assert original.expires_at == edited.expires_at and original.candidate_sha256 == edited.candidate_sha256
    assert original.review_sha256 != edited.review_sha256


def test_cancelled_replan_retains_the_solve_slot_until_worker_completion(monkeypatch):
    planner = PlanningAPI(None, None)
    session = SimpleNamespace(trip=AsyncMock())
    running, finish = Event(), Event()

    def solve(*args):
        running.set()
        assert finish.wait(5)
        raise RuntimeError("The scripted worker ended after cancellation")

    monkeypatch.setattr(planner, "_prepare", AsyncMock(return_value=SimpleNamespace(plan=None)))
    monkeypatch.setattr("backend.planning.api.optimize_hybrid", solve)

    async def exercise():
        task = asyncio.create_task(planner.preview_replan(session, None, None, None, ()))
        try:
            assert await asyncio.to_thread(running.wait, 2)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            with pytest.raises(SupabaseError) as busy:
                await planner.preview_replan(session, None, None, None, ())
            assert busy.value.code == "planning_busy"
        finally:
            finish.set()
        async with asyncio.timeout(2):
            while not planner._solves.acquire(blocking=False):
                await asyncio.sleep(0.005)
        planner._solves.release()

    asyncio.run(exercise())
