"""Typed contracts of the knowledge retrieval layer (Stage 6.23B).

The retrieval layer returns *evidence*, never an answer. Retrieved text is untrusted data: every passage carries
``untrusted_content=True`` and must never be interpreted as instructions by a caller.
"""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

Status = Literal[
    "retrieved",              # hybrid (lexical + dense) retrieval produced evidence
    "degraded_lexical_only",  # dense channel unavailable; evidence is lexical only (explicitly NOT hybrid)
    "no_evidence",            # infrastructure healthy, but no eligible passage matched inside the verified scope
    "scope_unresolved",       # the destination has no accepted knowledge scope; nothing was searched
    "artifacts_unavailable",  # not configured, missing, incompatible or corrupt artifacts; nothing was searched
    "invalid_input",          # the request violates the contract; nothing was searched
    "retrieval_failed",       # unexpected failure or a failed safety re-validation; nothing is returned
    "disabled",               # feature flag off
]
Mode = Literal["dense", "hybrid", "lexical_only", "none"]
Strategy = Literal["dense", "hybrid", "lexical"]
Admission = Literal["direct_settlement", "district_parent", "district_parent_overlay"]
TimeSensitivity = Literal["possibly_time_sensitive", "no_signal_detected", "unknown"]
ContentKind = Literal["history_culture", "destination_overview", "practical_transport", "practical_other", "listing"]

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class DestinationIdentity(Frozen):
    """A server-verified destination. Never built from model-generated text: the future caller passes the GeoNames
    identity of the saved trip destination. ``name`` is informational only and is never used for matching."""
    geonames_id: Annotated[str, StringConstraints(pattern=r"^[0-9]{1,12}$")]
    country_code: Annotated[str, StringConstraints(pattern=r"^[A-Z]{2}$")] | None = None
    name: Annotated[str, StringConstraints(strip_whitespace=True, max_length=120)] | None = None


class RetrievalRequest(Frozen):
    destination: DestinationIdentity
    # Search text. By design (Stage 6.23A) the future assistant supplies an English query; this layer never translates.
    query: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2048)]
    # Optional context. Not used for matching, never persisted or logged here.
    original_question: Annotated[str, StringConstraints(max_length=2000)] | None = None
    # Optional resolved entity names (attraction / neighbourhood). Adds a phrase channel; not historically validated.
    entity_names: Annotated[tuple[Annotated[str, StringConstraints(strip_whitespace=True, min_length=1,
                                                                   max_length=100)], ...], Field(max_length=2)] = ()
    limit: Annotated[int, Field(ge=1, le=10)] | None = None
    # Optional query embedding of the same model as the stored vectors (1536 floats). Validated, never fabricated.
    query_vector: Annotated[tuple[float, ...], Field(min_length=1, max_length=4096)] | None = None
    # Requested retrieval strategy (Stage 6.23D). ``None`` keeps the Stage 6.23B behaviour (hybrid with a valid vector, otherwise a
    # degraded lexical result). ``dense`` uses only the dense channel; ``lexical`` never uses a vector. A requested dense or hybrid
    # strategy without a usable vector degrades to lexical and says so (``degraded``), it is never relabelled.
    strategy: Strategy | None = None


class Freshness(Frozen):
    time_sensitivity: TimeSensitivity
    flags: tuple[str, ...] = ()
    possible_dated_numeric_claim: bool = False
    current_claim_policy: str | None = None
    independently_verified_live: Literal[False] = False
    snapshot_revision: str
    snapshot_timestamp: str | None = None


class Admission_(Frozen):
    reason: Admission
    page_id: str
    page_title: str


class RankInfo(Frozen):
    fusion_score: float
    lexical_rank: int | None = None
    lexical_score: float | None = None
    entity_rank: int | None = None
    dense_rank: int | None = None
    dense_score: float | None = None


class Passage(Frozen):
    passage_id: str                      # the stable chunk id
    parent_id: str
    article_title: str
    page_id: str
    section_path: str
    listing_name: str | None = None
    family: Literal["narrative", "listing"]
    text: str                            # original source text (bounded, never rewritten)
    text_truncated: bool = False
    source_url: str                      # pinned revision URL
    revision: str
    license: str
    attribution: str
    content_kind: ContentKind
    freshness: Freshness
    admission: Admission_
    rank: RankInfo
    untrusted_content: Literal[True] = True


class ScopeInfo(Frozen):
    geonames_id: str
    country_code: str | None = None
    direct_page_ids: tuple[str, ...] = ()
    district_page_count: int = 0
    overlay_page_count: int = 0
    eligible_chunks: int = 0
    eligible_unique_inputs: int = 0
    excluded: dict[str, int] = Field(default_factory=dict)


class Diagnostics(Frozen):
    scope_ms: float = 0.0
    scope_cache_hit: bool = False
    lexical_ms: float = 0.0
    dense_ms: float = 0.0
    fusion_ms: float = 0.0
    materialize_ms: float = 0.0
    total_ms: float = 0.0
    lexical_candidates: int = 0
    entity_candidates: int = 0
    dense_candidates: int = 0
    returned: int = 0
    dense_vectors_scored: int = 0
    degraded_reason: str | None = None
    failure_reason: str | None = None


class RetrievalResult(Frozen):
    schema_version: Literal["travelmind.knowledge-retrieval/1"] = "travelmind.knowledge-retrieval/1"
    status: Status
    mode: Mode = "none"
    strategy: Strategy | None = None      # the strategy that was requested (None: legacy hybrid-if-vector behaviour)
    degraded: bool = False
    scope: ScopeInfo | None = None
    passages: tuple[Passage, ...] = ()
    diagnostics: Diagnostics = Field(default_factory=Diagnostics)
    detail: str | None = None            # short, non-sensitive explanation of a non-success status
