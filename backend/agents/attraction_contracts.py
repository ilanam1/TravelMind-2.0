from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, StringConstraints

ATTRACTION_TOOL = "get_attraction_details"


class AttractionArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
    # true only when the user explicitly asks to check or refresh unknown/expired facts and live enrichment is enabled.
    refresh: bool


class AttractionFact(BaseModel):
    field: Literal["opening_hours", "price", "accessibility", "booking", "official_website", "restrictions"]
    status: Literal["verified", "unknown", "stale", "conflicting"]
    summary: str | None = None
    source_urls: tuple[str, ...] = ()
    retrieved_at: datetime | None = None
    # Stage 6.23F-R1: the earliest time the stored record is due for re-checking (its refresh_after). A card saved with an answer keeps
    # it, so a restored snapshot can show that the fact has expired without re-verifying anything. None for older results.
    valid_until: datetime | None = None
    # "semantic": read from the official page by the model and matched to the page text before being stored.
    method: Literal["pattern", "structured", "semantic"] | None = None
    # Who published the source: the operator, a public tourism authority or a ticketing partner linked from the operator.
    source_kind: Literal["operator", "tourism_authority", "ticketing"] | None = None


class AttractionChoice(BaseModel):
    name: str
    distance_km: float
    category: str | None = None
    in_itinerary: bool = False


class AttractionInfoResult(BaseModel):
    tool: Literal["get_attraction_details"] = ATTRACTION_TOOL
    status: Literal["ok", "destination_required", "ambiguous_destination", "attraction_not_found",
                    "ambiguous_attraction", "source_unverified", "unavailable"]
    name: str | None = None
    enrichment: Literal["not_requested", "disabled", "performed", "unavailable", "busy", "limit_reached",
                        "source_inaccessible"] = "not_requested"
    # With "limit_reached": which limit applied (shared budget, this user, or this attraction).
    limit_scope: Literal["global", "user", "attraction"] | None = None
    facts: tuple[AttractionFact, ...] = ()
    choices: tuple[AttractionChoice, ...] = ()
    unverified_note: Literal["Unknown values are unknown, not closed or free."] = \
        "Unknown values are unknown, not closed or free."
