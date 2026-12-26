"""Knowledge retrieval settings (Stage 6.23B). Everything is opt-in: with no configuration the package does nothing.

Environment variables (all optional, all read once by ``KnowledgeSettings.from_env``):

* ``TRAVELMIND_KNOWLEDGE_ENABLED``        ``1``/``true`` to allow retrieval (default off).
* ``TRAVELMIND_KNOWLEDGE_ARTIFACT_ROOT``  directory holding ``wikivoyage-chunks-cl100k-v1``,
  ``wikivoyage-embeddings-cl100k-v1`` and ``wikivoyage-pinned-v1`` (no default: never guessed).
* ``TRAVELMIND_KNOWLEDGE_LEXICAL_DB``     the accepted ``lexical.sqlite`` (default: the in-repo accepted artifact).
* ``TRAVELMIND_KNOWLEDGE_LOOKUP_DB``      the accepted ``lookup.sqlite`` (default: the in-repo accepted artifact).
* ``TRAVELMIND_KNOWLEDGE_PILOT_VECTORS``  directory of the 787 reused pilot vectors (default: in-repo location).
* ``TRAVELMIND_KNOWLEDGE_DISTRICT_OVERLAY`` ``0`` disables the evidence-backed district-parent overlay.
* ``TRAVELMIND_KNOWLEDGE_LEXICAL_STOPWORDS`` ``1`` drops English function words from lexical queries (off by default).
"""

import os
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_LEXICAL_DB = REPO_ROOT / "evaluation" / "lexical_index" / "artifacts_v1" / "lexical.sqlite"
DEFAULT_LOOKUP_DB = REPO_ROOT / "evaluation" / "exact_retrieval" / "artifacts_v1" / "lookup.sqlite"
DEFAULT_PILOT_VECTORS = (REPO_ROOT / "evaluation" / "chunking_readiness" / "embedding_r3" / "results" / "vectors")
OVERLAY_PATH = Path(__file__).resolve().parent / "data" / "district_parent_overlay_v1.json"

# Contract of the accepted artifacts (verified against the accepted receipts at start-up).
MODEL_FINGERPRINT = "74ceec4931c8c0152f5ecf76bf0f6a049c03987e26c3dd977003f165b062227e"
EMBEDDING_MODEL = "text-embedding-3-small"
DIMENSIONS = 1536
CHUNK_COUNT = 664_983
UNIQUE_VECTORS = 661_712

TRUE = {"1", "true", "yes", "on"}


def _flag(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    return default if value is None else value.strip().lower() in TRUE


def _path(name: str, default: Path | None) -> Path | None:
    value = os.environ.get(name)
    return Path(value).expanduser().resolve() if value else default


@dataclass(frozen=True)
class KnowledgeSettings:
    enabled: bool = False
    artifact_root: Path | None = None
    lexical_db: Path = DEFAULT_LEXICAL_DB
    lookup_db: Path = DEFAULT_LOOKUP_DB
    pilot_vectors: Path = DEFAULT_PILOT_VECTORS
    district_overlay: bool = True
    overlay_path: Path = OVERLAY_PATH
    # Fusion (historical values, `evaluation/geographic_hybrid/retrieval.py` CONFIG: depth 40, RRF 60, K 10, caps 1).
    depth: int = 40
    rrf_k: int = 60
    default_limit: int = 6
    max_limit: int = 10
    max_per_parent: int = 1
    # Bounds.
    max_query_chars: int = 512
    max_passage_chars: int = 2400
    max_scope_cache: int = 8
    max_vector_bytes: int = 512 * 1024**2
    # Content policy (see eligibility.py for the evidence behind each rule).
    exclude_accommodation: bool = True
    exclude_excursion_sections: bool = True
    # Lexical stop-word removal is NOT part of the accepted retriever; it is off unless explicitly enabled.
    lexical_stopwords: bool = False

    def __post_init__(self) -> None:
        if not 1 <= self.depth <= 200 or not 1 <= self.rrf_k <= 1000:
            raise ValueError("Configure depth 1-200 and RRF constant 1-1000.")
        if not 1 <= self.default_limit <= self.max_limit <= 10 or not 1 <= self.max_per_parent <= 3:
            raise ValueError("Configure a result limit of at most 10 and at most 3 passages per parent.")
        if not 16 <= self.max_query_chars <= 2048 or not 200 <= self.max_passage_chars <= 8000:
            raise ValueError("Configure bounded query and passage lengths.")
        if not 1 <= self.max_scope_cache <= 64 or not 0 < self.max_vector_bytes <= 4 * 1024**3:
            raise ValueError("Configure bounded scope and vector caches.")

    @classmethod
    def from_env(cls) -> "KnowledgeSettings":
        return cls(
            enabled=_flag("TRAVELMIND_KNOWLEDGE_ENABLED", False),
            artifact_root=_path("TRAVELMIND_KNOWLEDGE_ARTIFACT_ROOT", None),
            lexical_db=_path("TRAVELMIND_KNOWLEDGE_LEXICAL_DB", DEFAULT_LEXICAL_DB),
            lookup_db=_path("TRAVELMIND_KNOWLEDGE_LOOKUP_DB", DEFAULT_LOOKUP_DB),
            pilot_vectors=_path("TRAVELMIND_KNOWLEDGE_PILOT_VECTORS", DEFAULT_PILOT_VECTORS),
            district_overlay=_flag("TRAVELMIND_KNOWLEDGE_DISTRICT_OVERLAY", True),
            lexical_stopwords=_flag("TRAVELMIND_KNOWLEDGE_LEXICAL_STOPWORDS", False),
        )
