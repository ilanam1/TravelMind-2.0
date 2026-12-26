import asyncio
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
import sqlite3
from threading import BoundedSemaphore
from time import perf_counter
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from pydantic import AwareDatetime, StrictBool
from starlette.concurrency import run_in_threadpool

from ..catalog_identity import SelectionError
from ..attraction_intelligence import AttractionIntelligence, Target, hours_observations
from ..db import DatasetUnavailable
from ..poi_promotion import promotion_sources
from ..poi_registry import canonical_anchor
from ..preference_store import PreferenceStore
from ..supabase import SupabaseError, SupabaseSession
from .hybrid import optimize_hybrid
from .models import ConstraintCheck, Contract, PlanningProposal, PlanningRequest, SnapshotHash, VerifiedDestination
from .operational_data import normalize_observation
from .optimizer import SolverConfig
from .persistence import (
    ApprovalResponse, DatabaseState, PlanningPersistence, PlanSnapshot, SavedVersion, VersionList,
    list_versions, read_version, stale,
)
from .prepared import PreparedPlan
from .proposal_store import BaselineReference, HeldProposal, HeldReplan, ProposalStore, ReviewReference, proposal_not_found
from .service import PlanningService
from .validator import validate


APPROVABLE = {"feasible", "feasible_under_assumptions", "provisional"}


class ProposalResponse(Contract):
    proposal: PlanningProposal
    approvable: bool
    acknowledgment_required: bool
    created_at: AwareDatetime
    expires_at: AwareDatetime | None


class ApproveProposal(Contract):
    input_sha256: SnapshotHash
    idempotency_key: UUID
    acknowledge_assumptions: StrictBool = False
    review_sha256: SnapshotHash | None = None


@dataclass(frozen=True)
class PreparedApproval:
    plan: PreparedPlan
    state: DatabaseState
    keys: list[dict]
    evidence_deadline: datetime | None


@dataclass(frozen=True)
class ReplanSolve:
    proposal: PlanningProposal
    checks: tuple[ConstraintCheck, ...]
    candidate_identities: dict[str, UUID]
    saved_identities: dict[UUID, UUID]
    prepared: PreparedApproval | None = None


def _public(result: PlanningProposal, created: datetime, expiry: datetime | None) -> ProposalResponse:
    return ProposalResponse(proposal=result, approvable=expiry is not None, created_at=created, expires_at=expiry,
                            acknowledgment_required=expiry is not None and result.outcome != "feasible")


def _capacity_error():
    return SupabaseError(503, "planning_busy", "The planning service is busy. Retry shortly.")


class PlanningAPI:
    def __init__(self, planner: PlanningService, persistence: PlanningPersistence,
                 store: ProposalStore | None = None, config: SolverConfig = SolverConfig(),
                 intelligence: AttractionIntelligence | None = None):
        self.planner, self.persistence, self.config = planner, persistence, config
        self.store = store or ProposalStore()
        self.intelligence = intelligence
        self._solves = BoundedSemaphore(1)
        self._approvals = BoundedSemaphore(4)

    async def _prepare(self, session: SupabaseSession, trip_id: UUID, request: PlanningRequest, *,
                       baseline_destination: VerifiedDestination | None = None, enrich: bool = False) -> PreparedApproval:
        trip = await session.trip(trip_id)
        allowed = {"draft", "planning"} if baseline_destination is None else {"draft", "planning", "active"}
        if trip.status not in allowed:
            raise SupabaseError(409, "trip_not_plannable", "Planning is available for draft and planning trips.")
        try:
            request.validate_trip_dates(trip)
        except ValueError as error:
            raise SupabaseError(422, "planning_dates_invalid", str(error)) from None
        store = PreferenceStore(session)
        trip_pref, global_pref = await store.trip_row(trip_id), await store.global_row()
        if trip_pref.updated_at != trip.updated_at:
            raise stale()
        preferences = await self.planner.preferences_for(session, trip, global_pref.preferences().interests,
                                                        trip_pref.preferences().interests)
        source = await run_in_threadpool(self.planner._collect, trip, request, preferences)
        if baseline_destination is not None and source.destination != baseline_destination:
            raise SupabaseError(409, "planning_destination_changed", "The approved destination has changed.")
        keys = [
            {"poi_id": item.poi_id, "anchor_id": str(canonical_anchor(item.provider_key)),
             "source_name": item.provider_key.namespace, "source_record_id": item.provider_key.record_id}
            for item in (*source.candidates, *source.exclusions)
        ]
        state = await self.persistence.state(trip.user_id, trip_id, keys)
        if state.trip_revision != trip.updated_at or state.global_revision != global_pref.updated_at:
            raise stale()

        expected = {key["poi_id"]: UUID(key["anchor_id"]) for key in keys}
        if len(state.identities) != len(expected) or {row.poi_id: row.anchor_id for row in state.identities} != expected:
            raise SupabaseError(502, "planning_data_unavailable", "Planning identity state could not be read.")
        identities, observations = {}, {}
        now, deadlines = datetime.now(UTC), []
        try:
            for item in state.identities:
                if item.source_effective_id is not None and (
                    item.source_effective_id != item.effective_id or item.source_version != 1
                ):
                    raise SupabaseError(409, "planning_identity_conflict", "A planned POI identity requires reconciliation.")
                if not item.known:
                    continue
                if len(item.observations) > 100:
                    raise ValueError("Observation limit exceeded.")
                identities[item.poi_id] = item.effective_id
                source_facts = tuple(normalize_observation(row, source_type="other",
                                                          destination_timezone=source.destination.timezone)
                                     for row in item.observations)
                observations[item.effective_id] = source_facts
                for fact in source_facts:
                    if fact.value is None or fact.verification_status == "rejected":
                        continue
                    for clock in (fact.observed_at, fact.verified_at,
                                  fact.refresh_after or fact.observed_at + timedelta(days=30)):
                        if clock and clock > now:
                            deadlines.append(clock)
        except (ValueError, TypeError, KeyError, OverflowError):
            raise SupabaseError(503, "operational_reader_unavailable", "Known POI evidence could not be read safely.") from None
        if self.intelligence and source.candidates:
            timezone = source.destination.timezone
            matched = await run_in_threadpool(self.intelligence.overlay.destination_wikidata_ids,
                                              source.destination.geonameid) if enrich and self.intelligence.provider else {}
            targets = tuple(Target(
                identities.get(item.poi_id) or expected[item.poi_id], item.name,
                item.coordinates.latitude, item.coordinates.longitude,
                item.provider_key.record_id if item.provider_key.namespace == "tm:external:wikidata" else matched.get(item.poi_id),
            ) for item in source.candidates)
            if enrich:
                await self.intelligence.refresh(targets, source.destination.name, timezone, planning=True)
            now = datetime.now(UTC)
            try:
                records = await run_in_threadpool(self.intelligence.records, tuple({
                    *expected.values(), *(target.identity for target in targets),
                }))
            except (ValueError, OSError, sqlite3.Error):
                records = {}
            for item, target in zip(source.candidates, targets, strict=True):
                anchors = {expected[item.poi_id], target.identity}
                verified = hours_observations(
                    [row for identity in sorted(anchors) for row in records.get(identity, ())], timezone,
                )
                if verified:
                    prior = observations.get(target.identity, ())
                    observations[target.identity] = tuple(
                        {row.observation_ref: row for row in (*prior, *verified)}.values()
                    )
                    deadlines.extend(row.refresh_after for row in verified if row.refresh_after > now)
        plan = await run_in_threadpool(self.planner._assemble, trip, request, preferences, source, now, identities, observations)
        return PreparedApproval(plan, state, keys, min(deadlines, default=None))

    async def preview_replan(self, session: SupabaseSession, trip_id: UUID, request: PlanningRequest,
                             destination: VerifiedDestination, saved_ids: tuple[UUID, ...]) -> ReplanSolve:
        """Solve and validate with existing read-side preparation. Hold only after review data is built."""
        await session.trip(trip_id)
        if not self._solves.acquire(blocking=False):
            raise _capacity_error()
        worker = None
        try:
            start = perf_counter()
            prepared = await self._prepare(session, trip_id, request, baseline_destination=destination)
            preparation_seconds = perf_counter() - start

            def solve() -> tuple[PlanningProposal, tuple[ConstraintCheck, ...]]:
                result = optimize_hybrid(prepared.plan, self.config)
                result = result.model_copy(update={
                    "hybrid": result.hybrid.model_copy(update={"preparation_seconds": preparation_seconds}),
                })
                return result, validate(prepared.plan, result)

            worker = asyncio.create_task(asyncio.to_thread(solve))
            result, checks = await asyncio.shield(worker)
            saved = await self.persistence.resolve_saved_pois(session.user.id, trip_id, saved_ids) if result.schedules else {}
            state = await self.persistence.state(session.user.id, trip_id, prepared.keys)
            if state.fingerprint != prepared.state.fingerprint:
                raise stale()
            identities = {item.poi_id: item.effective_id for item in state.identities}
            return ReplanSolve(result, checks, identities, saved, prepared)
        finally:
            if worker is not None and not worker.done():
                # A cancelled HTTP turn cannot interrupt OR-Tools. Keep the shared slot until the worker exits.
                def release(task):
                    self._solves.release()
                    if not task.cancelled():
                        task.exception()

                worker.add_done_callback(release)
            else:
                self._solves.release()

    def hold_replan(self, session: SupabaseSession, trip_id: UUID, baseline: BaselineReference,
                    request: PlanningRequest, solved: ReplanSolve, review_details: dict) -> ReviewReference:
        prepared, candidate = solved.prepared, solved.proposal
        if (prepared is None or candidate.trip_id != trip_id or not candidate.schedules
                or candidate.outcome not in APPROVABLE or any(check.status == "violated" for check in solved.checks)):
            raise stale()
        created = datetime.now(UTC)
        expiry = created + self.store.ttl
        if prepared.evidence_deadline:
            expiry = min(expiry, prepared.evidence_deadline)
        request_json, candidate_json = request.model_dump_json(), candidate.model_dump_json()
        candidate_hash = sha256(candidate_json.encode()).hexdigest()
        acknowledgment_required = candidate.outcome != "feasible"
        binding = json.dumps({"owner_id": str(session.user.id), "trip_id": str(trip_id),
                              "baseline": baseline.model_dump(mode="json"), "request": request_json,
                              "candidate_sha256": candidate_hash, "review": review_details,
                              "state": prepared.state.fingerprint, "expires_at": expiry.isoformat(),
                              "acknowledgment_required": acknowledgment_required},
                             sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        review = ReviewReference(candidate_sha256=candidate_hash, review_sha256=sha256(binding.encode()).hexdigest(),
                                 expires_at=expiry, acknowledgment_required=acknowledgment_required)
        self.store.add(HeldProposal(session.user.id, trip_id, candidate.proposal_id, created, expiry,
                                   prepared.state.fingerprint, prepared.plan.snapshot, request_json, candidate_json,
                                   HeldReplan(baseline, review)))
        return review

    async def generate(self, session: SupabaseSession, trip_id: UUID, request: PlanningRequest) -> ProposalResponse:
        await session.trip(trip_id)
        if not self._solves.acquire(blocking=False):
            raise _capacity_error()
        try:
            self.store.check_capacity(session.user.id)
            start = perf_counter()
            prepared = await self._prepare(session, trip_id, request, enrich=True)
            preparation_seconds = perf_counter() - start
            result = await run_in_threadpool(optimize_hybrid, prepared.plan, self.config)
            result = result.model_copy(update={
                "hybrid": result.hybrid.model_copy(update={"preparation_seconds": preparation_seconds}),
            })
            created = datetime.now(UTC)
            if result.outcome not in APPROVABLE or not result.schedules:
                return _public(result, created, None)
            expiry = created + self.store.ttl
            if prepared.evidence_deadline:
                expiry = min(expiry, prepared.evidence_deadline)
            self.store.add(HeldProposal(session.user.id, trip_id, result.proposal_id, created, expiry,
                                       prepared.state.fingerprint, prepared.plan.snapshot, request.model_dump_json(),
                                       result.model_dump_json()))
            return _public(result, created, expiry)
        finally:
            self._solves.release()

    def _promotions(self, prepared: PreparedApproval, result: PlanningProposal):
        state = {item.poi_id: item for item in prepared.state.identities}
        candidates = {item.poi_id: item for item in prepared.plan.candidates}
        accepted = []
        for selected in result.selected:
            current = state[selected.poi_id]
            try:
                poi = (self.planner.identity_catalog.lookup(selected.poi_id, destination_id=result.destination.geonameid)
                       if selected.poi_id.startswith("ext:") else self.planner.identity_catalog.lookup(selected.poi_id))
            except SelectionError as error:
                if error.status in {404, 409, 422}:
                    raise stale() from None
                raise
            if (poi.snapshot_sha256 != prepared.plan.snapshot[0] or poi.key != candidates[selected.poi_id].provider_key
                or canonical_anchor(poi.key) != current.anchor_id):
                raise stale()
            accepted.append((poi, current))
        promotions = []
        for poi, current in accepted:
            reserved = self.persistence.registry.reserve(poi)
            if reserved.canonical_id != current.anchor_id:
                raise stale()
            promotions.append({"poi_id": poi.catalog_id, "anchor_id": str(reserved.canonical_id),
                               "effective_id": str(current.effective_id), "name": poi.name,
                               "latitude": poi.latitude, "longitude": poi.longitude, "sources": promotion_sources(poi)})
        return promotions

    async def _approve(self, session, trip_id, proposal_id, body):
        scope = {"p_user_id": str(session.user.id), "p_trip_id": str(trip_id), "p_proposal_id": str(proposal_id),
                 "p_input_sha256": body.input_sha256, "p_key": str(body.idempotency_key)}
        if body.review_sha256 is not None:
            scope["p_review_sha256"] = body.review_sha256
        receipt = await self.persistence.receipt(scope)
        if receipt is None:
            try:
                entry = self.store.get(session.user.id, trip_id, proposal_id)
            except SupabaseError:
                receipt = await self.persistence.receipt(scope)
                if receipt is None:
                    raise
        if receipt is None:
            result = entry.proposal()
            replan = entry.replan
            expected_review = replan.review.review_sha256 if replan else None
            if body.review_sha256 != expected_review:
                raise SupabaseError(409, "planning_review_mismatch", "Confirm the exact itinerary preview before approving.")
            if result.input_sha256 != body.input_sha256:
                raise stale()
            if replan and replan.review.candidate_sha256 != sha256(entry.proposal_json.encode()).hexdigest():
                raise stale()
            if result.outcome != "feasible" and not body.acknowledge_assumptions:
                raise SupabaseError(409, "planning_acknowledgment_required", "Explicitly accept the plan's estimates and unknowns.")
            request = entry.request()
            try:
                prepared = await self._prepare(session, trip_id, request,
                                               baseline_destination=result.destination if replan else None)
                if (entry.fingerprint != prepared.state.fingerprint or entry.snapshot != prepared.plan.snapshot
                    or any(check.status == "violated" for check in validate(prepared.plan, result))):
                    raise stale()
                promotions = await run_in_threadpool(self._promotions, prepared, result)
            except SupabaseError as error:
                if error.status in (409, 422):
                    receipt = await self.persistence.receipt(scope)
                    if receipt is None:
                        self.store.discard(session.user.id, trip_id, proposal_id)
                        raise stale() from None
                else:
                    raise
            except DatasetUnavailable:
                raise SupabaseError(503, "planning_data_unavailable", "Planning data is temporarily unavailable.") from None
            if receipt is None:
                snapshot = PlanSnapshot(request=request, proposal=result, acknowledged_assumptions=body.acknowledge_assumptions)
                baseline = {"p_baseline": replan.baseline.model_dump(mode="json")} if replan else {}
                try:
                    receipt = await self.persistence.commit(
                        scope, p_fingerprint=entry.fingerprint, p_approve_before=entry.expires_at.isoformat(),
                        p_keys=prepared.keys, p_snapshot=snapshot.model_dump(mode="json"), p_promotions=promotions,
                        **baseline,
                    )
                except SupabaseError as error:
                    if error.code == "planning_proposal_stale":
                        self.store.discard(session.user.id, trip_id, proposal_id)
                    raise
        await self.persistence.sync(receipt)
        self.store.discard(session.user.id, trip_id, proposal_id)
        version = await read_version(session, trip_id, receipt.version_id)
        return ApprovalResponse(version=version, replayed=receipt.replayed)

    async def approve(self, session, trip_id, proposal_id, body) -> ApprovalResponse:
        await session.trip(trip_id)
        if not self._approvals.acquire(blocking=False):
            raise _capacity_error()
        try:
            return await self._approve(session, trip_id, proposal_id, body)
        finally:
            self._approvals.release()


def create_planning_router(
    service: PlanningAPI, authenticated: Callable[..., AsyncIterator[SupabaseSession]],
) -> APIRouter:
    router = APIRouter(prefix="/trips/{trip_id}", tags=["planning"])

    @router.post("/planning/proposals")
    async def generate(trip_id: UUID, request: PlanningRequest,
                       session: SupabaseSession = Depends(authenticated)) -> ProposalResponse:
        return await service.generate(session, trip_id, request)

    @router.get("/planning/proposals/{proposal_id}")
    async def get_proposal(trip_id: UUID, proposal_id: UUID,
                           session: SupabaseSession = Depends(authenticated)) -> ProposalResponse:
        await session.trip(trip_id)
        held = service.store.get(session.user.id, trip_id, proposal_id)
        if held.replan:
            raise proposal_not_found()
        return _public(held.proposal(), held.created_at, held.expires_at)

    @router.post("/planning/proposals/{proposal_id}/approve")
    async def approve(trip_id: UUID, proposal_id: UUID, body: ApproveProposal,
                      session: SupabaseSession = Depends(authenticated)) -> ApprovalResponse:
        return await service.approve(session, trip_id, proposal_id, body)

    @router.get("/itinerary/versions")
    async def versions(trip_id: UUID, session: SupabaseSession = Depends(authenticated),
                       limit: int = Query(25, ge=1, le=100),
                       offset: int = Query(0, ge=0, le=2_147_483_647)) -> VersionList:
        return await list_versions(session, trip_id, limit, offset)

    @router.get("/itinerary/versions/{version_id}")
    async def version(trip_id: UUID, version_id: UUID, session: SupabaseSession = Depends(authenticated)) -> SavedVersion:
        return await read_version(session, trip_id, version_id)

    return router
