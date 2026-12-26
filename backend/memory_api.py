from collections.abc import AsyncIterator, Callable
from uuid import UUID

from fastapi import APIRouter, Depends, Response

from .personalized_memory import (
    FeedbackRequest, MemoryProfile, MemoryRevision, MemorySettingsRequest, PersonalizedMemoryAgent,
)
from .supabase import SupabaseSession


def create_memory_router(
    memory: PersonalizedMemoryAgent, authenticated: Callable[..., AsyncIterator[SupabaseSession]],
) -> APIRouter:
    router = APIRouter(tags=["personalized memory"])

    async def private_session(response: Response, session: SupabaseSession = Depends(authenticated)) -> SupabaseSession:
        response.headers["Cache-Control"] = "private, no-store"
        return session

    @router.get("/memory")
    async def profile(session: SupabaseSession = Depends(private_session)) -> MemoryProfile:
        return await memory.read(session)

    @router.put("/trips/{trip_id}/memory/feedback")
    async def rate(
        trip_id: UUID, request: FeedbackRequest, session: SupabaseSession = Depends(private_session),
    ) -> MemoryProfile:
        return await memory.rate(session, trip_id, request)

    @router.put("/memory/settings")
    async def settings(
        request: MemorySettingsRequest, session: SupabaseSession = Depends(private_session),
    ) -> MemoryProfile:
        return await memory.set_enabled(session, request)

    @router.post("/memory/reset")
    async def reset(request: MemoryRevision, session: SupabaseSession = Depends(private_session)) -> MemoryProfile:
        return await memory.reset(session, request.revision)

    return router
