from datetime import UTC, datetime, time
from uuid import UUID

from ..db import DatasetUnavailable
from ..models import Trip
from ..planning.api import APPROVABLE, PlanningAPI, ReplanSolve
from ..planning.models import MAX_PLAN_CANDIDATES, DailySchedule, LocalDay, PlanningProposal, PlanningRequest
from ..planning.persistence import PlanSnapshot, VersionItem, read_active_snapshot, read_version_items, stale
from ..pois import POISearchService
from ..supabase import SupabaseError, SupabaseSession
from .contracts import TripContext
from .replan_changes import operations, poi_edits, resolve_changes, resolve_window, revise_windows
from .replan_contracts import (
    BaselineReference, ChangePOI, ChangeSet, ChangeWindow, DayChange, DayTiming, ReplacePOI, ReplanDiff, ReplanPreview,
    ReplanResult, ResolvedChange, ResolvedGroup, ResolvedShortenDay, ResolvedWindow, ShortenDay, VisitChange, VisitTiming,
)
from .replan_entities import ReplanEntities, ReplanRejected


def revise_request(
    request: PlanningRequest, trip: Trip, args: ShortenDay,
) -> tuple[ResolvedShortenDay, PlanningRequest] | ReplanResult:
    try:
        if args.day_number is not None and args.day_date is not None:
            raise ReplanRejected("clarification_required", "day_or_time_needed")
        change = resolve_window(request, trip, ChangeWindow(operation="shorten_day", day_number=args.day_number,
                                day_date=args.day_date, relative_day=None, time=args.end_time))
        days = revise_windows(request, {change.date: {"end": time.fromisoformat(change.end_time)}})
    except ReplanRejected as error:
        return error.result
    return change, PlanningRequest.model_validate(request.model_dump() | {"days": days})


def clock(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def saved_catalog_items(snapshot: PlanSnapshot, items: list[VersionItem]) -> dict[str, UUID]:
    expected = {(day.date, visit.order): visit for day in snapshot.proposal.schedules for visit in day.visits}
    if len(items) != len(expected):
        raise ValueError("The approved snapshot and saved visit count disagree.")
    identities = {}
    for item in items:
        visit = expected.pop((item.day.trip_date, item.position), None)
        if (visit is None or visit.poi_id in identities or item.planned_start is None or item.planned_end is None
                or item.planned_start != time.fromisoformat(clock(visit.visit.start))
                or item.planned_end != time.fromisoformat(clock(visit.visit.end))):
            raise ValueError("Saved visits do not match the approved snapshot slots.")
        identities[visit.poi_id] = item.poi_id
    return identities


def _visits(proposal: PlanningProposal, identities: dict[str, UUID]) -> dict[UUID, VisitTiming]:
    result = {}
    for day in proposal.schedules:
        for visit in day.visits:
            identity = identities[visit.poi_id]
            if identity in result:
                raise ValueError("Two visits resolve to one canonical identity.")
            result[identity] = VisitTiming(date=day.date, order=visit.order, arrival=clock(visit.arrival),
                                            start=clock(visit.visit.start), end=clock(visit.visit.end))
    return result


def _timing(schedule: DailySchedule, request_day: LocalDay) -> DayTiming:
    return DayTiming(window_start=request_day.start.isoformat(timespec="minutes"),
                     window_end=request_day.end.isoformat(timespec="minutes"),
                     final_visit_end=clock(schedule.visits[-1].visit.end) if schedule.visits else None,
                     return_arrival=clock(schedule.end_arrival), timeline_end=clock(schedule.elapsed.end),
                     visit_count=len(schedule.visits))


def _schedule_signature(schedule: DailySchedule, ids: dict[str, UUID]) -> tuple:
    return (
        tuple((ids[v.poi_id], v.order, v.arrival, v.visit) for v in schedule.visits),
        tuple((ids.get(leg.origin, leg.origin), ids.get(leg.destination, leg.destination), leg.depart, leg.arrive)
              for leg in schedule.legs),
        schedule.breaks, schedule.waiting, schedule.elapsed, schedule.start_location, schedule.end_location,
    )


def build_diff(snapshot: PlanSnapshot, revised: PlanningRequest, change: ResolvedChange,
               result: ReplanSolve, saved: dict[str, UUID]) -> ReplanDiff:
    old_ids = {key: result.saved_identities[identity] for key, identity in saved.items()}
    new_ids = result.candidate_identities
    before, after = _visits(snapshot.proposal, old_ids), _visits(result.proposal, new_ids)

    def changes(identities: set[UUID]) -> tuple[VisitChange, ...]:
        return tuple(VisitChange(canonical_poi_id=identity, before=before.get(identity), after=after.get(identity))
                     for identity in sorted(identities))

    days = tuple(DayChange(date=old.date, before=_timing(old, old_input), after=_timing(new, new_input),
                           schedule_changed=_schedule_signature(old, old_ids) != _schedule_signature(new, new_ids))
                 for old, new, old_input, new_input in zip(snapshot.proposal.schedules, result.proposal.schedules,
                                                           snapshot.request.days, revised.days, strict=True))
    mandatory = {old_ids[snapshot.proposal.mandatory_aliases[key]] for key in snapshot.request.mandatory_poi_ids}
    edited_dates = {item.date for item in operations(change) if isinstance(item, (ResolvedShortenDay, ResolvedWindow))}
    mandatory_added = {poi.canonical_poi_id for item in operations(change) if (poi := poi_edits(item)[1])}
    return ReplanDiff(days=days, other_changed_dates=tuple(d.date for d in days if d.date not in edited_dates and d.schedule_changed),
                      retained=changes(before.keys() & after.keys()), removed=changes(before.keys() - after.keys()),
                      added=changes(after.keys() - before.keys()), mandatory_preserved=mandatory <= after.keys(),
                      mandatory_added=tuple(sorted(mandatory_added)))


class PlanningAgent:
    """Apply typed changes to an authorized approved snapshot and delegate a single solve."""

    def __init__(self, planning: PlanningAPI, pois: POISearchService | None = None, suggest=None) -> None:
        self.planning = planning
        self.pois = pois
        # Stage 6.26: async (session, context, CategoryRule) -> ranked candidate names, for "replace X with a museum" requests.
        self.suggest = suggest

    async def preview(self, session: SupabaseSession, context: TripContext, args: ShortenDay) -> ReplanResult:
        return await self._run(session, context, args)

    async def preview_changes(self, session: SupabaseSession, context: TripContext, args: ChangeSet) -> ReplanResult:
        result = await self._run(session, context, args)
        return result.model_copy(update={"tool": "preview_trip_changes"})

    async def _run(self, session: SupabaseSession, context: TripContext, args: ShortenDay | ChangeSet) -> ReplanResult:
        if context.active_version is None:
            return ReplanResult(status="no_active_itinerary")
        try:
            return await self._preview(session, context, args)
        except ReplanRejected as error:
            return error.result
        except SupabaseError as error:
            if error.code in {"planning_proposal_stale", "trip_not_found"}:
                return ReplanResult(status="stale_itinerary")
            reason = {"planning_destination_changed": "destination_changed", "trip_destination_mismatch": "destination_changed",
                      "planning_busy": "planning_busy",
                      "planning_proposal_capacity": "planning_busy",
                      "planning_identity_conflict": "identity_unavailable"}.get(error.code)
            return ReplanResult(status="planning_unavailable", reason=reason)
        except DatasetUnavailable:
            return ReplanResult(status="planning_unavailable")

    async def _preview(self, session: SupabaseSession, context: TripContext, args: ShortenDay | ChangeSet) -> ReplanResult:
        version = await read_active_snapshot(session, context.id, context.active_version.id)
        trip = await session.trip(context.id)
        try:
            raw = version.plan_snapshot
            if not isinstance(raw, dict) or type(raw.get("schema_version")) is not int:
                raise ValueError("The approved snapshot needs an explicit schema version.")
            snapshot = PlanSnapshot.model_validate(raw)
            if (snapshot.proposal.trip_id != trip.id or snapshot.proposal.outcome not in APPROVABLE
                    or snapshot.proposal.destination.geonameid != snapshot.request.geonameid
                    or tuple(d.date for d in snapshot.proposal.schedules) != tuple(d.date for d in snapshot.request.days)
                    or tuple(snapshot.proposal.mandatory_satisfied) != snapshot.request.mandatory_poi_ids):
                raise ValueError("The saved snapshot is inconsistent with an approved schedule.")
            snapshot.request.validate_trip_dates(trip)
        except ValueError:
            return ReplanResult(status="unsupported_snapshot")
        if isinstance(args, ShortenDay):
            revision = revise_request(snapshot.request, trip, args)
            if isinstance(revision, ReplanResult):
                return revision
            change, revised = revision
        baseline = BaselineReference(version_id=version.id, version_number=version.version_number,
                                     input_sha256=snapshot.proposal.input_sha256)
        if isinstance(args, ChangeSet) and args.scope == "localized":
            now = datetime.now(UTC)
            windows = tuple(resolve_window(snapshot.request, trip, item, snapshot.proposal.destination.timezone, now)
                            for item in args.changes if isinstance(item, ChangeWindow))
            change = None
            if windows and len(windows) == len(args.changes):
                change = windows[0] if len(windows) == 1 else ResolvedGroup(changes=windows)
            return ReplanResult(status="unsupported_change", reason="localized_unsupported",
                                baseline=baseline, change=change)
        items = await read_version_items(session, trip.id, version.id, MAX_PLAN_CANDIDATES + 1)
        try:
            saved = saved_catalog_items(snapshot, items)
            if not 1 <= len(saved) <= MAX_PLAN_CANDIDATES:
                raise ValueError("The approved snapshot has an unsupported number of visits.")
        except ValueError:
            return ReplanResult(status="unsupported_snapshot", baseline=baseline)

        saved_ids = tuple(sorted(set(saved.values())))
        reviewed_identities = None
        if isinstance(args, ChangeSet):
            entities = None
            if any(isinstance(item, (ChangePOI, ReplacePOI)) for item in args.changes):
                reviewed_identities = await self.planning.persistence.resolve_saved_pois(session.user.id, trip.id, saved_ids)
                async def suggest(rule, _session=session, _context=context):
                    return await self.suggest(_session, _context, rule) if self.suggest is not None else []

                entities = ReplanEntities(self.planning, self.pois, session, snapshot, items,
                                          {key: reviewed_identities[identity] for key, identity in saved.items()},
                                          trip.destination, suggest if self.suggest is not None else None)
            change, revised = await resolve_changes(snapshot.request, trip, args, snapshot.proposal.destination.timezone, entities)
        solved = await self.planning.preview_replan(session, trip.id, revised, snapshot.proposal.destination, saved_ids)
        active = await read_active_snapshot(session, trip.id, version.id)
        if active.plan_snapshot != version.plan_snapshot:
            raise stale()
        proposal = solved.proposal
        if any(check.status == "violated" for check in solved.checks) or proposal.outcome not in APPROVABLE:
            status = ("infeasible_constraints" if proposal.outcome == "infeasible"
                      else "planning_unavailable")
            return ReplanResult(status=status, baseline=baseline, change=change, planning_outcome=proposal.outcome,
                                issues=proposal.omitted, validation=solved.checks)
        if reviewed_identities is not None and reviewed_identities != solved.saved_identities:
            raise stale()
        candidate_ids = {solved.candidate_identities.get(item.poi_id) for item in proposal.selected}
        for item in operations(change):
            removed, added = poi_edits(item)
            if ((removed and removed.canonical_poi_id in candidate_ids)
                    or (added and (added.canonical_poi_id not in candidate_ids
                                   or solved.candidate_identities.get(added.catalog_id) != added.canonical_poi_id))):
                return ReplanResult(status="planning_unavailable", reason="operation_not_satisfied",
                                    baseline=baseline, change=change)
        try:
            diff = build_diff(snapshot, revised, change, solved, saved)
        except (KeyError, ValueError):
            return ReplanResult(status="planning_unavailable", reason="identity_unavailable", baseline=baseline, change=change)
        if not diff.mandatory_preserved:
            return ReplanResult(status="planning_unavailable", reason="identity_unavailable", baseline=baseline,
                                change=change, planning_outcome=proposal.outcome, validation=solved.checks)
        preview = ReplanPreview(baseline=baseline, change=change, original_request=snapshot.request,
                                revised_request=revised, candidate=proposal,
                                diff=diff, validation=solved.checks)
        approval = self.planning.hold_replan(
            session, trip.id, baseline, revised, solved,
            preview.model_dump(mode="json", exclude={"candidate", "revised_request", "approval"}),
        )
        return ReplanResult(status="preview_ready", preview=preview.model_copy(update={"approval": approval}))
