import re
from typing import Annotated, Literal
from uuid import UUID

import httpx
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, ValidationError
from starlette.concurrency import run_in_threadpool

from .catalog_identity import AcceptedCatalogPOI, TrustedPOICatalog
from .config import Settings
from .poi_registry import canonical_anchor
from .recommendations.catalog import RecommendationCatalog
from .recommendations.features import FeatureProfile
from .recommendations.learning import LEARNING_VERSION, learn_interests
from .recommendations.preferences import LearnedInterest
from .supabase import SupabaseError, SupabaseSession, invalid_token, local_supabase_origin, supabase_request

LearningStatus = Literal["enabled", "disabled", "unavailable"]
Rating = Annotated[int, Field(strict=True, ge=1, le=5)]


class MemoryRevision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: UUID


class FeedbackRequest(MemoryRevision):
    poi_id: Annotated[str, StringConstraints(strict=True, strip_whitespace=True, min_length=1, max_length=256)]
    rating: Rating


class MemorySettingsRequest(MemoryRevision):
    enabled: bool = Field(strict=True)


class FeedbackRecord(BaseModel):
    poi_id: UUID
    trip_id: UUID | None
    catalog_id: str
    poi_name: str
    snapshot_sha256: str
    provenance: Literal["catalog_rating"]
    rating: Rating
    feature_profile: FeatureProfile
    created_at: AwareDatetime
    updated_at: AwareDatetime


class MemorySnapshot(BaseModel):
    enabled: bool
    revision: UUID
    feedback: tuple[FeedbackRecord, ...]

    def learn(self) -> tuple[LearnedInterest, ...]:
        return learn_interests((row.rating, row.feature_profile) for row in self.feedback)


class MemoryProfile(MemorySnapshot):
    writable: bool
    algorithm: Literal["weighted-rating-shrinkage-v1"] = LEARNING_VERSION
    learned_interests: tuple[LearnedInterest, ...]


def memory_unavailable() -> SupabaseError:
    return SupabaseError(503, "personalized_memory_unavailable", "Personalized memory is unavailable. Refresh before retrying.")


class PersonalizedMemoryAgent:
    """Owns feedback capture and derives an account's recommendation weights on demand."""

    def __init__(self, settings: Settings, identities: TrustedPOICatalog, catalog: RecommendationCatalog,
                 transport: httpx.AsyncBaseTransport | None) -> None:
        self.settings = settings
        self.identities = identities
        self.catalog = catalog
        self.transport = transport
        secret = settings.supabase_server_secret
        self.writable = secret is not None and bool(re.fullmatch(r"sb_secret_[A-Za-z0-9_-]{10,}", secret.get_secret_value()))

    async def _read(self, session: SupabaseSession) -> MemorySnapshot:
        response = await supabase_request(session.client, "GET", "/rest/v1/rpc/read_personalized_memory")
        if response.status_code == 401:
            raise invalid_token()
        return self._decode(response)

    @staticmethod
    def _decode(response: httpx.Response) -> MemorySnapshot:
        if response.status_code != 200:
            raise memory_unavailable()
        try:
            return MemorySnapshot.model_validate_json(response.content)
        except ValidationError:
            raise memory_unavailable() from None

    def _profile(self, state: MemorySnapshot) -> MemoryProfile:
        return MemoryProfile(enabled=state.enabled, revision=state.revision, feedback=state.feedback,
                             writable=self.writable, learned_interests=state.learn())

    async def read(self, session: SupabaseSession) -> MemoryProfile:
        return self._profile(await self._read(session))

    async def recommendation_profile(self, session: SupabaseSession) -> tuple[LearningStatus, tuple[LearnedInterest, ...]]:
        try:
            state = await self._read(session)
        except SupabaseError as error:
            if error.status == 401:
                raise
            return "unavailable", ()
        return ("enabled", state.learn()) if state.enabled else ("disabled", ())

    async def _write(self, session: SupabaseSession, revision: UUID, action: str, data: dict) -> MemoryProfile:
        if not self.writable:
            raise memory_unavailable()
        async with httpx.AsyncClient(base_url=local_supabase_origin(self.settings.supabase_url),
                                     headers={"apikey": self.settings.supabase_server_secret.get_secret_value()},
                                     timeout=8.0, trust_env=False, follow_redirects=False, transport=self.transport) as client:
            response = await supabase_request(client, "POST", "/rest/v1/rpc/update_personalized_memory", json={
                "p_user_id": str(session.user.id), "p_revision": str(revision), "p_action": action, "p_data": data,
            })
        if response.status_code != 200:
            try:
                body = response.json()
                code = body.get("code") if isinstance(body, dict) else None
            except ValueError:
                code = None
            if code == "TM030":
                raise SupabaseError(409, "memory_revision_conflict", "Feedback changed. Refresh before making another change.")
            if code == "TM031":
                raise SupabaseError(409, "poi_source_conflict", "The provider identity requires reconciliation.")
            if code == "42501":
                raise SupabaseError(404, "trip_not_found", "Trip not found.")
        return self._profile(self._decode(response))

    def _feedback_evidence(self, catalog_id: str, destination_id: str | None = None) -> tuple[AcceptedCatalogPOI, FeatureProfile]:
        poi = (self.identities.lookup(catalog_id, destination_id=destination_id) if catalog_id.startswith("ext:")
               else self.identities.lookup(catalog_id))
        return poi, self.catalog.feedback_features(poi)

    async def rate(self, session: SupabaseSession, trip_id: UUID, request: FeedbackRequest) -> MemoryProfile:
        trip = await session.trip(trip_id)
        if not self.writable:
            raise memory_unavailable()
        poi, features = await run_in_threadpool(self._feedback_evidence, request.poi_id,
                                               trip.destination.geonameid if trip.destination else None)
        return await self._write(session, request.revision, "record", {
            "anchor_id": str(canonical_anchor(poi.key)), "trip_id": str(trip_id), "catalog_id": poi.catalog_id,
            "poi_name": poi.name, "snapshot_sha256": poi.snapshot_sha256, "rating": request.rating,
            "feature_profile": features.model_dump(mode="json"),
        })

    async def set_enabled(self, session: SupabaseSession, request: MemorySettingsRequest) -> MemoryProfile:
        return await self._write(session, request.revision, "enabled", {"enabled": request.enabled})

    async def reset(self, session: SupabaseSession, revision: UUID) -> MemoryProfile:
        return await self._write(session, revision, "reset", {})
