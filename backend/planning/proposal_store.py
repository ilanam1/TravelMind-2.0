from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from threading import Lock
from uuid import UUID

from pydantic import AwareDatetime

from ..supabase import SupabaseError
from .models import Contract, PlanningProposal, PlanningRequest, SnapshotHash


def proposal_not_found() -> SupabaseError:
    return SupabaseError(404, "planning_proposal_not_found", "Planning proposal not found or expired.")


class BaselineReference(Contract):
    version_id: UUID
    version_number: int
    input_sha256: SnapshotHash


class ReviewReference(Contract):
    candidate_sha256: SnapshotHash
    review_sha256: SnapshotHash
    expires_at: AwareDatetime
    acknowledgment_required: bool


@dataclass(frozen=True)
class HeldReplan:
    baseline: BaselineReference
    review: ReviewReference


@dataclass(frozen=True)
class HeldProposal:
    owner_id: UUID
    trip_id: UUID
    proposal_id: UUID
    created_at: datetime
    expires_at: datetime
    fingerprint: str
    snapshot: tuple[str, ...]
    request_json: str
    proposal_json: str
    replan: HeldReplan | None = None

    def request(self) -> PlanningRequest:
        return PlanningRequest.model_validate_json(self.request_json)

    def proposal(self) -> PlanningProposal:
        return PlanningProposal.model_validate_json(self.proposal_json)


class ProposalStore:
    def __init__(self, *, per_owner: int = 5, capacity: int = 128, ttl: timedelta = timedelta(minutes=30),
                 clock=lambda: datetime.now(UTC)) -> None:
        self.ttl = ttl
        self._per_owner = per_owner
        self._capacity = capacity
        self._clock = clock
        self._lock = Lock()
        self._entries: dict[UUID, HeldProposal] = {}

    def _expire(self):
        now = self._clock()
        self._entries = {key: entry for key, entry in self._entries.items() if entry.expires_at > now}

    def _check_capacity(self, owner_id: UUID):
        if len(self._entries) >= self._capacity or sum(entry.owner_id == owner_id for entry in self._entries.values()) >= self._per_owner:
            raise SupabaseError(429, "planning_proposal_capacity", "The proposal store is at capacity. Retry after proposals expire.")

    def check_capacity(self, owner_id: UUID):
        with self._lock:
            self._expire()
            self._check_capacity(owner_id)

    def add(self, entry: HeldProposal):
        with self._lock:
            self._expire()
            self._check_capacity(entry.owner_id)
            if entry.expires_at <= self._clock() or entry.proposal_id in self._entries:
                raise SupabaseError(409, "planning_proposal_stale", "Planning inputs changed. Generate a new proposal.")
            self._entries[entry.proposal_id] = entry

    def get(self, owner_id: UUID, trip_id: UUID, proposal_id: UUID) -> HeldProposal:
        with self._lock:
            self._expire()
            entry = self._entries.get(proposal_id)
            if entry is None or (entry.owner_id, entry.trip_id) != (owner_id, trip_id):
                raise proposal_not_found()
            return entry

    def discard(self, owner_id: UUID, trip_id: UUID, proposal_id: UUID):
        with self._lock:
            self._expire()
            entry = self._entries.get(proposal_id)
            if entry and (entry.owner_id, entry.trip_id) == (owner_id, trip_id):
                del self._entries[proposal_id]
