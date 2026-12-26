"""Assistant-facing destination-knowledge retrieval (Stage 6.23D).

Connects the recovered `backend.knowledge` retriever to the existing `get_trip_knowledge` tool. Read-only: it never writes, never
chooses the geographic scope (the verified trip destination does), never treats retrieved text as instructions and never answers.

Strategy: `dense` by default (Stage 6.23C: highest English nDCG, Hit@10 1.000), `hybrid` and `lexical` are configurable. A dense or
hybrid request that cannot obtain a valid query vector degrades to an explicitly labelled lexical result (`degraded`), never
relabelled as semantic. The search query is the assistant's own English reformulation (`query_en`) when it passes validation;
otherwise the user's original question is used and the result says so (`query_basis`), because raw Hebrew/Russian text finds nothing
in the English lexical index.
"""

import asyncio
import hashlib
import os
import re
import threading
import unicodedata
from dataclasses import dataclass
from time import monotonic
from urllib.parse import urlsplit

from ..knowledge.config import KnowledgeSettings
from ..knowledge.contracts import DestinationIdentity, RetrievalRequest
from ..knowledge.retrieval import KnowledgeRetriever
from ..knowledge.text import terms
from .context_contracts import KnowledgeArgs, KnowledgePassage, KnowledgeResult, KnowledgeRetrieval
from .contracts import DestinationScope
from .embedding import EmbeddingOutcome, QueryEmbedder
from .freshness import current_info_intents
from .provider import provider_deadline

STRATEGIES = ("dense", "hybrid", "lexical")
CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")
GEONAMES_ID = re.compile(r"^[0-9]{1,12}$")
QUERY_MIN, QUERY_MAX = 3, 300
MIN_REMAINING_SECONDS = 15.0


@dataclass(frozen=True)
class RagSettings:
    strategy: str = "dense"
    passages: int = 6                 # passages returned to the model (the evaluation scored K=10; Hit@5 dense was 0.974)
    model_chars: int = 1500           # characters of each passage shown to the model
    timeout_seconds: float = 20.0     # per retrieval; a cold scope build can take seconds
    concurrency: int = 2

    def __post_init__(self) -> None:
        if self.strategy not in STRATEGIES or not 1 <= self.passages <= 10 or not 200 <= self.model_chars <= 2400:
            raise ValueError("Configure a supported retrieval strategy and bounded passage sizes.")

    @classmethod
    def from_env(cls, env: dict | None = None) -> "RagSettings":
        raw = ((os.environ if env is None else env).get("TRAVELMIND_KNOWLEDGE_STRATEGY") or "").strip().lower()
        return cls(strategy=raw if raw in STRATEGIES else "dense")


def clean(text: str, limit: int) -> str:
    return " ".join(CONTROL.sub(" ", text).split())[:limit]


def valid_query_en(value: str | None) -> str | None:
    """The assistant's English search query, or None when it is unusable (empty, too long/short, not English text)."""
    if value is None:
        return None
    text = CONTROL.sub(" ", value)
    text = " ".join(text.split())
    if not QUERY_MIN <= len(text) <= QUERY_MAX or len(terms(text)) < 1:
        return None
    letters = [char for char in text if char.isalpha()]
    latin = sum(1 for char in letters if char.isascii() or "\u00c0" <= char <= "\u024f")
    if len(letters) < 3 or latin / len(letters) < 0.8:  # a Hebrew/Russian "reformulation" is not an English query
        return None
    return text


def _fold(text: str) -> str:
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii").casefold()


def mentions_entity(names: tuple[str, ...], *haystack: str) -> bool | None:
    """Whether any asked-about place name occurs (accent- and case-insensitively) in the passage text, title or section.

    A name matches when ALL of its words of 3+ letters occur. None when no name was given. Lexical identity only."""
    if not names:
        return None
    text = _fold(" ".join(haystack))
    for name in names:
        words = [word for word in re.findall(r"[a-z0-9]{3,}", _fold(name))]
        if words and all(word in text for word in words):
            return True
    return False


def latin_name(value: str | None) -> str | None:
    text = clean(value or "", 100)
    letters = [char for char in text if char.isalpha()]
    return text if text and letters and all(char.isascii() or "\u00c0" <= char <= "\u024f" for char in letters) else None


def passage_ref(passage_id: str) -> str:
    return "P" + hashlib.sha256(passage_id.encode("utf-8")).hexdigest()[:10]


def safe_source_url(value: str | None) -> str | None:
    """Only https Wikivoyage URLs without credentials; anything else is shown without a link."""
    if not value or len(value) > 600 or CONTROL.search(value):
        return None
    try:
        parts = urlsplit(value)
        host = (parts.hostname or "").lower()
    except ValueError:
        return None
    if parts.scheme != "https" or parts.username or parts.password or not (host == "wikivoyage.org" or host.endswith(".wikivoyage.org")):
        return None
    return value


class KnowledgeRag:
    def __init__(self, retriever: KnowledgeRetriever, embedder: QueryEmbedder | None = None,
                 settings: RagSettings | None = None) -> None:
        self.retriever = retriever
        self.embedder = embedder or QueryEmbedder()
        self.settings = settings or RagSettings.from_env()
        self._slots = asyncio.Semaphore(self.settings.concurrency)
        self._warming: set[tuple[str, str | None]] = set()
        self._warm_lock = threading.Lock()

    @classmethod
    def from_env(cls) -> "KnowledgeRag | None":
        """None unless TRAVELMIND_KNOWLEDGE_ENABLED is on: the default application never builds a retriever."""
        settings = KnowledgeSettings.from_env()
        if not settings.enabled:
            return None
        rag = cls(KnowledgeRetriever(settings))
        threading.Thread(target=rag._check_artifacts, name="knowledge-artifact-check", daemon=True).start()
        return rag

    def _check_artifacts(self) -> None:
        """Run the one-time artifact compatibility check at start-up, off the request path (about 7 s when the files are cold)."""
        try:
            self.retriever.store.check()
        except Exception:  # noqa: BLE001 - the first request simply repeats the check
            pass

    @property
    def enabled(self) -> bool:
        return self.retriever.settings.enabled

    def prefetch(self, scope: DestinationScope | None) -> bool:
        """Start a background, local-only warm-up of the trip destination (artifact check, scope, vector index). Never blocks, never
        sends a provider request, runs once per destination and process. Returns whether a warm-up was started."""
        geonames = scope.geonameid if scope is not None else None
        if not self.enabled or not geonames or not GEONAMES_ID.fullmatch(geonames):
            return False
        country = scope.country_code if scope.country_code and re.fullmatch(r"[A-Z]{2}", scope.country_code) else None
        key = (geonames, country)
        with self._warm_lock:
            if key in self._warming or key in self.retriever.warmed:
                return False
            self._warming.add(key)
        identity = DestinationIdentity(geonames_id=geonames, country_code=country)
        threading.Thread(target=self.retriever.warm, args=(identity,), name="knowledge-warmup", daemon=True).start()
        return True

    async def search(self, scope: DestinationScope, args: KnowledgeArgs, question: str | None, provider: object | None,
                     entity_names: tuple[str, ...] = ()) -> KnowledgeResult:
        started = monotonic()
        strategy = self.settings.strategy
        info = dict(strategy=strategy, reformulation="missing" if args.query_en is None else "rejected",
                    time_sensitive_intents=current_info_intents(question))

        def done(status: str, state: str, passages: tuple[KnowledgePassage, ...] = (), **extra) -> KnowledgeResult:
            values = {**info, **extra}
            return KnowledgeResult(status=status, passages=passages, retrieval=KnowledgeRetrieval(
                state=state, returned=len(passages), total_ms=round((monotonic() - started) * 1000, 1), **values))

        if not self.enabled:
            return done("retrieval_unavailable", "disabled")
        geonames = scope.geonameid
        if not geonames or not GEONAMES_ID.fullmatch(geonames):
            return done("evidence_insufficient", "scope_unresolved")  # never guess a scope from the destination's name
        english = valid_query_en(args.query_en)
        if english is not None:
            query, basis = english, "english_reformulation"
            info["reformulation"] = "provided"
        else:
            query, basis = clean(question or "", self.retriever.settings.max_query_chars), "original_question"
        if not query or not terms(query):
            return done("evidence_insufficient", "no_passages", query_basis=basis)
        info["query_basis"] = basis
        embedding = EmbeddingOutcome("not_requested")
        vector = None
        if strategy in ("dense", "hybrid"):
            embedding = await self.embedder.embed(query, provider)
            vector = embedding.vector
        info.update(embedding=embedding.status, embedding_requests=embedding.requests, embedding_tokens=embedding.tokens,
                    embedding_usd=round(embedding.usd, 8), embedding_ms=embedding.latency_ms)
        request = RetrievalRequest(
            destination=DestinationIdentity(geonames_id=geonames, country_code=scope.country_code
                                            if scope.country_code and re.fullmatch(r"[A-Z]{2}", scope.country_code) else None),
            query=query, entity_names=tuple(entity_names[:2]), limit=self.settings.passages, query_vector=vector,
            strategy=strategy)
        deadline = provider_deadline.get()
        left = None if deadline is None else deadline - monotonic()
        timeout = self.settings.timeout_seconds if left is None else min(self.settings.timeout_seconds, left - MIN_REMAINING_SECONDS)
        if timeout < min(3.0, self.settings.timeout_seconds):
            return done("retrieval_unavailable", "retrieval_timeout")
        try:
            async with self._slots:
                result = await asyncio.wait_for(asyncio.to_thread(self.retriever.retrieve, request), timeout)
        except TimeoutError:
            # The worker thread keeps running, so the scope it is building is warm for the next request. A first request of a
            # process or destination that ends here is a cold start (Batch 1), which is reported as such, not as "nothing found".
            cold = (geonames, request.destination.country_code) not in self.retriever.warmed
            return done("retrieval_unavailable", "retrieval_timeout", **({"degraded_reason": "cold_start"} if cold else {}))
        except Exception:  # noqa: BLE001 - retrieval must never break the conversation
            return done("retrieval_unavailable", "retrieval_failed")
        d = result.diagnostics
        reason = result.diagnostics.degraded_reason
        if result.degraded and embedding.status not in ("not_requested", "ok", "cache_hit"):
            reason = f"embedding_{embedding.status}"
        info.update(mode=result.mode, degraded=result.degraded, degraded_reason=reason, scope_ms=d.scope_ms,
                    retrieval_ms=round(d.lexical_ms + d.dense_ms + d.fusion_ms + d.materialize_ms, 3),
                    scope_chunks=result.scope.eligible_chunks if result.scope else 0)
        match result.status:
            case "retrieved" | "degraded_lexical_only":
                passages = tuple(self._passage(p, entity_names) for p in result.passages)
                return done("evidence_retrieved", "passages_returned", passages)
            case "no_evidence" | "invalid_input":
                return done("evidence_insufficient", "no_passages")
            case "scope_unresolved":
                return done("evidence_insufficient", "scope_unresolved")
            case "artifacts_unavailable":
                return done("retrieval_unavailable", "artifacts_unavailable")
            case "disabled":
                return done("retrieval_unavailable", "disabled")
            case _:
                return done("retrieval_unavailable", "retrieval_failed")

    def _passage(self, p, names: tuple[str, ...] = ()) -> KnowledgePassage:
        return KnowledgePassage(
            mentions_entity=mentions_entity(names, p.article_title, p.section_path, p.text),
            ref=passage_ref(p.passage_id), passage_id=p.passage_id, article_title=clean(p.article_title, 200),
            section_path=clean(p.section_path, 300), source_url=p.source_url, revision=clean(p.revision, 80),
            license=clean(p.license, 120), attribution=clean(p.attribution, 300),
            time_sensitivity=p.freshness.time_sensitivity, content_kind=p.content_kind,
            text=clean(p.text, self.settings.model_chars))
