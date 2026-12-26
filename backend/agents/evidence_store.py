"""Persistence contract for validated knowledge sources (Stage 6.23D-R1).

A grounded answer's source list is stored with its assistant message as ONE small versioned object under the metadata key
`knowledge`. It is built only from the server-validated `KnowledgeAnswer` (never from client or model-supplied fields), sealed with an
HMAC bound to (trip, thread, request) using a key derived from the server-side Supabase secret, and re-validated on every read:
shape, bounds, https Wikivoyage URL and signature. The database function can only bound and shape it (any authenticated caller may
invoke it for their own trip), so the signature is what stops a client from manufacturing a grounded-answer state; an object that
fails any check is dropped and nothing is displayed. Raw passage text, queries, reformulations and embeddings are never stored.
Restoring sources needs no retrieval, embedding or generation request.
"""

import hashlib
import hmac
import json

from pydantic import ValidationError

from .context_contracts import CitedSource, KnowledgeAnswer
from .knowledge_rag import safe_source_url

VERSION = 1
MAX_SOURCES = 6
MAX_BYTES = 7000  # the database function enforces 8000 characters


# ---- Stage 6.23F-R1: persistent read-only informational cards ----------------------------------------------------------------
# A small, versioned, signed envelope under the metadata key `evidence`. It stores the server-built tool results that are safe to
# show again as a frozen snapshot: attraction visitor information, weather and the itinerary overview. Cards that carry live actions
# or approval context (search, recommendations, preference and change proposals, receipts) are never stored. The envelope is sealed
# with a key and a body that carry their own purpose ("cards"), so a card signature can never validate as a knowledge-source
# object (or the reverse), and it is bound to (trip, thread, request). Restoring needs no provider, retrieval or attraction request.

CARDS_VERSION = 1
CARDS_PURPOSE = "cards"
MAX_CARDS = 3
CARDS_MAX_BYTES = 19000  # the database function enforces 24000 characters of jsonb text
CARD_TOOLS = ("get_attraction_details", "get_trip_weather", "get_current_itinerary")
_CARD_STATUSES = {"get_attraction_details": {"ok"}, "get_trip_weather": {"forecast", "partial_forecast"},
                  "get_current_itinerary": {"ok"}}
# Model-only overview fields of the itinerary result are not shown by the card and are not stored (keeps it bounded).
_CARD_EXCLUDE = {"get_current_itinerary": {"days", "basis", "summary"}}


def _card_models() -> dict:
    from .attraction_contracts import AttractionInfoResult
    from .contracts import ItineraryResult
    from .context_contracts import WeatherResult
    return {"get_attraction_details": AttractionInfoResult, "get_trip_weather": WeatherResult, "get_current_itinerary": ItineraryResult}


def card_results(results) -> list:
    """The results of a turn that may be stored: allow-listed tools with a displayable status, at most MAX_CARDS."""
    chosen = []
    for item in results or ():
        tool = getattr(item, "tool", None)
        if tool in CARD_TOOLS and getattr(item, "status", None) in _CARD_STATUSES[tool] and len(chosen) < MAX_CARDS:
            chosen.append(item)
    return chosen


def _canonical(value: dict) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


class EvidenceSigner:
    def __init__(self, secret: str | None) -> None:
        self._key = hashlib.sha256(b"travelmind-evidence-v1:" + secret.encode("utf-8")).digest() if secret else None
        # A different derived key per purpose: a card signature can never validate as a source signature, or the reverse.
        self._cards_key = hashlib.sha256(b"travelmind-cards-v1:" + secret.encode("utf-8")).digest() if secret else None

    @property
    def enabled(self) -> bool:
        return self._key is not None

    def _sign(self, body: dict, trip_id: str, thread_id: str, request_id: str) -> str:
        message = _canonical({"trip": str(trip_id), "thread": str(thread_id), "request": str(request_id).lower(), "body": body})
        return hmac.new(self._key, message, hashlib.sha256).hexdigest()  # type: ignore[arg-type]

    def seal(self, answer: KnowledgeAnswer | dict | None, *, trip_id, thread_id, request_id) -> dict | None:
        """The storable object for a validated answer, or None (signing disabled, nothing to store, or not storable)."""
        if answer is None or not self.enabled:
            return None
        try:
            model = answer if isinstance(answer, KnowledgeAnswer) else KnowledgeAnswer.model_validate(answer)
            body = {
                "v": VERSION, "status": model.evidence_status, "strategy": model.retrieval_strategy, "mode": model.retrieval_mode,
                "degraded": model.degraded, "currency": model.currency,
                "sources": [{"refs": list(item.refs)[:6], "title": item.title, "section": item.section, "url": item.url,
                             "rev": item.revision, "lic": item.license, "attr": item.attribution, "ts": item.time_sensitivity}
                            for item in model.sources[:MAX_SOURCES]],
            }
            if len(_canonical(body)) > MAX_BYTES:
                body["sources"] = body["sources"][:2]
                if len(_canonical(body)) > MAX_BYTES:
                    return None
        except (ValidationError, TypeError, ValueError):
            return None
        return body | {"sig": self._sign(body, trip_id, thread_id, request_id)}

    def open(self, raw, *, trip_id, thread_id, request_id) -> KnowledgeAnswer | None:
        """The verified answer for a stored object, or None for anything missing, malformed, oversized, forged or unsafe."""
        if not self.enabled or not isinstance(raw, dict) or request_id is None:
            return None
        try:
            body = {key: value for key, value in raw.items() if key != "sig"}
            signature = raw.get("sig")
            if (body.get("v") != VERSION or not isinstance(signature, str) or len(_canonical(body)) > MAX_BYTES + 400
                    or not hmac.compare_digest(signature, self._sign(body, trip_id, thread_id, request_id))):
                return None
            sources = []
            for item in body.get("sources", [])[:MAX_SOURCES]:
                sources.append(CitedSource(
                    ref=str(item["refs"][0]) if item.get("refs") else "P0000000000", refs=tuple(str(ref) for ref in item.get("refs", [])[:6]),
                    title=item["title"][:200], section=(item.get("section") or None) and item["section"][:300],
                    url=safe_source_url(item.get("url")), revision=item["rev"][:80], license=item["lic"][:120],
                    attribution=item["attr"][:300], time_sensitivity=item.get("ts", "unknown")))
            return KnowledgeAnswer(
                evidence_status=body["status"], retrieval_strategy=body.get("strategy"), retrieval_mode=body.get("mode", "none"),
                degraded=bool(body.get("degraded")), currency=body.get("currency", "not_applicable"), sources=tuple(sources))
        except (ValidationError, KeyError, TypeError, ValueError, IndexError, AttributeError):
            return None

    # Stage 6.23F-R1: persistent read-only informational cards (see the module notes below the class).
    def _sign_cards(self, body: dict, trip_id, thread_id, request_id) -> str:
        message = _canonical({"purpose": CARDS_PURPOSE, "trip": str(trip_id), "thread": str(thread_id),
                              "request": str(request_id).lower(), "body": body})
        return hmac.new(self._cards_key, message, hashlib.sha256).hexdigest()  # type: ignore[arg-type]

    def seal_cards(self, results, *, trip_id, thread_id, request_id) -> dict | None:
        """The storable envelope for the card-eligible results of a turn, or None (signing disabled or nothing storable)."""
        if self._cards_key is None:
            return None
        try:
            cards = [{"tool": item.tool, "data": item.model_dump(mode="json", exclude=_CARD_EXCLUDE.get(item.tool))}
                     for item in card_results(results)]
            body = {"v": CARDS_VERSION, "purpose": CARDS_PURPOSE, "cards": cards}
            while cards and len(_canonical(body)) > CARDS_MAX_BYTES:
                cards.pop()                  # never truncate a card: drop the last one that does not fit
            if not cards:
                return None
        except (ValidationError, TypeError, ValueError, AttributeError):
            return None
        return body | {"sig": self._sign_cards(body, trip_id, thread_id, request_id)}

    def open_cards(self, raw, *, trip_id, thread_id, request_id) -> list:
        """Verified, re-validated result models for a stored envelope, or [] for anything missing, forged, misplaced or malformed."""
        if self._cards_key is None or not isinstance(raw, dict) or request_id is None:
            return []
        try:
            body = {key: value for key, value in raw.items() if key != "sig"}
            signature = raw.get("sig")
            if (body.get("v") != CARDS_VERSION or body.get("purpose") != CARDS_PURPOSE or not isinstance(signature, str)
                    or len(_canonical(body)) > CARDS_MAX_BYTES + 400 or not isinstance(body.get("cards"), list)
                    or not hmac.compare_digest(signature, self._sign_cards(body, trip_id, thread_id, request_id))):
                return []
            models, restored = _card_models(), []
            for card in body["cards"][:MAX_CARDS]:
                tool = card.get("tool")
                if tool not in CARD_TOOLS:
                    continue
                try:
                    model = models[tool].model_validate(card["data"])
                except (ValidationError, KeyError, TypeError, ValueError):
                    continue                 # a card that no longer matches its contract is skipped, never repaired
                if getattr(model, "status", None) in _CARD_STATUSES[tool]:
                    restored.append(model)
            return restored
        except (TypeError, ValueError, AttributeError):
            return []
