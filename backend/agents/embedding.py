"""Budget-aware query embedding for the assistant's knowledge retrieval (Stage 6.23D).

One logical embedding request per distinct English search query, sent to OpenAI `text-embedding-3-small` (the model of the stored
corpus vectors, 1536 dimensions). It is a PAID provider request: it reserves one request slot and its worst-case cost in the
request-scoped `LiveBudget` (and every parent/demo budget) before anything is sent, settles the actual token usage afterwards and
keeps the reservation when the outcome is uncertain. There is NO retry here (stricter than the assistant provider's single safe
retry), so a turn can never multiply embedding attempts. Every failure degrades to an explicitly labelled lexical retrieval; nothing
here raises into the conversation. The API key is read from the environment per call and never stored, logged or returned.
"""

import hashlib
import json
import os
from collections import OrderedDict
from dataclasses import dataclass
from time import monotonic

import httpx

from ..knowledge.config import DIMENSIONS, EMBEDDING_MODEL
from ..knowledge.dense import QueryVectorError, validate_query_vector
from .contracts import ExecutionFailure
from .provider import LiveBudget, provider_deadline, worst_case_usd

EMBEDDING_PRICE_PER_MILLION = 0.02  # USD, standard (non-batch) text-embedding-3-small price, as measured in Stage 6.23C
MAX_QUERY_BYTES = 1200            # bounds the worst-case token count (a token is at least one byte)
REQUEST_TIMEOUT_SECONDS = 6.0
MIN_REMAINING_SECONDS = 15.0       # the final answer still needs its own time after the embedding
REQUESTS_KEPT_FOR_ANSWER = 2       # one input-token count + one generation
CACHE_SIZE = 64

MAX_EMBEDDINGS_PER_TURN = 1          # new paid query embeddings per assistant turn (a repeated query is a free cache hit)

FAILURES = ("disabled", "budget", "deadline", "auth", "rate_limited", "timeout", "unavailable", "invalid_response", "turn_limit")


@dataclass(frozen=True)
class EmbeddingOutcome:
    status: str                        # "ok" | "cache_hit" | one of FAILURES
    vector: tuple[float, ...] | None = None
    requests: int = 0                  # paid requests sent by this call (0 on cache hit or refusal)
    tokens: int = 0
    usd: float = 0.0
    latency_ms: float = 0.0

    @property
    def usable(self) -> bool:
        return self.vector is not None


def query_digest(query: str) -> str:
    return hashlib.sha256(query.encode("utf-8")).hexdigest()


class QueryEmbedder:
    def __init__(self, *, transport: httpx.AsyncBaseTransport | None = None, cache_size: int = CACHE_SIZE) -> None:
        self.transport = transport
        self._cache: OrderedDict[str, tuple[float, ...]] = OrderedDict()
        self._cache_size = cache_size
        self.sent = 0  # paid requests sent by this instance (diagnostic)

    @staticmethod
    def live_allowed() -> bool:
        return os.environ.get("TRAVELMIND_AGENT_ALLOW_LIVE") == "1" and bool(os.environ.get("OPENAI_API_KEY"))

    def _remember(self, digest: str, vector: tuple[float, ...]) -> None:
        self._cache[digest] = vector
        self._cache.move_to_end(digest)
        while len(self._cache) > self._cache_size:
            self._cache.popitem(last=False)

    async def embed(self, query: str, provider: object | None) -> EmbeddingOutcome:
        """Embed one English search query for this turn. `provider` supplies the request-scoped budget and model."""
        digest = query_digest(query)
        cached = self._cache.get(digest)
        if cached is not None:
            self._cache.move_to_end(digest)
            return EmbeddingOutcome("cache_hit", cached)
        budget: LiveBudget | None = getattr(provider, "budget", None)
        if budget is None or not self.live_allowed() or not getattr(provider, "authorize_live", False):
            return EmbeddingOutcome("disabled")
        if budget.embedding_attempts >= MAX_EMBEDDINGS_PER_TURN:
            # A second distinct query in one turn would be a second paid request: refuse it before anything is reserved or sent.
            return EmbeddingOutcome("turn_limit")
        data = query.encode("utf-8")
        if not data or len(data) > MAX_QUERY_BYTES:
            return EmbeddingOutcome("invalid_response")
        worst = len(data) * EMBEDDING_PRICE_PER_MILLION / 1_000_000
        answer_reserve = worst_case_usd(getattr(provider, "model", ""), 6000, getattr(provider, "output_limit", 2400))
        remaining = budget.remaining_requests()
        usd_room = budget.remaining_usd()
        if (remaining < 1 + REQUESTS_KEPT_FOR_ANSWER or (usd_room is not None and usd_room < worst + answer_reserve)):
            return EmbeddingOutcome("budget")
        deadline = provider_deadline.get()
        left = (deadline - monotonic()) if deadline is not None else None
        if left is not None and left < MIN_REMAINING_SECONDS:
            return EmbeddingOutcome("deadline")
        timeout = REQUEST_TIMEOUT_SECONDS if left is None else min(REQUEST_TIMEOUT_SECONDS, left - MIN_REMAINING_SECONDS + 3)
        try:
            budget.reserve(generation=False)
            budget.reserve_cost(worst)
        except ExecutionFailure:  # the budget refused: nothing was sent
            return EmbeddingOutcome("budget")
        budget.embedding_attempts += 1
        key = os.environ.get("OPENAI_API_KEY", "")
        started = monotonic()
        self.sent += 1
        try:
            async with httpx.AsyncClient(
                base_url="https://api.openai.com/v1/", headers={"Authorization": f"Bearer {key}"},
                timeout=httpx.Timeout(timeout, connect=min(3.0, timeout)), follow_redirects=False, trust_env=False,
                transport=self.transport,
            ) as client:
                response = await client.post("embeddings", json={"model": EMBEDDING_MODEL, "input": query,
                                                                 "encoding_format": "float"})
        except httpx.ConnectTimeout:
            budget.release_cost(worst)  # the request never reached the provider
            return EmbeddingOutcome("timeout", requests=1, latency_ms=_ms(started))
        except (httpx.ConnectError, httpx.PoolTimeout):
            budget.release_cost(worst)
            return EmbeddingOutcome("unavailable", requests=1, latency_ms=_ms(started))
        except httpx.TimeoutException:
            return EmbeddingOutcome("timeout", requests=1, usd=worst, latency_ms=_ms(started))  # outcome unknown: reservation kept
        except httpx.HTTPError:
            return EmbeddingOutcome("unavailable", requests=1, usd=worst, latency_ms=_ms(started))
        latency = _ms(started)
        if response.status_code == 429:
            budget.release_cost(worst)
            return EmbeddingOutcome("rate_limited", requests=1, latency_ms=latency)
        if response.status_code in (401, 403):
            budget.release_cost(worst)
            return EmbeddingOutcome("auth", requests=1, latency_ms=latency)
        if response.status_code != 200 or len(response.content) > 262_144:
            return EmbeddingOutcome("unavailable", requests=1, usd=worst, latency_ms=latency)
        parsed = self._parse(response.content)
        if parsed is None:
            return EmbeddingOutcome("invalid_response", requests=1, usd=worst, latency_ms=latency)
        vector, tokens = parsed
        if tokens is None or tokens < 0 or tokens > len(data):
            return EmbeddingOutcome("invalid_response", requests=1, usd=worst, latency_ms=latency)  # keep the worst-case reservation
        actual = tokens * EMBEDDING_PRICE_PER_MILLION / 1_000_000
        budget.settle_cost(worst, actual)
        budget.note_embedding(tokens)
        self._remember(digest, vector)
        return EmbeddingOutcome("ok", vector, requests=1, tokens=tokens, usd=actual, latency_ms=latency)

    @staticmethod
    def _parse(raw: bytes) -> tuple[tuple[float, ...], int | None] | None:
        try:
            body = json.loads(raw)
            if (not isinstance(body, dict) or not str(body.get("model", "")).startswith(EMBEDDING_MODEL)
                    or not isinstance(body.get("data"), list) or len(body["data"]) != 1):
                return None
            item = body["data"][0]
            values = item["embedding"]
            if item.get("index") != 0 or not isinstance(values, list) or len(values) != DIMENSIONS:
                return None
            if any(type(value) not in (int, float) or isinstance(value, bool) for value in values):
                return None
            vector = tuple(float(value) for value in values)
            validate_query_vector(vector)  # finite and unit-normalised within the accepted tolerance
            usage = body.get("usage")
            tokens = usage.get("prompt_tokens") if isinstance(usage, dict) else None
            return vector, tokens if type(tokens) is int else None
        except (ValueError, KeyError, TypeError, QueryVectorError, RecursionError):
            return None


def _ms(started: float) -> float:
    return round((monotonic() - started) * 1000, 1)
