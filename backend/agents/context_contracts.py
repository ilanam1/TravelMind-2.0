from datetime import date
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, field_serializer

from .replan_contracts import DayDate, DayNumber

WEATHER_TOOL = "get_trip_weather"
KNOWLEDGE_TOOL = "get_trip_knowledge"
CONTEXT_TOOLS = {WEATHER_TOOL, KNOWLEDGE_TOOL}


class WeatherArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    day_number: DayNumber | None
    day_date: DayDate | None
    relative_day: Literal["today", "tomorrow"] | None


class WeatherUnits(BaseModel):
    temperature: Literal["°C"] = "°C"
    precipitation_probability: Literal["%"] = "%"
    precipitation: Literal["mm"] = "mm"
    wind_speed: Literal["km/h"] = "km/h"
    weather_code: Literal["wmo code"] = "wmo code"


class WeatherDay(BaseModel):
    date: date
    temperature_min: float | None
    temperature_max: float | None
    precipitation_probability_max: int | None
    precipitation_sum: float | None
    wind_speed_max: float | None
    weather_code: int | None
    condition: str | None
    missing_fields: tuple[str, ...]
    suggestions: tuple[Literal["consider_indoor", "consider_shade_and_breaks"], ...] = ()


class MissingWeatherPeriod(BaseModel):
    start: date
    end: date
    reason: Literal["past", "outside_forecast", "provider_gap", "provider_unavailable"]


class WeatherResult(BaseModel):
    tool: Literal["get_trip_weather"] = WEATHER_TOOL
    status: Literal["forecast", "partial_forecast", "forecast_unavailable", "weather_provider_unavailable",
                    "destination_required", "ambiguous_destination", "timezone_required",
                    "trip_dates_required", "invalid_weather_day"]
    destination: str | None = None
    timezone: str | None = None
    source: Literal["Open-Meteo"] = "Open-Meteo"
    source_url: Literal["https://open-meteo.com/"] = "https://open-meteo.com/"
    retrieved_at: AwareDatetime | None = None
    requested_start: date | None = None
    requested_end: date | None = None
    forecast_window_start: date | None = None
    forecast_window_end: date | None = None
    units: WeatherUnits | None = None
    days: tuple[WeatherDay, ...] = ()
    unavailable_periods: tuple[MissingWeatherPeriod, ...] = ()


def _require_all(schema: dict) -> None:
    """OpenAI strict function schemas need every property listed as required (optional values are nullable)."""
    schema["required"] = list(schema.get("properties", {}))
    for prop in schema.get("properties", {}).values():
        prop.pop("default", None)


class KnowledgeArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, json_schema_extra=_require_all)
    entity: Literal["destination", "attraction"]
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)] | None
    topic: Literal["profile", "history", "operations", "other"]
    # Stage 6.23D: the assistant's own concise ENGLISH search query for destination knowledge (additive and optional; the schema
    # shows it to the model only while retrieval is enabled). The original question is never replaced; it is search input only.
    query_en: Annotated[str, StringConstraints(strip_whitespace=True, max_length=1000),
                        Field(json_schema_extra={"maxLength": 300})] | None = None


class KnowledgeSource(BaseModel):
    kind: Literal["geonames", "saved_trip_destination", "integrated_poi_catalog"]
    reference: str | None = None
    catalog_id: str | None = None
    snapshot_sha256: str | None = None
    article_id: str | None = None


class KnowledgeEntity(BaseModel):
    kind: Literal["destination", "attraction"]
    name: str
    country_code: str | None = None
    timezone: str | None = None
    category: str | None = None
    source: KnowledgeSource


class KnowledgeChoice(BaseModel):
    name: str
    distance_km: float
    category: str | None = None
    in_itinerary: bool = False


# --- Stage 6.23D: retrieved Wikivoyage evidence -------------------------------------------------------------------------
RetrievalState = Literal["passages_returned", "no_passages", "scope_unresolved", "artifacts_unavailable", "retrieval_failed",
                         "retrieval_timeout", "disabled"]


class KnowledgePassage(BaseModel):
    """One passage the assistant is allowed to cite this turn. The text is bounded, untrusted, and never serialised to clients."""
    ref: str                          # short per-passage reference the model cites (derived from the stable passage id)
    passage_id: str                   # stable chunk id
    article_title: str
    section_path: str
    source_url: str
    revision: str
    license: str
    attribution: str
    time_sensitivity: Literal["possibly_time_sensitive", "no_signal_detected", "unknown"] = "unknown"
    content_kind: str = "unknown"
    # Whether the passage text, title or section lexically mentions a place name the question asked about (None: no place name was
    # given). A lexical identity check only: it shows a passage is about the named place, never that it supports a claim.
    mentions_entity: bool | None = None
    text: str = Field(default="", repr=False)

    @field_serializer("text")
    def _hide_text(self, value: str) -> str:  # retrieved text is model input only; the API exposes citation metadata
        return ""


class KnowledgeRetrieval(BaseModel):
    state: RetrievalState
    strategy: Literal["dense", "hybrid", "lexical"] | None = None
    mode: Literal["dense", "hybrid", "lexical_only", "none"] = "none"
    degraded: bool = False
    degraded_reason: str | None = None
    query_basis: Literal["english_reformulation", "original_question"] | None = None
    reformulation: Literal["provided", "missing", "rejected"] = "missing"
    embedding: Literal["not_requested", "ok", "cache_hit", "disabled", "budget", "deadline", "auth", "rate_limited", "timeout",
                       "unavailable", "invalid_response", "turn_limit"] = "not_requested"
    embedding_requests: int = 0
    embedding_tokens: int = 0
    embedding_usd: float = 0.0
    embedding_ms: float = 0.0
    scope_ms: float = 0.0
    retrieval_ms: float = 0.0
    total_ms: float = 0.0
    scope_chunks: int = 0
    returned: int = 0
    # Kinds of current visitor information the user's message asks about (deterministic routing guard, see freshness.py).
    time_sensitive_intents: tuple[str, ...] = ()


class KnowledgeResult(BaseModel):
    tool: Literal["get_trip_knowledge"] = KNOWLEDGE_TOOL
    status: Literal["grounded", "unsupported_knowledge", "knowledge_unavailable", "source_unverified",
                    "destination_required", "ambiguous_destination", "name_required", "entity_mismatch",
                    "attraction_not_found", "ambiguous_attraction",
                    "evidence_retrieved", "evidence_insufficient", "retrieval_unavailable"]
    entity: KnowledgeEntity | None = None
    choices: tuple[KnowledgeChoice, ...] = ()
    missing_properties: tuple[str, ...] = ()
    unverified_properties: tuple[str, ...] = (
        "history", "opening_hours", "availability", "prices", "accessibility", "indoor_status",
    )
    retrieval: KnowledgeRetrieval | None = None
    passages: tuple[KnowledgePassage, ...] = ()


class CitedSource(BaseModel):
    """A source shown to the user. Every field is resolved server-side from the authorized retrieval context."""
    ref: str                          # first passage reference behind this entry
    refs: tuple[str, ...] = ()        # every cited passage merged into this entry (claim-to-passage traceability)
    title: str
    section: str | None = None
    url: str | None = None            # only validated https Wikivoyage URLs; otherwise None (shown without a link)
    revision: str
    license: str
    attribution: str
    kind: Literal["wikivoyage_snapshot"] = "wikivoyage_snapshot"
    time_sensitivity: Literal["possibly_time_sensitive", "no_signal_detected", "unknown"] = "unknown"


KnowledgeEvidenceStatus = Literal["supported", "partial", "insufficient", "unverified", "scope_unresolved", "unavailable"]


class KnowledgeAnswer(BaseModel):
    """Server-assessed standing of the answer's knowledge evidence (Stage 6.23D). Never a faithfulness guarantee."""
    evidence_status: KnowledgeEvidenceStatus
    retrieval_strategy: Literal["dense", "hybrid", "lexical"] | None = None
    retrieval_mode: Literal["dense", "hybrid", "lexical_only", "none"] = "none"
    degraded: bool = False
    sources: tuple[CitedSource, ...] = ()
    snapshot_notice: bool = True      # sources are an archived Wikivoyage snapshot, not live-verified information
    # not_applicable: no current-information question; snapshot_only: current hours/prices/booking/accessibility/weather were
    # asked about and no verified current evidence exists this turn; verified_current_available: a verified tool result exists.
    currency: Literal["not_applicable", "snapshot_only", "verified_current_available"] = "not_applicable"
