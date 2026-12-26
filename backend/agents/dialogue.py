"""Server-side checks on the assistant's own words: action state, false action claims and conversational focus.

The model writes the conversational answer, but it cannot make a proposal exist by describing one. Everything that
matters for the user's trust is derived here from real tool results:

* `action_state` - none / clarification_required / proposal_ready / proposal_failed (derived from evidence only);
* `false_action_claim` - an answer that says a proposal is ready without a real one, or that a change was applied
  (the assistant can never apply anything: approval is a separate, explicit user action in the application);
* `discussed_entities` - the attractions the conversation is about, kept as small structured state so "it" and
  "the second one" survive the bounded history window.
The claim patterns are a backstop for the three supported languages; the primary control is the model's required
`proposal_claim` declaration, which is checked against the same evidence.
"""

import json
import re
from collections.abc import Iterable, Sequence
from datetime import datetime

from .attraction_contracts import AttractionInfoResult
from .context_contracts import KnowledgeResult
from .contracts import ActionState, Language, POIResult, ToolResult
from .personalization_contracts import PreferenceResult, RecommendationResult
from .replan_changes import operations
from .replan_contracts import ReplanResult, ResolvedPOIChange, ResolvedReplacement

PROPOSAL_WORDS = re.compile(r"proposal|preview|הצעה|תצוגה|предложен|предварит", re.IGNORECASE)

_PROPOSAL_CLAIM = re.compile("|".join((
    r"\b(?:i(?:'ve| have)?|i'?ll have|we(?:'ve| have))\s+(?:just\s+)?(?:prepared|created|generated|drafted|put together|made|built)\b"
    r"[^.?!\n]{0,60}\b(?:proposal|preview|revised (?:plan|itinerary)|updated (?:plan|itinerary)|new (?:plan|itinerary))",
    r"\b(?:proposal|preview)\s+(?:is\s+|are\s+)?(?:now\s+)?(?:ready|below|above|attached|shown|available for (?:your )?review)\b",
    r"\bhere(?:'s| is)\s+(?:the|a|my)\s+(?:proposal|preview|proposed)\b",
    r"\bplease\s+review\s+(?:and\s+approve\s+)?(?:the|this|my)\s+(?:proposal|preview)\b",
    r"(?:הכנתי|יצרתי|ניסחתי|הכנו|בניתי)\s+[^.?!\n]{0,40}(?:הצעה|תצוגה מקדימה|מסלול (?:מעודכן|חדש|מוצע))",
    r"(?:ההצעה|התצוגה המקדימה)\s+(?:מוכנה|למטה|למעלה|מצורפת)",
    r"הנה\s+(?:ה)?הצעה",
    r"(?:подготовил\w*|создал\w*|составил\w*|сформировал\w*)\s+[^.?!\n]{0,40}(?:предложени\w+|предварительн\w+|нов\w+ маршрут|обновл\w+ маршрут)",
    r"предложение\s+(?:готово|ниже|выше)",
)), re.IGNORECASE)

_NEGATION = re.compile(r"\b(?:not|never|no|haven'?t|hasn'?t|didn'?t|n't|cannot|can'?t|won'?t)\b|n't\s*$|(?:^|\s)(?:לא|не|ни)\s*$", re.IGNORECASE)
_APPLIED_CLAIM = re.compile("|".join((
    r"\bi(?:'ve| have)?\s+(?:just\s+)?(?:removed|added|replaced|moved|swapped|updated|changed|saved|applied|rescheduled)\b"
    r"[^.?!\n]{0,50}\b(?:itinerary|plan|schedule|day\s*\d|to day|from day)",
    r"\b(?:your |the )?(?:itinerary|plan|schedule)\s+(?:has been|was|is now)\s+(?:updated|changed|saved|modified)\b",
    r"(?:הסרתי|הוספתי|החלפתי|הזזתי|עדכנתי|שיניתי|החלתי)\s+[^.?!\n]{0,50}(?:מסלול|לו[\"״]ז|לוח זמנים|יום\s*\d|ליום|מהיום)",
    r"המסלול\s+(?:עודכן|נשמר|שונה)",
    r"(?:удалил\w*|добавил\w*|заменил\w*|перенёс\w*|перенес\w*|обновил\w*|изменил\w*)\s+[^.?!\n]{0,50}"
    r"(?:маршрут\w*|план\w*|расписани\w*|день|дня)",
    r"маршрут\s+(?:обновлён|обновлен|сохранён|сохранен|изменён|изменен)",
)), re.IGNORECASE)

NOTICES: dict[str, tuple[str, str, str]] = {
    "no_proposal": (
        "No change proposal was created, so nothing in your itinerary was changed.",
        "לא נוצרה הצעת שינוי, ולכן שום דבר במסלול שלכם לא השתנה.",
        "Предложение об изменении не создано, поэтому маршрут не изменён.",
    ),
    "not_applied": (
        "Nothing has been changed in your itinerary. A change only happens after you review a proposal and approve it.",
        "שום דבר לא שונה במסלול שלכם. שינוי מתבצע רק לאחר שתבדקו הצעה ותאשרו אותה.",
        "В маршруте ничего не изменено. Изменение происходит только после того, как вы проверите предложение и подтвердите его.",
    ),
    "ask_change": (
        "Tell me which day and attraction to change, and I will prepare a proposal for you to review.",
        "אמרו לי איזה יום ואיזו אטרקציה לשנות, ואכין הצעה לבדיקה שלכם.",
        "Скажите, какой день и какое место изменить, и я подготовлю предложение для проверки.",
    ),
}


def notice(language: Language, key: str) -> str:
    return NOTICES[key][("en", "he", "ru").index(language)]


def valid_proposal(item: ToolResult, now: datetime | None = None) -> bool:
    """One result that is a proposal the application really produced and still holds for approval (never an expired one)."""
    if isinstance(item, ReplanResult):
        if item.status != "preview_ready" or item.preview is None:
            return False
        approval = item.preview.approval
        return not (now is not None and approval is not None and approval.expires_at <= now)
    return isinstance(item, PreferenceResult) and item.status == "review_required" and item.proposal is not None


def real_proposal(results: Iterable[ToolResult], now: datetime | None = None) -> bool:
    """True only for a proposal the application really produced and holds for approval."""
    return any(valid_proposal(item, now) for item in results)


def reconcile_evidence(selected: Sequence[ToolResult], collected: Sequence[ToolResult],
                       now: datetime | None = None) -> list[ToolResult]:
    """Evidence shown for the turn once a valid proposal exists: the proposal is always shown (a model cannot hide it behind an
    earlier failed attempt) and planner attempts it superseded are not shown as separate failure cards. Traces keep every attempt."""
    valid = [item for item in collected if valid_proposal(item, now)]
    if not valid:
        return list(selected)
    final = valid[-1]
    kept = [item for item in selected if item is final or not (isinstance(item, ReplanResult) and not valid_proposal(item, now))]
    return kept if any(item is final for item in kept) else [*kept, final]


_REQUEST_KIND = {"shorten_day": "window", "change_day_start": "window", "extend_day": "window", "add_poi": "add",
                 "remove_poi": "remove", "change_pace": "pace"}


def request_kinds(tool: str, arguments: str) -> frozenset[str] | None:
    """The kinds of change a planner call asks for (window, add, remove, pace); a replacement is a remove plus an add.

    None when the arguments cannot be read (the tool then rejects them itself)."""
    if tool == "preview_trip_replan":
        return frozenset({"window"})
    try:
        edits = json.loads(arguments).get("changes")
        kinds: set[str] = set()
        for edit in edits:
            operation = edit["operation"]
            kinds |= {"add", "remove"} if operation == "replace_poi" else {_REQUEST_KIND[operation]}
        return frozenset(kinds) or None
    except (ValueError, TypeError, KeyError, AttributeError):
        return None


def downgraded(rejected: frozenset[str] | None, attempt: frozenset[str] | None) -> bool:
    """A later planner call that drops a kind of change the first rejected attempt asked for (for example a replacement
    retried as an addition only). Retrying the same request with corrected arguments is never a downgrade."""
    return rejected is not None and attempt is not None and not rejected <= attempt


def result_label(result: ToolResult) -> str | None:
    """Enum-only status label of a proposal-preparing result for traces (no names, texts or identifiers); None for other tools."""
    status = getattr(result, "status", None)
    if not isinstance(result, (ReplanResult, PreferenceResult)) or not isinstance(status, str):
        return None
    reason = getattr(result, "reason", None)
    return f"{status}/{reason}" if isinstance(reason, str) else status


def proposal_trace(collected: Sequence[ToolResult], shown: Sequence[ToolResult]) -> dict:
    """Proposal facts of a turn: attempted, failed, valid proposal created, returned to the user, approval, applied.

    An assistant turn can only prepare a proposal for approval: approval and applying are separate, explicit user actions."""
    attempts = [item for item in collected if isinstance(item, ReplanResult)
                or (isinstance(item, PreferenceResult) and item.status != "temporary")]
    created = any(valid_proposal(item) for item in collected)
    returned = real_proposal(shown)
    return {"attempted": len(attempts), "failed": sum(not valid_proposal(item) for item in attempts), "created": created,
            "returned": returned, "approval": "pending" if returned else "none", "applied": False}


def action_state(results: Sequence[ToolResult], *, clarification: bool = False, now: datetime | None = None) -> ActionState:
    if real_proposal(results, now):
        return "proposal_ready"
    plans = [item for item in results if isinstance(item, ReplanResult)]
    if any(item.status == "clarification_required" for item in plans) or (clarification and not plans):
        return "clarification_required"
    if plans:
        return "proposal_failed"
    return "none"


def false_action_claim(message: str, declared: str | None, results: Sequence[ToolResult]) -> str | None:
    """Why this answer misdescribes the action state ("proposal_claim"/"applied_claim"), or None when it is consistent."""
    ready = real_proposal(results)
    for match in _APPLIED_CLAIM.finditer(message):
        before = message[max(0, match.start() - 14):match.start()]
        if not _NEGATION.search(before) and not PROPOSAL_WORDS.search(match.group(0)):
            return "applied_claim"
    if not ready:
        if declared == "ready" or any(not _NEGATION.search(message[max(0, m.start() - 14):m.start()])
                                      for m in _PROPOSAL_CLAIM.finditer(message)):
            return "proposal_claim"
    return None


def _clip(name: str) -> str:
    return " ".join(name.replace("|", " ").split())[:60]


def discussed_entities(results: Sequence[ToolResult]) -> list[str]:
    """Attractions this turn was about, in the order shown to the user (so "the second one" can be resolved later)."""
    names: list[str] = []
    for item in results:
        if isinstance(item, AttractionInfoResult) and item.name:
            names.append(item.name)
        elif isinstance(item, KnowledgeResult) and item.entity is not None and item.entity.kind == "attraction":
            names.append(item.entity.name)
        elif isinstance(item, POIResult):
            names += [place.name for place in item.items[:5]]
        elif isinstance(item, RecommendationResult) and item.ranking is not None:
            names += [place.name for place in item.ranking.results[:5]]
        elif isinstance(item, ReplanResult) and item.preview is not None:
            for operation in operations(item.preview.change):
                if isinstance(operation, ResolvedPOIChange):
                    names.append(operation.poi.name)
                elif isinstance(operation, ResolvedReplacement):
                    names += [operation.removed.name, operation.added.name]
    seen, result = set(), []
    for name in map(_clip, names):
        if name and name.casefold() not in seen:
            seen.add(name.casefold())
            result.append(name)
    return result[:6]


def pack_entities(names: Sequence[str], limit: int = 300) -> str:
    text = " | ".join(names)
    return text[:limit].rsplit(" | ", 1)[0] if len(text) > limit else text


def unpack_entities(value: object) -> tuple[str, ...]:
    return tuple(part.strip() for part in value.split("|") if part.strip())[:6] if isinstance(value, str) else ()


def focus(history: Sequence) -> list[str]:
    """Recently discussed attractions, newest first, from structured state saved with earlier answers."""
    result: list[str] = []
    for item in reversed(history):
        for name in item.entities:
            if name.casefold() not in {existing.casefold() for existing in result}:
                result.append(name)
    return result[:6]

