"""Destination-scoped hybrid retrieval service (Stage 6.23B). Evidence only: no answer generation, no LLM, no network.

Flow: validate -> artifact check (cached) -> geographic scope (trusted GeoNames id) -> eligible scoped corpus (cached) ->
lexical channel (+ optional entity phrase channel) and dense channel (only with a valid query vector) -> RRF ->
materialise original passages -> re-validate every passage against the scope. Any failed safety re-validation returns
``retrieval_failed`` with no passages: the layer fails closed.

Future integration boundary (not implemented here): a caller that wants the dense channel obtains a query embedding of
model ``text-embedding-3-small`` through the existing budget-aware provider (counted as a paid request, within the turn
deadline, with no automatic retry) and passes it as ``RetrievalRequest.query_vector``. Without it the result is
explicitly ``degraded_lexical_only``.
"""

from time import perf_counter

from pydantic import ValidationError

from .config import KnowledgeSettings
from .contracts import (
    Admission_, Diagnostics, Freshness, Passage, RankInfo, RetrievalRequest, RetrievalResult, ScopeInfo,
)
from .corpus import CorpusCache, ScopedCorpus, build_corpus
from .dense import DenseCache, DenseIndex, QueryVectorError, build_dense, dense_search, validate_query_vector
from .eligibility import Policy, content_kind, freshness_view
from .fusion import Hit, fuse
from .lexical import lexical_search, merge_phrase_hits
from .scope import GeoResolver, ScopeResolution
from .store import ArtifactError, KnowledgeStore
from .text import terms


def _ms(start: float) -> float:
    return round((perf_counter() - start) * 1000, 3)


class KnowledgeRetriever:
    def __init__(self, settings: KnowledgeSettings | None = None) -> None:
        self.settings = settings or KnowledgeSettings.from_env()
        self.store = KnowledgeStore(self.settings)
        self.resolver = GeoResolver(self.store, self.settings)
        self.policy = Policy(self.settings.exclude_accommodation, self.settings.exclude_excursion_sections)
        self.corpora = CorpusCache(self.settings.max_scope_cache)
        self.vectors = DenseCache(self.settings.max_vector_bytes)
        self.warmed: set[tuple[str, str | None]] = set()  # destinations whose scope and vector index are already built in this process

    # ----- public API ---------------------------------------------------------------------------------------------
    def retrieve(self, request: RetrievalRequest | dict) -> RetrievalResult:
        started = perf_counter()
        diagnostics: dict = {}
        if not self.settings.enabled:
            return RetrievalResult(status="disabled", detail="Knowledge retrieval is not enabled")
        try:
            request = request if isinstance(request, RetrievalRequest) else RetrievalRequest.model_validate(request)
        except ValidationError:
            return RetrievalResult(status="invalid_input", detail="The request violates the retrieval contract")
        if len(request.query) > self.settings.max_query_chars:
            return RetrievalResult(status="invalid_input", detail="The query is longer than the configured bound")
        if not terms(request.query):
            return RetrievalResult(status="invalid_input", detail="The query has no searchable terms")
        if (request.limit or self.settings.default_limit) > self.settings.max_limit:
            return RetrievalResult(status="invalid_input", detail="The result limit exceeds the configured bound")
        try:
            report = self.store.check()
            if not report.ok:
                return RetrievalResult(status="artifacts_unavailable", detail=f"{report.code}: knowledge artifacts "
                                       "are not usable", diagnostics=Diagnostics(failure_reason=report.code))
            return self._retrieve(request, started, diagnostics)
        except ArtifactError as error:
            return RetrievalResult(status="artifacts_unavailable", detail=f"{error.code}: knowledge artifacts are "
                                   "not usable", diagnostics=Diagnostics(failure_reason=error.code,
                                                                          total_ms=_ms(started)))
        except Exception as error:   # noqa: BLE001 - fail closed; the exception type is diagnostic, text is not
            return RetrievalResult(status="retrieval_failed", detail="Retrieval failed safely; no evidence returned",
                                   diagnostics=Diagnostics(failure_reason=type(error).__name__, total_ms=_ms(started)))

    def warm(self, destination) -> bool:
        """Free, local-only warm-up (Stage 6.23E-R1): artifact check, scope, eligible corpus and vector index for a destination.

        The first retrieval of a process otherwise pays all of it inside the request deadline (Batch 1: a cold first request exceeded
        the 20 s retrieval limit). Never raises; returns whether the destination is now warm. It sends nothing to any provider."""
        try:
            if not self.store.check().ok:
                return False
            resolution = self.resolver.resolve(destination)
            if not resolution.ok:
                return False
            corpus, _ = self._corpus(resolution)
            if corpus.chunks:
                self._dense_index(resolution, corpus)
            self.warmed.add((destination.geonames_id, destination.country_code))
            return True
        except Exception:  # noqa: BLE001 - a warm-up failure only means the first request stays cold
            return False

    def prepare(self, destination) -> ScopeInfo | None:
        """Warm the scope cache for a destination (no vectors). Returns None when the scope is unusable."""
        resolution = self.resolver.resolve(destination)
        if not resolution.ok:
            return None
        return self._scope_info(self._corpus(resolution)[0])

    # ----- internals ----------------------------------------------------------------------------------------------
    def _corpus(self, resolution: ScopeResolution) -> tuple[ScopedCorpus, bool]:
        key = (resolution.geonames_id, resolution.country_code, tuple(p.page_id for p in resolution.pages))
        cached = self.corpora.get(key)
        if cached is not None:
            return cached, True
        with self.corpora.build_lock:
            cached = self.corpora.get(key)
            if cached is not None:
                return cached, True
            corpus = build_corpus(self.store, resolution, self.policy)
            self.corpora.put(key, corpus)
            return corpus, False

    @staticmethod
    def _scope_info(corpus: ScopedCorpus) -> ScopeInfo:
        resolution = corpus.resolution
        return ScopeInfo(
            geonames_id=resolution.geonames_id, country_code=resolution.country_code,
            direct_page_ids=tuple(p.page_id for p in resolution.pages if p.reason == "direct_settlement"),
            district_page_count=sum(p.reason == "district_parent" for p in resolution.pages),
            overlay_page_count=sum(p.reason == "district_parent_overlay" for p in resolution.pages),
            eligible_chunks=len(corpus.chunks), eligible_unique_inputs=len(corpus.by_input),
            excluded=dict(corpus.excluded))

    def _dense_index(self, resolution: ScopeResolution, corpus: ScopedCorpus) -> DenseIndex:
        key = (resolution.geonames_id, resolution.country_code, tuple(p.page_id for p in resolution.pages))
        index = self.vectors.get(key)
        if index is None:
            index = build_dense(self.store, corpus, max_bytes=self.settings.max_vector_bytes)
            self.vectors.put(key, index)
        return index

    def _retrieve(self, request: RetrievalRequest, started: float, _: dict) -> RetrievalResult:
        settings = self.settings
        limit = request.limit or settings.default_limit
        clock = perf_counter()
        resolution = self.resolver.resolve(request.destination)
        if not resolution.ok:
            return RetrievalResult(status="scope_unresolved", detail=resolution.detail,
                                   diagnostics=Diagnostics(scope_ms=_ms(clock), total_ms=_ms(started)))
        corpus, hit = self._corpus(resolution)
        scope = self._scope_info(corpus)
        scope_ms = _ms(clock)
        self.warmed.add((request.destination.geonames_id, request.destination.country_code))
        if not corpus.chunks:
            return RetrievalResult(status="no_evidence", scope=scope, detail="The scope has no eligible content",
                                   diagnostics=Diagnostics(scope_ms=scope_ms, scope_cache_hit=hit,
                                                           total_ms=_ms(started)))
        strategy = request.strategy or "hybrid"
        channels: dict[str, list[Hit]] = {}
        degraded_reason: str | None = None
        lexical_ms = dense_ms = 0.0
        scored = 0

        def run_lexical() -> float:
            clock = perf_counter()
            channels["lexical"] = lexical_search(self.store, corpus, request.query, depth=settings.depth,
                                                 drop_stopwords=settings.lexical_stopwords)
            if request.entity_names:
                channels["entity"] = merge_phrase_hits(
                    [lexical_search(self.store, corpus, name, depth=settings.depth, channel="entity", phrase=True)
                     for name in request.entity_names], settings.depth)
            return _ms(clock)

        def run_dense() -> tuple[float, int, str | None]:
            if request.query_vector is None:
                return 0.0, 0, "no_query_vector"
            clock = perf_counter()
            reason, count = None, 0
            try:
                vector = validate_query_vector(request.query_vector)
                index = self._dense_index(resolution, corpus)
                channels["dense"] = dense_search(index, vector, corpus, depth=settings.depth)
                count = len(index.keys)
            except QueryVectorError as error:
                reason = f"query_vector_invalid:{error.reason}"
            except ArtifactError as error:
                reason = f"dense_unavailable:{error.code}"
            return _ms(clock), count, reason

        if strategy == "hybrid":  # lexical first, then dense (the order the accepted Stage 6.23B tests rely on)
            lexical_ms = run_lexical()
            dense_ms, scored, degraded_reason = run_dense()
        elif strategy == "dense":
            dense_ms, scored, degraded_reason = run_dense()
            if "dense" not in channels:  # bounded, explicitly labelled lexical fallback
                lexical_ms = run_lexical()
        else:
            lexical_ms = run_lexical()
        clock = perf_counter()
        fused = fuse(channels, rrf_k=settings.rrf_k, limit=limit, max_per_parent=settings.max_per_parent)
        fusion_ms = _ms(clock)
        degraded = strategy != "lexical" and "dense" not in channels
        mode = ("lexical_only" if "dense" not in channels else "dense" if strategy == "dense" else "hybrid")
        base = dict(lexical_ms=lexical_ms, dense_ms=dense_ms, fusion_ms=fusion_ms, scope_ms=scope_ms,
                    scope_cache_hit=hit, lexical_candidates=len(channels.get("lexical", ())),
                    entity_candidates=len(channels.get("entity", ())),
                    dense_candidates=len(channels.get("dense", ())), dense_vectors_scored=scored,
                    degraded_reason=degraded_reason)
        if not fused:
            return RetrievalResult(status="no_evidence", mode=mode, strategy=request.strategy, degraded=degraded, scope=scope,
                                   detail="No eligible passage matched inside the verified scope",
                                   diagnostics=Diagnostics(**base, total_ms=_ms(started)))
        clock = perf_counter()
        passages = self._materialise(fused, corpus, resolution)
        base.update(materialize_ms=_ms(clock), returned=len(passages))
        return RetrievalResult(status="degraded_lexical_only" if degraded else "retrieved", mode=mode,
                               strategy=request.strategy, degraded=degraded, scope=scope, passages=tuple(passages),
                               diagnostics=Diagnostics(**base, total_ms=_ms(started)))

    def _materialise(self, fused, corpus: ScopedCorpus, resolution: ScopeResolution) -> list[Passage]:
        wanted = {}
        for item in fused:
            info = corpus.chunks.get(item.chunk_id)
            if info is None:
                raise ArtifactError("corrupt", "A ranked chunk is outside the eligible scope")
            wanted[item.chunk_id] = info.part
        rows = self.store.fetch_chunks(wanted)
        revisions = {p.page_id: p.revision for p in resolution.pages}
        passages: list[Passage] = []
        for item in fused:
            info, row = corpus.chunks[item.chunk_id], rows[item.chunk_id]
            article = row["article"]
            # Final scope re-validation, independent of the ranking path.
            if (not corpus.contains(item.chunk_id, article["page_id"]) or article["page_id"] != info.page_id
                    or article["revision"] != revisions.get(info.page_id) or row["parent_id"] != info.parent_id):
                raise ArtifactError("corrupt", "A ranked passage failed scope re-validation")
            text = row["text"]
            limit = self.settings.max_passage_chars
            lexical, entity, dense = (item.channels.get(name) for name in ("lexical", "entity", "dense"))
            passages.append(Passage(
                passage_id=item.chunk_id, parent_id=info.parent_id, article_title=article["title"],
                page_id=info.page_id, section_path=article["section_path"] or "",
                listing_name=row["listing_name"], family=row["family"], text=text[:limit],
                text_truncated=len(text) > limit, source_url=article["source_url"], revision=article["revision"],
                license=article["license"], attribution=article["attribution"],
                content_kind=content_kind(article["section_path"], row["family"]),
                freshness=Freshness(**freshness_view(row["freshness"], article["revision"],
                                                      article.get("revision_timestamp"))),
                admission=Admission_(reason=info.admission, page_id=info.page_id,
                                     page_title=corpus.page_titles[info.page_id]),
                rank=RankInfo(fusion_score=item.score, lexical_rank=lexical[0] if lexical else None,
                              lexical_score=lexical[1] if lexical else None, entity_rank=entity[0] if entity else None,
                              dense_rank=dense[0] if dense else None, dense_score=dense[1] if dense else None)))
        return passages
