"""Durable, owner-scoped assistant conversations stored in Supabase (chat_threads / chat_messages)."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field, TypeAdapter, ValidationError

from ..supabase import SupabaseError, SupabaseSession, supabase_request
from .contracts import HistoryMessage
from .dialogue import unpack_entities
from .evidence_store import EvidenceSigner

HISTORY_MESSAGES = 8
HISTORY_CHARS = 700
SAFE_METADATA = ("outcome", "language", "code", "status", "knowledge_basis", "composed", "entities")
# Written with an assistant reply (the database allow-list already contains these keys); never returned to the client.
WRITE_METADATA = (*SAFE_METADATA, "model_calls", "tool_calls", "tools")


class ThreadSummary(BaseModel):
    id: UUID
    title: str
    status: Literal["active", "archived"]
    created_at: datetime
    updated_at: datetime


class StoredMessage(BaseModel):
    id: UUID
    seq: int
    role: Literal["user", "assistant", "tool"]
    content: str
    created_at: datetime
    metadata: dict = Field(default_factory=dict)


class ThreadPage(BaseModel):
    items: list[ThreadSummary]
    next_offset: int | None = None


class MessagePage(BaseModel):
    items: list[StoredMessage]
    next_before_seq: int | None = None


class Turn(BaseModel):
    thread_id: UUID
    created_thread: bool
    user_message_id: UUID
    user_seq: int
    replay: bool
    reply: dict | None = None


THREADS = TypeAdapter(list[ThreadSummary])
MESSAGES = TypeAdapter(list[StoredMessage])


def unavailable() -> SupabaseError:
    return SupabaseError(503, "conversation_unavailable", "Conversation storage is unavailable.")


def _check(response) -> None:
    if response.status_code == 401:
        raise SupabaseError(401, "invalid_token", "Sign in again.")
    if response.status_code == 404 and "PGRST202" in response.text:  # persistence functions not installed yet
        raise unavailable()
    if response.status_code in {403, 404} or (response.status_code == 400 and "42501" in response.text):
        raise SupabaseError(404, "conversation_not_found", "Conversation not found.")
    if response.status_code >= 400:
        raise unavailable()


def safe_metadata(raw: dict, keys: tuple[str, ...] = SAFE_METADATA) -> dict:
    return {key: raw[key] for key in keys if key in raw and isinstance(raw[key], (str, bool, int))}


class ConversationStore:
    # Stage 6.23D-R1: seals/verifies the stored source list of a grounded answer. Without a signer nothing is stored or restored.
    signer: EvidenceSigner | None = None

    def seal_knowledge(self, knowledge, *, trip_id, thread_id, request_id) -> dict | None:
        if self.signer is None:
            return None
        return self.signer.seal(knowledge, trip_id=trip_id, thread_id=thread_id, request_id=request_id)

    def seal_evidence(self, results, *, trip_id, thread_id, request_id) -> dict | None:
        """Signed envelope of the read-only informational cards (visitor information, weather, itinerary) of a reply, or None."""
        if self.signer is None:
            return None
        return self.signer.seal_cards(results, trip_id=trip_id, thread_id=thread_id, request_id=request_id)

    def open_evidence(self, raw, *, trip_id, thread_id, request_id) -> list:
        """Verified card models for a stored envelope; [] when missing, forged, misplaced or malformed. Never fabricated."""
        if self.signer is None or raw is None:
            return []
        return self.signer.open_cards(raw, trip_id=trip_id, thread_id=thread_id, request_id=request_id)

    def open_knowledge(self, raw, *, trip_id, thread_id, request_id):
        """Public, verified `KnowledgeAnswer` for a stored object, or None (never fabricated, never from unverified data)."""
        if self.signer is None or raw is None:
            return None
        return self.signer.open(raw, trip_id=trip_id, thread_id=thread_id, request_id=request_id)

    async def begin_turn(self, session: SupabaseSession, trip_id: UUID, thread_id: str | None, request_id: str,
                         content: str) -> Turn:
        response = await supabase_request(session.client, "POST", "/rest/v1/rpc/chat_begin_turn", json={
            "p_trip_id": str(trip_id), "p_thread_id": thread_id, "p_request_id": request_id, "p_content": content,
        })
        _check(response)
        try:
            return Turn.model_validate(response.json())
        except (ValueError, ValidationError):
            raise unavailable() from None

    async def finish_turn(self, session: SupabaseSession, trip_id: UUID, thread_id: UUID, request_id: str,
                          content: str, metadata: dict) -> StoredMessage | None:
        stored = safe_metadata(metadata, WRITE_METADATA)
        sealed = self.seal_knowledge(metadata.get("knowledge"), trip_id=trip_id, thread_id=thread_id, request_id=request_id)
        if sealed is not None:
            stored["knowledge"] = sealed
        cards = self.seal_evidence(metadata.get("evidence"), trip_id=trip_id, thread_id=thread_id, request_id=request_id)
        if cards is not None:
            stored["evidence"] = cards
        response = await supabase_request(session.client, "POST", "/rest/v1/rpc/chat_finish_turn", json={
            "p_trip_id": str(trip_id), "p_thread_id": str(thread_id), "p_request_id": request_id,
            "p_content": content, "p_metadata": stored,
        })
        _check(response)
        try:
            row = response.json()
            return StoredMessage(id=row["id"], seq=row["seq"], role="assistant", content=row["content"],
                                 created_at=datetime.now().astimezone(), metadata=row.get("metadata") or {})
        except (ValueError, KeyError, TypeError, ValidationError):
            raise unavailable() from None

    async def threads(self, session: SupabaseSession, trip_id: UUID, limit: int, offset: int) -> ThreadPage:
        await session.trip(trip_id)
        response = await supabase_request(session.client, "GET", "/rest/v1/chat_threads", params={
            "trip_id": f"eq.{trip_id}", "status": "eq.active", "select": "id,title,status,created_at,updated_at",
            "order": "updated_at.desc,id", "limit": limit + 1, "offset": offset,
        })
        _check(response)
        try:
            rows = THREADS.validate_json(response.content)
        except ValidationError:
            raise unavailable() from None
        return ThreadPage(items=rows[:limit], next_offset=offset + limit if len(rows) > limit else None)

    async def messages(self, session: SupabaseSession, trip_id: UUID, thread_id: UUID, limit: int,
                       before_seq: int | None) -> MessagePage:
        await session.trip(trip_id)
        params = {"trip_id": f"eq.{trip_id}", "thread_id": f"eq.{thread_id}", "role": "in.(user,assistant)",
                  "select": "id,seq,role,content,created_at,metadata", "order": "seq.desc", "limit": limit + 1}
        if before_seq is not None:
            params["seq"] = f"lt.{before_seq}"
        response = await supabase_request(session.client, "GET", "/rest/v1/chat_messages", params=params)
        _check(response)
        try:
            rows = MESSAGES.validate_json(response.content)
        except ValidationError:
            raise unavailable() from None
        page = rows[:limit]
        for row in page:
            raw = row.metadata
            row.metadata = safe_metadata(raw, (*SAFE_METADATA, "request_id"))
            if row.role == "assistant":
                answer = self.open_knowledge(raw.get("knowledge"), trip_id=trip_id, thread_id=thread_id,
                                             request_id=raw.get("request_id"))
                if answer is not None:
                    row.metadata["knowledge"] = answer.model_dump(mode="json")
                cards = self.open_evidence(raw.get("evidence"), trip_id=trip_id, thread_id=thread_id,
                                           request_id=raw.get("request_id"))
                if cards:
                    row.metadata["evidence"] = [card.model_dump(mode="json") for card in cards]
        page.reverse()
        if before_seq is None and not page and not await self._thread_exists(session, trip_id, thread_id):
            raise SupabaseError(404, "conversation_not_found", "Conversation not found.")
        return MessagePage(items=page, next_before_seq=page[0].seq if len(rows) > limit and page else None)

    async def _thread_exists(self, session: SupabaseSession, trip_id: UUID, thread_id: UUID) -> bool:
        response = await supabase_request(session.client, "GET", "/rest/v1/chat_threads", params={
            "trip_id": f"eq.{trip_id}", "id": f"eq.{thread_id}", "select": "id", "limit": 1,
        })
        _check(response)
        return bool(response.json())

    async def history(self, session: SupabaseSession, trip_id: UUID, thread_id: UUID,
                      before_seq: int) -> tuple[HistoryMessage, ...]:
        """Bounded recent context for the model. Authoritative trip state is always re-read from the trip itself."""
        page = await self.messages(session, trip_id, thread_id, HISTORY_MESSAGES, before_seq)
        return tuple(HistoryMessage(role=row.role, content=row.content[:HISTORY_CHARS],  # type: ignore[arg-type]
                                    language=row.metadata.get("language"),
                                    entities=unpack_entities(row.metadata.get("entities")),
                                    action_state=row.metadata.get("status") if row.role == "assistant" else None)
                     for row in page.items)
