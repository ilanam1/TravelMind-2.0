from contextvars import ContextVar
from dataclasses import dataclass
from datetime import date, time
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator

from ..planning.persistence import ActiveVersion
from .attraction_contracts import AttractionInfoResult
from .context_contracts import KnowledgeAnswer, KnowledgeResult, KnowledgeRetrieval, WeatherResult
from .itinerary_contracts import DayOverview, ItineraryBasis, ItinerarySummary
from .personalization_contracts import PreferenceResult, RecommendationResult
from .replan_contracts import ReplanResult

ToolName = Literal["get_current_itinerary", "search_trip_pois", "preview_trip_replan", "preview_trip_changes",
                   "propose_preference_changes", "recommend_trip_pois", "get_trip_weather", "get_trip_knowledge",
                   "get_attraction_details"]
Language = Literal["en", "he", "ru"]
Outcome = Literal["answered", "preview", "clarification", "unsupported", "failed"]
# Authoritative state of any change the assistant prepared, derived from real tool results (never from the model's text).
ActionState = Literal["none", "clarification_required", "proposal_ready", "proposal_failed"]
FailureCode = Literal[
    "provider_unavailable", "provider_timeout", "provider_budget", "invalid_model_output",
    "unknown_tool", "invalid_tool_arguments", "tool_unavailable", "stale_itinerary",
    "execution_timeout", "execution_budget",
]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


UUID_TEXT = r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"


class AgentRequest(StrictModel):
    message: Annotated[str, StringConstraints(min_length=1, max_length=2000)]
    # Optional conversation controls. Ownership is always derived from the authenticated session, never from these.
    thread_id: Annotated[str, StringConstraints(pattern=UUID_TEXT)] | None = None
    client_request_id: Annotated[str, StringConstraints(pattern=UUID_TEXT)] | None = None

    @field_validator("message")
    @classmethod
    def valid_message(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Enter a message.")
        try:
            value.encode("utf-8")
        except UnicodeError:
            raise ValueError("Use valid Unicode text.") from None
        return value


class ExecutionLimits(StrictModel):
    model_calls: int = Field(default=3, ge=1, le=6)
    tool_calls: int = Field(default=4, ge=1, le=8)
    timeout_seconds: float = Field(default=60.0, gt=0, le=90, allow_inf_nan=False)


# Conversational mode: bounded dependent steps; the final model call writes the answer, so no extra composition call.
CONVERSATIONAL_LIMITS = ExecutionLimits(model_calls=5, tool_calls=8, timeout_seconds=75.0)


# True while a conversational (model-written) request runs; read by tools that open extra topics in that mode only.
conversational_mode: ContextVar[bool] = ContextVar("conversational_mode", default=False)
# The user's message of the running conversational turn and the request-scoped provider (its budget and model) for tools that
# need them (Stage 6.23D knowledge retrieval). Both are read-only inputs; a tool never writes to them.
turn_question: ContextVar[str | None] = ContextVar("turn_question", default=None)
turn_provider: ContextVar[object | None] = ContextVar("turn_provider", default=None)


@dataclass(frozen=True)
class HistoryMessage:
    """One persisted, user-visible message that gives the model conversational context."""

    role: Literal["user", "assistant"]
    content: str
    language: str | None = None
    entities: tuple[str, ...] = ()
    # Authoritative state recorded with an assistant answer ("proposal_ready", ...); None for user messages.
    action_state: str | None = None


@dataclass(frozen=True)
class DestinationScope:
    name: str
    latitude: float
    longitude: float
    country_code: str | None
    timezone: str | None = None
    geonameid: str | None = None


@dataclass(frozen=True)
class TripContext:
    id: UUID
    start_date: date | None
    end_date: date | None
    active_version: ActiveVersion | None
    destination: DestinationScope | None
    destination_status: Literal["verified", "missing", "ambiguous", "unavailable"]
    destination_from_snapshot: bool


@dataclass(frozen=True)
class ExecutionContext:
    request_id: UUID
    user_id: UUID
    trip: TripContext


class ToolCall(StrictModel):
    id: Annotated[str, StringConstraints(min_length=1, max_length=128)]
    name: Annotated[str, StringConstraints(min_length=1, max_length=128)]
    arguments: Annotated[str, StringConstraints(max_length=2048)]


DecisionCode = Literal["clarify_request", "clarify_destination", "clarify_location", "clarify_replan",
                       "clarify_preference", "clarify_mixed_request", "unsupported_preference",
                       "clarify_weather_date", "clarify_weather_timezone", "clarify_knowledge_entity",
                       "unsupported_recommendation", "unsupported_weather", "unsupported_knowledge", "unsupported"]
ContextFailureCode = Literal["weather_provider_unavailable", "knowledge_unavailable"]
# Set by the server when the written answer implied a proposal or change that no tool result supports.
HonestyCode = Literal["proposal_not_created"]


class ModelDecision(StrictModel):
    decision: Literal["use_results", DecisionCode]
    evidence: list[Annotated[int, Field(ge=1, le=12)]] = Field(max_length=12)
    # Conversational mode only: the model's own final text, its language and what the text rests on.
    message: str | None = None
    language: Language | None = None
    knowledge_basis: Literal["evidence", "general", "mixed", "none"] | None = None
    # Conversational mode: "ready" only if the text says a reviewable proposal exists right now. The server checks it
    # against the real tool results; the model cannot create a proposal by describing one.
    proposal_claim: Literal["none", "ready"] | None = None
    # Stage 6.23D, present only when the turn carried retrieved passages: the model's own assessment of how well those passages
    # answer the question, and the references (`P` + 10 hex) of the passages the answer relies on. The server validates both.
    evidence_status: Literal["supported", "partial", "insufficient"] | None = None
    citations: list[Annotated[str, StringConstraints(pattern=r"^P[0-9a-f]{10}$")]] = Field(default_factory=list, max_length=6)

    @model_validator(mode="after")
    def validate_evidence(self) -> Self:
        if len(set(self.evidence)) != len(self.evidence) or (self.evidence and self.decision != "use_results"):
            raise ValueError("Select unique evidence only for use_results.")
        if self.message is None and self.decision == "use_results" and not self.evidence:
            raise ValueError("Select unique evidence only for use_results.")
        if self.message is not None and not 1 <= len(self.message.strip()) <= 4000:
            raise ValueError("The answer must contain 1 to 4000 characters.")
        return self


class ItineraryVisit(BaseModel):
    id: UUID
    poi_id: UUID
    name: str
    date: date
    position: int
    planned_start: time | None
    planned_end: time | None
    day_number: int | None = None


class ItineraryResult(BaseModel):
    tool: Literal["get_current_itinerary"] = "get_current_itinerary"
    status: Literal["ok", "no_active_itinerary"]
    version_id: UUID | None = None
    version_number: int | None = None
    truncated: bool = False
    timezone: str | None = None
    items: list[ItineraryVisit] = Field(default_factory=list)
    # Structured understanding of the whole approved itinerary (Stage 6.22). `overview_complete` is False when the saved
    # itinerary has more rows than were read, so no day may be treated as complete.
    overview_complete: bool = True
    basis: ItineraryBasis | None = None
    summary: ItinerarySummary | None = None
    days: list[DayOverview] = Field(default_factory=list)


class CatalogPlace(BaseModel):
    poi_id: str
    name: str
    category: str | None
    distance_km: float


class POIResult(BaseModel):
    tool: Literal["search_trip_pois"] = "search_trip_pois"
    status: Literal["ok", "no_matches", "destination_required"]
    destination: str | None = None
    items: list[CatalogPlace] = Field(default_factory=list)


ToolResult = Annotated[
    ItineraryResult | POIResult | ReplanResult | PreferenceResult | RecommendationResult | WeatherResult
    | KnowledgeResult | AttractionInfoResult,
    Field(discriminator="tool"),
]


class Usage(StrictModel):
    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)
    cached_input_tokens: int = Field(default=0, ge=0)


class ToolTrace(BaseModel):
    name: ToolName | None
    duration_ms: int = 0
    failure: FailureCode | None = None
    # Stage 6.24: the tool's own result status ("preview_ready", "invalid_change/mandatory_poi", ...). Fixed enum values only, never
    # content. `failure` stays the execution failure; a planner rejection is a successful call with a non-proposal result.
    result: str | None = None


class ExecutionTrace(BaseModel):
    model: str | None = None
    model_calls: int = 0
    tool_calls: int = 0
    tools: list[ToolTrace] = Field(default_factory=list)
    usage: list[Usage] = Field(default_factory=list)
    duration_ms: int = 0
    # Stage 6.23D: one entry per knowledge retrieval (strategy, degradation, embedding usage, latencies; no text or query).
    knowledge: list[KnowledgeRetrieval] = Field(default_factory=list)
    # Stage 6.26: the enumerated stage of a provider output failure (for example "decision_schema"); never any content.
    failure_stage: str | None = None


class AgentResponse(BaseModel):
    request_id: UUID
    outcome: Outcome
    language: Language
    message: str
    code: FailureCode | DecisionCode | ContextFailureCode | HonestyCode | None = None
    evidence: list[ToolResult] = Field(default_factory=list)
    trace: ExecutionTrace
    thread_id: str | None = None
    message_id: str | None = None
    composed: bool = False
    knowledge_basis: Literal["evidence", "general", "mixed", "none"] | None = None
    replayed: bool = False
    action_state: ActionState = "none"
    # Language the server required for this reply (explicit request, latest message or conversation).
    reply_language: Language | None = None
    # Stage 6.23D: server-assessed knowledge evidence and the validated sources behind the answer (None without retrieval).
    knowledge: KnowledgeAnswer | None = None


class ExecutionFailure(Exception):
    def __init__(self, code: FailureCode) -> None:
        super().__init__(code)
        self.code = code
