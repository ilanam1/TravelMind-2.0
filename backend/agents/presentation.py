"""Presentation boundary for the assistant's own wording (Stage 6.24).

Tool results carry internal field names and codes. The model is instructed to explain them in plain language, but a model can still
copy one into an answer (Stage 6.22 live run: "best day to add" inside Hebrew and Russian replies). This module is the deterministic
backstop. It is deliberately narrow:

* only EXACT internal identifiers (snake_case tokens from a fixed registry) and, in Hebrew/Russian answers only, a few exact English
  label phrases are replaced; no other text, no numbers, no names, no Markdown, no `[n]` citation markers are touched;
* nothing is replaced when the user explicitly asks for technical details or diagnostics;
* it never invents content: each replacement is a fixed localized phrase for the same meaning.
It cannot guarantee that arbitrary model prose is free of technical wording; that remains an instruction-following property.
"""

import re

from .contracts import Language

_INDEX = {"en": 0, "he": 1, "ru": 2}

# identifier -> (en, he, ru)
IDENTIFIERS: dict[str, tuple[str, str, str]] = {
    "best_day_to_add": ("the day with the most room for another attraction", "היום עם הכי הרבה מקום לאטרקציה נוספת",
                        "день, в котором больше всего места для ещё одного места"),
    "freest_day": ("the lightest day", "היום הפנוי ביותר", "самый свободный день"),
    "busiest_day": ("the busiest day", "היום העמוס ביותר", "самый загруженный день"),
    "most_travel_day": ("the day with the most travel", "היום עם הכי הרבה נסיעות", "день с самой долгой дорогой"),
    "load_percent": ("how much of the day is planned", "כמה מהיום מתוכנן", "доля запланированного времени дня"),
    "density": ("how full the day is", "עד כמה היום עמוס", "насколько день загружен"),
    "setting_strength": ("how confident the indoor/outdoor guess is", "מידת הביטחון בהערכת מקורה/פתוח",
                         "насколько надёжна оценка «в помещении / на улице»"),
    "setting_inferred": ("an indoor/outdoor guess, not a verified fact", "הערכה של מקורה/פתוח, לא עובדה מאומתת",
                         "оценка «в помещении / на улице», а не проверенный факт"),
    "opening_status": ("opening hours status", "מצב שעות הפתיחה", "статус часов работы"),
    "action_state": ("the status of the proposal", "מצב ההצעה", "статус предложения"),
    "overview_complete": ("whether the whole itinerary was read", "האם נקרא כל המסלול", "прочитан ли весь маршрут"),
    "preview_ready": ("a proposal ready for your review", "הצעה מוכנה לבדיקה שלכם", "предложение готово к вашей проверке"),
    "proposal_ready": ("a proposal ready for your review", "הצעה מוכנה לבדיקה שלכם", "предложение готово к вашей проверке"),
    "proposal_failed": ("no proposal could be prepared", "לא ניתן היה להכין הצעה", "предложение подготовить не удалось"),
    "mandatory_poi": ("a visit marked as mandatory", "ביקור שמסומן כחובה", "посещение, отмеченное как обязательное"),
    "request_downgraded": ("a smaller change than requested", "שינוי קטן יותר מהמבוקש", "меньшее изменение, чем запрошено"),
    "infeasible_constraints": ("the constraints cannot all be met", "לא ניתן לעמוד בכל האילוצים", "все ограничения выполнить нельзя"),
    "opening_hours_not_verified": ("opening hours are not verified", "שעות הפתיחה לא אומתו", "часы работы не проверены"),
    "tight_connection": ("a tight connection between visits", "מעבר צפוף בין ביקורים", "мало времени между посещениями"),
    "overlapping_visits": ("visits that overlap", "ביקורים שחופפים", "посещения, которые пересекаются"),
    "planner_schedule_not_matched": ("the saved visits do not match the planner schedule", "הביקורים השמורים אינם תואמים ללוח התכנון",
                                     "сохранённые посещения не совпадают с расписанием планировщика"),
    "travel_time_unknown": ("travel time is unknown", "זמן הנסיעה לא ידוע", "время в пути неизвестно"),
    "missing_visit_duration": ("a visit has no known duration", "למשך ביקור אין נתון", "у посещения нет известной длительности"),
    "more_visits_than_day_maximum": ("more visits than the day allows", "יותר ביקורים ממה שהיום מאפשר",
                                     "больше посещений, чем допускает день"),
    "adverse_for_outdoor": ("bad weather for outdoor visits", "מזג אוויר לא מתאים לביקורים באוויר הפתוח",
                            "неподходящая погода для уличных мест"),
}

# Exact English label phrases that are leaked internal labels when they appear inside a Hebrew or Russian answer.
ENGLISH_LABELS: dict[str, str] = {
    "best day to add": "best_day_to_add", "freest day": "freest_day", "busiest day": "busiest_day",
    "most travel day": "most_travel_day", "load percent": "load_percent",
}

_IDENTIFIER = re.compile(r"`?(?<![A-Za-z0-9_])(" + "|".join(sorted(map(re.escape, IDENTIFIERS), key=len, reverse=True)) + r")(?![A-Za-z0-9_])`?",
                         re.IGNORECASE)
_LABEL = re.compile(r"(?<![A-Za-z])(" + "|".join(map(re.escape, ENGLISH_LABELS)) + r")(?![A-Za-z])", re.IGNORECASE)
_TECHNICAL_REQUEST = re.compile(
    r"\b(?:technical|diagnostic|debug|raw (?:data|json|output)|field names?|internal (?:name|field|code)s?|enum|json)\b"
    r"|טכני|אבחון|דיבאג|שמות שדות|ג'?ייסון|техническ|диагностик|отладк|названи\w+ пол\w+|json", re.IGNORECASE)


def asks_technical_details(text: str) -> bool:
    """True when the user explicitly asks for technical details, diagnostics or raw fields (nothing is then rewritten)."""
    return bool(_TECHNICAL_REQUEST.search(text))


def humanize_internal_terms(message: str, language: Language, *, technical: bool = False) -> str:
    if technical or not message:
        return message
    index = _INDEX[language]
    message = _IDENTIFIER.sub(lambda match: IDENTIFIERS[match.group(1).lower()][index], message)
    if language != "en":
        message = _LABEL.sub(lambda match: IDENTIFIERS[ENGLISH_LABELS[match.group(1).lower()]][index], message)
    return message
