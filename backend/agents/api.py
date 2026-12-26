from collections.abc import AsyncIterator, Callable
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response

from ..models import ErrorResponse
from ..supabase import SupabaseError, SupabaseSession
from .contracts import AgentRequest, AgentResponse
from .conversations import MessagePage, ThreadPage
from .orchestrator import Orchestrator
from .provider import DisabledProvider
from .runtime import AgentAvailability, LiveDemo


def create_agent_router(
    orchestrator: Orchestrator, authenticated: Callable[..., AsyncIterator[SupabaseSession]],
    live_demo: LiveDemo | None = None,
) -> APIRouter:
    router = APIRouter(prefix="/trips/{trip_id}/agents", tags=["agents"])

    @router.get("/status", response_model_exclude_none=True)
    async def status(trip_id: UUID, response: Response,
                     session: SupabaseSession = Depends(authenticated)) -> AgentAvailability:
        await session.trip(trip_id)
        response.headers["Cache-Control"] = "private, no-store"
        if live_demo:
            return live_demo.availability(trip_id)
        disabled = isinstance(orchestrator.provider, DisabledProvider) and orchestrator.provider_factory is None
        return AgentAvailability(status="disabled" if disabled else "available")

    @router.post("/chat", responses={404: {"model": ErrorResponse}})
    async def chat(
        trip_id: UUID, request: AgentRequest, response: Response,
        session: SupabaseSession = Depends(authenticated),
    ) -> AgentResponse:
        """Run one read-only turn for a trip owned by the authenticated caller."""
        response.headers["Cache-Control"] = "private, no-store"
        if live_demo:
            await session.trip(trip_id)
            if not live_demo.claim(trip_id):
                orchestrator.record_blocked(session, trip_id)
                raise SupabaseError(503, "provider_unavailable", "AI is unavailable for this trip.")
        try:
            return await orchestrator.chat(session, trip_id, request)
        finally:
            if live_demo:
                live_demo.persist()  # counters only; never raises into the response path (see LiveDemo.persist callers)

    @router.get("/threads", responses={404: {"model": ErrorResponse}})
    async def threads(trip_id: UUID, response: Response, limit: int = Query(20, ge=1, le=50),
                      offset: int = Query(0, ge=0, le=10_000),
                      session: SupabaseSession = Depends(authenticated)) -> ThreadPage:
        """List the caller's saved assistant conversations for one owned trip, newest first."""
        response.headers["Cache-Control"] = "private, no-store"
        if orchestrator.conversations is None:
            return ThreadPage(items=[])
        return await orchestrator.conversations.threads(session, trip_id, limit, offset)

    @router.get("/threads/{thread_id}/messages", responses={404: {"model": ErrorResponse}})
    async def thread_messages(trip_id: UUID, thread_id: UUID, response: Response,
                              limit: int = Query(30, ge=1, le=100), before_seq: int | None = Query(None, ge=1),
                              session: SupabaseSession = Depends(authenticated)) -> MessagePage:
        """Read one page of a saved conversation in chronological order; older pages use the returned cursor."""
        response.headers["Cache-Control"] = "private, no-store"
        if orchestrator.conversations is None:
            raise SupabaseError(404, "conversation_not_found", "Conversation not found.")
        return await orchestrator.conversations.messages(session, trip_id, thread_id, limit, before_seq)

    return router
