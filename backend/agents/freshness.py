"""Deterministic freshness boundary between archived Wikivoyage knowledge and verified current visitor information (Stage 6.23D-R1).

Wikivoyage passages are a snapshot. Questions about opening hours, prices, booking, accessibility or weather are about CURRENT facts
that only `get_attraction_details` (verified facts) or `get_trip_weather` can establish. This module does not fact-check wording. It
only (1) detects, from the user's message, which kinds of current information are requested, (2) checks the typed tool results of the
turn for verified evidence of those kinds, and (3) yields the answer's `currency`. A detector miss falls back to the instruction layer;
a false positive only adds a conservative caveat. Historical dates and quantities are not touched (no number filtering).
"""

import re
from typing import Literal

from .attraction_contracts import AttractionInfoResult
from .context_contracts import WeatherResult

Intent = Literal["hours", "price", "booking", "accessibility", "weather"]
Currency = Literal["not_applicable", "snapshot_only", "verified_current_available"]

_PATTERNS: dict[str, re.Pattern] = {intent: re.compile(pattern, re.IGNORECASE) for intent, pattern in {
    "hours": (r"opening (?:hours|times)|hours of operation|\b(?:visiting|business) hours|\bopen (?:now|today|tonight|tomorrow|late)\b|"
              r"\b(?:is|are) (?:it|they|the [\w' -]{1,30}) open\b|\b(?:what time|when) (?:does|do|will) [\w' -]{1,40} (?:open|close)\b|"
              r"\bclosing time|\bclosed (?:today|now|on)\b|"
              r"שעות (?:הפתיחה|פתיחה|הפעילות|פעילות)|פתוח (?:היום|עכשיו|מחר)|האם [\w\"' -]{1,30} פתוח|מתי (?:נפתח|נסגר|נסגרת|נפתחת) (?:היום|מחר)|"
              r"часы работы|режим работы|график работы|во сколько (?:открывается|закрывается)|открыт(?:а|о|ы)? (?:сейчас|сегодня|завтра)|"
              r"работает ли"),
    "price": (r"\bprices?\b|ticket (?:price|cost)s?|admission|entry (?:fee|price)|entrance (?:fee|price)|how much (?:is|does|do|are)|"
              r"\bcost to (?:enter|visit|get in)|free (?:entry|admission)|"
              r"מחיר|כמה עולה|דמי כניסה|עלות כניסה|תעריף|"
              r"цена|цены|стоимост\w+ (?:билет|вход)|сколько стоит|входная плата|вход бесплатный"),
    "booking": (r"\b(?:book|booking|bookings|reserve|reservation|reservations|tickets?|skip.the.line|pre-?book)\b|"
                r"להזמין|הזמנה|הזמנות|כרטיס|כרטיסים|"
                r"забронировать|бронирован\w+|бронь|билет\w*|предварительн\w+ (?:заказ|запись|бронир)"),
    "accessibility": (r"wheelchair|accessib|step.free|mobility (?:impair|aid|access)|"
                      r"נגיש|כיסא גלגלים|"
                      r"доступн\w+ для|инвалидн|коляск"),
    "weather": r"\bweather\b|\bforecast\b|מזג אוויר|תחזית|\bпогод\w+|прогноз",
}.items()}

_FACT_FIELD = {"hours": "opening_hours", "price": "price", "booking": "booking", "accessibility": "accessibility"}


def current_info_intents(question: str | None) -> tuple[str, ...]:
    """Kinds of time-sensitive visitor information the user's message asks about (empty: a purely historical/general question)."""
    if not question:
        return ()
    return tuple(intent for intent, pattern in _PATTERNS.items() if pattern.search(question))


def verified_intents(results, intents: tuple[str, ...]) -> tuple[str, ...]:
    """The requested intents for which this turn holds VERIFIED evidence from the appropriate current-information tool."""
    verified: list[str] = []
    for intent in intents:
        if intent == "weather":
            ok = any(isinstance(item, WeatherResult) and item.status in {"forecast", "partial_forecast"} for item in results)
        else:
            ok = any(isinstance(item, AttractionInfoResult) and item.status == "ok"
                     and any(fact.field == _FACT_FIELD[intent] and fact.status == "verified" for fact in item.facts)
                     for item in results)
        if ok:
            verified.append(intent)
    return tuple(verified)


def currency_of(results, question: str | None) -> tuple[Currency, tuple[str, ...]]:
    """`snapshot_only` whenever a current-information question is answered without verified evidence of every requested kind."""
    intents = current_info_intents(question)
    if not intents:
        return "not_applicable", ()
    if len(verified_intents(results, intents)) == len(intents):
        return "verified_current_available", intents
    return "snapshot_only", intents
