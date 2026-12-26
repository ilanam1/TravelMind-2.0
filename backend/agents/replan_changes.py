from datetime import UTC, date, datetime, time, timedelta
from uuid import UUID

from pydantic import ValidationError

from ..models import Trip
from ..planning.models import LocalDay, Pace, PlanningRequest, destination_zone
from .replan_contracts import (
    ChangePace, ChangePOI, ChangeSet, ChangeWindow, ReplacePOI, ResolvedChange, ResolvedGroup,
    POIChoice, ResolvedOperation, ResolvedPace, ResolvedPOI, ResolvedPOIChange, ResolvedReplacement, ResolvedShortenDay, ResolvedWindow,
)
from ..pois import normalized_poi_name
from .replan_categories import category_rule
from .replan_entities import ReplanEntities, ReplanRejected


def normalize_window_day(args: ChangeWindow, trip_start: date, approved_days: set[date],
                         timezone: str | None = None, now: datetime | None = None) -> date:
    selected = set()
    if args.day_number is not None:
        if args.day_number > (max(approved_days, default=trip_start) - trip_start).days + 1:
            raise ReplanRejected("invalid_change", "day_unavailable")
        selected.add(trip_start + timedelta(days=args.day_number - 1))
    if args.day_date is not None:
        try:
            selected.add(date.fromisoformat(args.day_date))
        except ValueError as error:
            raise ReplanRejected("invalid_change", "day_unavailable") from error
    if args.relative_day is not None:
        if timezone is None:
            raise ReplanRejected("clarification_required", "day_or_time_needed")
        try:
            local_today = (now or datetime.now(UTC)).astimezone(destination_zone(timezone)).date()
            selected.add(local_today + timedelta(days=args.relative_day == "tomorrow"))
        except (ValueError, OverflowError) as error:
            raise ReplanRejected("invalid_change", "day_unavailable") from error
    if not selected:
        raise ReplanRejected("clarification_required", "day_or_time_needed")
    if not selected <= approved_days:
        raise ReplanRejected("invalid_change", "day_unavailable")
    if len(selected) != 1:
        raise ReplanRejected("clarification_required", "conflicting_day_selectors")
    return selected.pop()


def resolve_window(request: PlanningRequest, trip: Trip, args: ChangeWindow,
                   timezone: str | None = None, now: datetime | None = None) -> ResolvedShortenDay | ResolvedWindow:
    if args.time is None:
        raise ReplanRejected("clarification_required", "day_or_time_needed")
    request.validate_trip_dates(trip)
    days = {day.date: day for day in request.days}
    selected = normalize_window_day(args, trip.start_date, set(days), timezone, now)
    day = days[selected]
    number = (selected - trip.start_date).days + 1
    requested = time.fromisoformat(args.time)
    if args.operation == "shorten_day":
        if requested >= day.end:
            raise ReplanRejected("invalid_change", "not_shorter")
        return ResolvedShortenDay(day_number=number, date=selected, end_time=args.time)
    if args.operation == "extend_day" and requested <= day.end:
        raise ReplanRejected("invalid_change", "not_longer")
    if args.operation == "change_day_start" and requested == day.start:
        raise ReplanRejected("invalid_change", "unchanged")
    return ResolvedWindow(operation=args.operation, day_number=number, date=selected, time=args.time)


def revise_windows(request: PlanningRequest, edits: dict[date, dict[str, time]]) -> tuple[LocalDay, ...]:
    days = []
    for day in request.days:
        changes = edits.get(day.date)
        if not changes:
            days.append(day)
            continue
        if changes.get("start", day.start) >= changes.get("end", day.end):
            raise ReplanRejected("invalid_change", "day_start_conflict")
        try:
            days.append(LocalDay.model_validate(day.model_dump() | changes))
        except ValidationError as error:
            raise ReplanRejected("invalid_change", "break_conflict") from error
    return tuple(days)


def operations(change: ResolvedChange) -> tuple[ResolvedOperation, ...]:
    return change.changes if isinstance(change, ResolvedGroup) else (change,)


def poi_edits(change: ResolvedOperation) -> tuple[ResolvedPOI | None, ResolvedPOI | None]:
    """Return the removed and added identities for an attraction change."""
    if isinstance(change, ResolvedReplacement):
        return change.removed, change.added
    if isinstance(change, ResolvedPOIChange):
        return (change.poi, None) if change.operation == "remove_poi" else (None, change.poi)
    return None, None


def _visit_date(value: str | None) -> date | None:
    if value is None:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError as error:
        raise ReplanRejected("invalid_change", "day_unavailable") from error


async def outgoing_visit(entities: ReplanEntities, name: str, visit_date: str | None) -> ResolvedPOI:
    """The saved visit to remove: a named visit, or one visit of a category ("a shopping centre") on the stated date."""
    on_date = _visit_date(visit_date)
    rule = category_rule(name)
    by_category = getattr(entities, "existing_by_category", None)
    saved_label = normalized_poi_name(name) in {normalized_poi_name(label) for _, _, label in getattr(entities, "saved", ())}
    if rule is None or by_category is None or saved_label:
        # A named visit (including a visit whose own name happens to be a category word) is resolved literally.
        resolved = await entities.existing(name)
        if on_date is not None and not any(day == on_date and entities.identities[cid] == resolved.canonical_poi_id
                                           for cid, day, _ in entities.saved):
            raise ReplanRejected("invalid_change", "day_unavailable")
        return resolved
    if on_date is not None and not any(day == on_date for _, day, _ in entities.saved):
        raise ReplanRejected("invalid_change", "day_unavailable")
    return await by_category(rule, on_date)


async def resolve_changes(request: PlanningRequest, trip: Trip, args: ChangeSet, timezone: str,
                          entities: ReplanEntities | None) -> tuple[ResolvedChange, PlanningRequest]:
    resolved = []
    now = datetime.now(UTC)
    for change in args.changes:
        if isinstance(change, ChangeWindow):
            resolved.append(resolve_window(request, trip, change, timezone, now))
        elif isinstance(change, ChangePace):
            if change.pace == request.pace:
                raise ReplanRejected("invalid_change", "unchanged")
            resolved.append(ResolvedPace(previous=request.pace, pace=Pace(change.pace)))
        elif change.day_requested:
            raise ReplanRejected("unsupported_change", "day_assignment_unsupported")
        elif isinstance(change, ReplacePOI):
            rule = category_rule(change.replacement)
            if change.replacement_kind == "category" and (rule is None or getattr(entities, "suggest", None) is None):
                raise ReplanRejected("clarification_required", "name_replacement")
            removed = await outgoing_visit(entities, change.name, change.visit_date)
            if change.replacement_kind == "category":
                added = await entities.nearby_by_category(rule)
            else:
                try:
                    added = await entities.nearby(change.replacement)
                except ReplanRejected as error:
                    # A named replacement that is not a place but a category word ("museum") is a category request.
                    if error.result.reason != "poi_not_found" or rule is None or getattr(entities, "suggest", None) is None:
                        raise
                    added = await entities.nearby_by_category(rule)
            resolved.append(ResolvedReplacement(removed=removed, added=added))
        elif isinstance(change, ChangePOI):
            poi = (await entities.nearby(change.name) if change.operation == "add_poi"
                   else await outgoing_visit(entities, change.name, change.visit_date))
            resolved.append(ResolvedPOIChange(operation=change.operation, poi=poi))
    change = resolved[0] if len(resolved) == 1 else ResolvedGroup(changes=tuple(resolved))
    return change, apply_changes(request, change, entities)


def apply_changes(request: PlanningRequest, change: ResolvedChange, entities: ReplanEntities | None) -> PlanningRequest:
    window_edits: dict[date, dict[str, time]] = {}
    attractions: set[UUID] = set()
    removed, added = [], []
    pace = request.pace
    for item in operations(change):
        if isinstance(item, (ResolvedShortenDay, ResolvedWindow)):
            field = "start" if item.operation == "change_day_start" else "end"
            edits = window_edits.setdefault(item.date, {})
            if field in edits:
                raise ReplanRejected("invalid_change", "conflicting_changes")
            edits[field] = time.fromisoformat(item.end_time if isinstance(item, ResolvedShortenDay) else item.time)
        elif isinstance(item, ResolvedPace):
            if pace != request.pace:
                raise ReplanRejected("invalid_change", "conflicting_changes")
            pace = item.pace
        else:
            outgoing, incoming = poi_edits(item)
            for poi in (outgoing, incoming):
                if poi is not None:
                    if poi.canonical_poi_id in attractions:
                        raise ReplanRejected("invalid_change", "conflicting_changes")
                    attractions.add(poi.canonical_poi_id)
            if outgoing:
                removed.append(outgoing)
            if incoming:
                added.append(incoming)
    if attractions:
        baseline = entities.snapshot.proposal
        mandatory = {entities.identities[baseline.mandatory_aliases[key]] for key in request.mandatory_poi_ids}
        protected = [poi for poi in removed if poi.canonical_poi_id in mandatory]
        if protected:
            # The attractions are named so the answer can say exactly which visits are mandatory (never silently removed).
            raise ReplanRejected("invalid_change", "mandatory_poi", tuple(POIChoice(name=poi.name) for poi in protected))
        if any(poi.canonical_poi_id in entities.identities.values() for poi in added):
            raise ReplanRejected("invalid_change", "unchanged")
    excluded = set(request.excluded_poi_ids) | {poi.catalog_id for poi in removed}
    required = (*request.mandatory_poi_ids, *(poi.catalog_id for poi in added))
    if excluded.intersection(required):
        raise ReplanRejected("invalid_change", "conflicting_changes")
    if len(required) > request.candidate_limit or len(excluded) > 100:
        raise ReplanRejected("invalid_change", "candidate_capacity")
    revised = request.model_dump() | {
        "days": revise_windows(request, window_edits), "pace": pace,
        "mandatory_poi_ids": required,
        "excluded_poi_ids": tuple(dict.fromkeys((*request.excluded_poi_ids, *(poi.catalog_id for poi in removed)))),
        "visit_durations": {key: value for key, value in request.visit_durations.items() if key not in excluded},
    }
    return PlanningRequest.model_validate(revised)
