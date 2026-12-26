import asyncio
import json
import logging
import os
import re
import unicodedata
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from time import monotonic
from typing import Literal, TypedDict
from uuid import UUID, uuid4

from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime
from langsmith import tracing_context
from pydantic import ValidationError

from ..planning.models import destination_zone
from ..supabase import SupabaseError, SupabaseSession
from .contracts import (
    CONVERSATIONAL_LIMITS, AgentRequest, AgentResponse, ExecutionContext, ExecutionFailure, ExecutionLimits,
    ExecutionTrace, HistoryMessage, ItineraryResult, Language, ModelDecision, Outcome, POIResult, ToolCall,
    ToolResult, ToolTrace, conversational_mode, turn_provider, turn_question,
)
from .attraction_contracts import AttractionInfoResult
from .context_agents import destination_timezone
from .conversations import ConversationStore
from .presentation import asks_technical_details, humanize_internal_terms
from .dialogue import (
    action_state as derive_action_state, discussed_entities, downgraded, false_action_claim, focus, notice, pack_entities,
    proposal_trace, real_proposal, reconcile_evidence, request_kinds, result_label,
)
from .language import reply_matches, resolve_reply_language
from .context_contracts import CONTEXT_TOOLS, KNOWLEDGE_TOOL, KnowledgeArgs, KnowledgeResult, WeatherResult
from .context_rendering import context_message, render_knowledge, render_weather
from .knowledge_evidence import (
    assemble, authorized_passages, model_view, problem as knowledge_problem, render_citations, retrieval_state, trace_entries,
)
from .provider import (
    ModelProvider, ModelRequest, ModelResponse, ProviderTurn, ToolExchange, provider_deadline, select_evidence,
)
from .tracing import TraceSink, build_record, knowledge_trace
from .personalization_contracts import PERSONALIZATION_TOOLS, PreferenceResult, RecommendationResult
from .privacy import redact_credentials
from .itinerary_overview import overview_view
from .setting import setting_hint, weather_assessment
from .weather_advice import applies as weather_pair, weather_outdoor_advice
from .replan_changes import operations
from .replan_contracts import REPLAN_TOOLS, ReplanResult, ResolvedPace, ResolvedPOIChange, ResolvedReplacement, ResolvedShortenDay
from .tools import TripTools, display_text, load_context

logger = logging.getLogger(__name__)
TERMINAL_READ_TOOLS = PERSONALIZATION_TOOLS | CONTEXT_TOOLS

HISTORICAL_FACT = re.compile(
    r"\b(?:who (?:designed|built|founded|commissioned|was the (?:architect|founder) of)|"
    r"(?:when|(?:in )?what year) (?:was|were|did)\b[^?!.;]{0,90}\b"
    r"(?:built|founded|constructed|designed|commissioned|open(?:ed)?)|"
    r"מי (?:תכנן|עיצב|בנה|ייסד|היה האדריכל)|(?:מתי|באיזו שנה) (?:נבנה|נבנתה|נוסד|נוסדה|הוקם|הוקמה|תוכנן|תוכננה)|"
    r"кто (?:спроектировал\w*|построил\w*|основал\w*|был архитектором)|"
    r"(?:когда|в каком году)\b[^?!.;]{0,90}\b(?:построен\w*|основан\w*|спроектирован\w*))\b",
    re.IGNORECASE,
)
SEPARATE_ACTION = re.compile(
    r"(?:^|[.?!;]\s*|[, ]\s*(?:and|then|also|וגם|ואז|и|затем|также)\s+)"
    r"(?:please\s+|בבקשה\s+|пожалуйста[, ]+)?"
    r"(?:show|list|display|find|recommend|save|change|move|add|remove|replan|"
    r"הצג\w*|תראה|תראי|המלץ\w*|שמור\w*|שנה\w*|מצא\w*|"
    r"покажи\w*|перечисли\w*|найди\w*|порекомендуй\w*|измени\w*|сохрани\w*)\b",
    re.IGNORECASE,
)
SEPARATE_QUESTION = re.compile(
    r"(?:\b(?:itinerary|schedule|route|маршрут\w*|расписание|מסלול|לו[״\"]ז)\b|"
    r"[.?!;]|\b(?:and|then|also|וגם|ואז|и|затем|также)\b)", re.IGNORECASE,
)


def historical_request_decision(message: str) -> ModelDecision | None:
    historical = HISTORICAL_FACT.search(message)
    if historical is None:
        return None
    # An action must start its own clause. “Show who built…”, for example, is just a fact request.
    independent = any(
        SEPARATE_QUESTION.search(message[action.end():historical.start()])
        if action.end() <= historical.start()
        else action.start() >= historical.end()
        for action in SEPARATE_ACTION.finditer(message)
    )
    return ModelDecision(decision="clarify_mixed_request" if independent else "unsupported_knowledge", evidence=[])

MESSAGES = {
    "clarify_request": ("Would you like to see the current itinerary or find places to visit?",
                        "להציג את המסלול הנוכחי או לחפש מקומות לביקור?",
                        "Показать текущий маршрут или поискать места для посещения?"),
    "clarify_destination": ("Which saved trip destination do you mean? A single resolved destination is needed for search.",
                            "לאיזה יעד שמור בטיול הכוונה? לחיפוש נדרש יעד אחד שזוהה.",
                            "Какой сохранённый пункт поездки вы имеете в виду? Для поиска нужен один определённый пункт."),
    "clarify_location": ("Do you mean places near your saved trip destination?",
                         "האם הכוונה למקומות ליד היעד השמור בטיול?",
                         "Вы имеете в виду места рядом с сохранённым пунктом поездки?"),
    "unsupported": ("I can show the itinerary, find places near the saved destination, or preview changes to day times, named attractions or pace.",
                    "אפשר להציג את המסלול, לחפש מקומות ליד היעד השמור או להציע שינויים בשעות, באתרים מסוימים או בקצב הטיול.",
                    "Я могу показать маршрут, найти места рядом с сохранённым пунктом поездки или предложить изменения времени, конкретных мест и темпа."),
    "no_active_itinerary": ("This trip has no active itinerary.", "אין לטיול הזה מסלול פעיל.",
                            "У этой поездки нет активного маршрута."),
    "no_items": ("The active itinerary has no saved visits.", "אין ביקורים שמורים במסלול הפעיל.",
                 "В активном маршруте нет сохранённых посещений."),
    "itinerary": ("Active itinerary, version {number}", "מסלול פעיל, גרסה {number}", "Активный маршрут, версия {number}"),
    "truncated": ("Showing the first {count} visits.", "מוצגים {count} הביקורים הראשונים.",
                  "Показаны первые {count} посещений."),
    "poi": ("Catalog places near {destination}", "מקומות בקטלוג ליד {destination}",
            "Места из каталога рядом с {destination}"),
    "no_matches": ("No matching catalog places near {destination}.", "לא נמצאו מקומות מתאימים בקטלוג ליד {destination}.",
                   "В каталоге нет подходящих мест рядом с {destination}."),
    "provider_unavailable": ("The trip assistant is currently unavailable.", "עוזר הטיולים אינו זמין כרגע.",
                             "Помощник по поездкам сейчас недоступен."),
    "timeout": ("The trip assistant ran out of time.", "תם הזמן שהוקצה לעוזר הטיולים.",
                "Время ожидания ответа истекло."),
    "stale_itinerary": ("The active itinerary changed. Please ask again.", "המסלול הפעיל השתנה. יש לשלוח את הבקשה שוב.",
                        "Активный маршрут изменился. Повторите запрос."),
    "failure": ("The trip assistant could not complete this request.", "עוזר הטיולים לא הצליח להשלים את הבקשה.",
                "Помощник по поездкам не смог выполнить запрос."),
    "clarify_replan": ("Which trip day, local time or attraction should change?",
                       "איזה יום, איזו שעה מקומית או איזה אתר תרצו לשנות?",
                       "Какой день, местное время или место нужно изменить?"),
    "clarify_preference": ("Should I prepare a change for your global preferences, this trip, or this request only?",
                           "להכין שינוי להעדפות הכלליות, לטיול הזה או לבקשה הזו בלבד?",
                           "Подготовить изменение для всех поездок, для этой поездки или только для этого запроса?"),
    "preview_notice": (
        "This is a proposal only. Nothing is saved or changed until you review it and approve it explicitly.",
        "זו הצעה בלבד. שום דבר לא נשמר ולא משתנה עד שתבדקו ותאשרו אותה במפורש.",
        "Это только предложение. Ничего не сохранено и не изменено, пока вы не проверите его и явно не подтвердите.",
    ),
    "clarify_mixed_request": (
        "Please send each action as a separate request.",
        "שלחו כל פעולה בבקשה נפרדת.",
        "Отправьте отдельный запрос на каждое действие.",
    ),
    "unsupported_preference": (
        "I can propose changes to supported attraction interests. The requested saved setting is unavailable in chat.",
        "אפשר להציע שינויים בתחומי עניין נתמכים. ההגדרה השמורה שביקשתם אינה זמינה בצ׳אט.",
        "Можно предложить изменения поддерживаемых интересов. Запрошенная настройка недоступна в чате.",
    ),
    "unsupported_recommendation": (
        "The catalog cannot apply the requested condition. Opening hours, availability, prices and accessibility are unverified.",
        "אי אפשר להחיל את התנאי המבוקש בקטלוג. שעות פתיחה, זמינות, מחירים ונגישות לא אומתו.",
        "Каталог не позволяет применить запрошенное условие. Часы работы, доступность, цены и безбарьерность не проверены.",
    ),
    "preference_review": ("Review the proposed {scope} interest changes before saving.",
                          "בדקו את השינויים המוצעים בתחומי העניין ({scope}) לפני השמירה.",
                          "Проверьте предлагаемые изменения интересов ({scope}) перед сохранением."),
    "temporary": ("Interests interpreted for this request only.", "תחומי עניין לבקשה הזו בלבד.",
                  "Интересы учтены только для этого запроса."),
    "preferences_unchanged": ("Those settings already match your saved preferences.",
                              "ההגדרות האלו כבר תואמות להעדפות השמורות.",
                              "Эти настройки уже совпадают с сохранёнными предпочтениями."),
    "trip_not_draft": ("Trip interests can be updated while the trip is a draft.",
                       "אפשר לעדכן תחומי עניין של טיול כשהטיול במצב טיוטה.",
                       "Интересы поездки можно менять, пока поездка находится в черновике."),
    "global": ("global", "כלליות", "для всех поездок"),
    "trip": ("trip", "לטיול הזה", "для этой поездки"),
    "ranked_near": ("Recommendations near {destination}", "המלצות ליד {destination}",
                    "Рекомендации рядом с {destination}"),
    "distance_ranked": ("Results are ranked by distance because the catalog has insufficient matching interest evidence.",
                        "התוצאות מדורגות לפי מרחק מכיוון שאין בקטלוג מספיק מידע על התאמה לתחומי העניין.",
                        "Места отсортированы по расстоянию, поскольку в каталоге недостаточно сведений о совпадении интересов."),
    "unmatched_interests": ("The candidate pool had no catalog evidence for {interests}.",
                            "במקומות שנבדקו לא נמצא מידע מתאים על {interests}.",
                            "В рассмотренных местах нет сведений для интересов {interests}."),
    "learned": ("learned from ratings", "נלמד מהדירוגים", "по вашим оценкам"),
    "unverified_facts": ("Opening hours, availability, prices and accessibility are unverified.",
                         "שעות פתיחה, זמינות, מחירים ונגישות לא אומתו.",
                         "Часы работы, доступность мест, цены и безбарьерность не проверены."),
    "replan_ready": (
        "Preview only. Day {day} ({date}) would end by {end}, with {before} → {after} visits on that day. "
        "All mandatory attractions are included. The optimizer recalculated the full trip. Explicit approval is required.",
        "תצוגה מקדימה בלבד. יום {day} ({date}) יסתיים עד {end}, ומספר הביקורים בו ישתנה מ־{before} ל־{after}. "
        "כל אטרקציות החובה נכללות. המסלול כולו חושב מחדש ונדרש אישור מפורש.",
        "Предварительный вариант. День {day} ({date}) завершится к {end}. Число посещений изменится с {before} до {after}. "
        "Все обязательные места сохранены. Маршрут пересчитан на всю поездку. Требуется явное подтверждение.",
    ),
    "other_days_changed": ("Other days with schedule changes include {dates}.",
                           "ימים נוספים שבהם השתנה לוח הזמנים הם {dates}.",
                           "Расписание изменилось и в другие даты ({dates})."),
    "replan_estimates": ("Travel times or visit durations may be estimates. Opening hours may be unverified.",
                         "זמני הנסיעה או משכי הביקור עשויים להיות משוערים, ושעות הפתיחה עשויות להיות לא מאומתות.",
                         "Время в пути или длительность посещений могут быть оценочными, а часы работы — непроверенными."),
    "unsupported_snapshot": ("The active itinerary does not have a usable approved planning snapshot.",
                             "למסלול הפעיל אין תמונת תכנון מאושרת שניתן להשתמש בה.",
                             "У активного маршрута нет пригодного утверждённого снимка плана."),
    "infeasible_constraints": ("The planner could not fit the mandatory visits and constraints into the revised windows.",
                               "לא ניתן לשבץ את ביקורי החובה ואת יתר האילוצים בחלונות הזמן המעודכנים.",
                               "Планировщик не смог разместить обязательные посещения с учётом ограничений в новых интервалах."),
    "planning_unavailable": ("A validated replan preview is unavailable for these inputs.",
                             "אין תצוגה מקדימה מאומתת לתכנון מחדש עבור הנתונים האלה.",
                             "Для этих исходных данных нет проверенного предварительного варианта."),
    "day_unavailable": ("That date is outside the approved planning days.", "התאריך הזה אינו בין ימי התכנון המאושרים.",
                        "Эта дата не входит в утверждённые дни плана."),
    "not_shorter": ("Choose a time earlier than the planned end of that day.", "יש לבחור שעה מוקדמת משעת הסיום של היום.",
                    "Выберите время раньше запланированного окончания дня."),
    "day_start_conflict": ("The new end time must be after the day starts.", "שעת הסיום החדשה חייבת להיות אחרי תחילת היום.",
                           "Новое время окончания должно быть позже начала дня."),
    "break_conflict": ("The new day window conflicts with a fixed break.", "חלון השעות החדש מתנגש עם הפסקה קבועה.",
                       "Новое расписание дня конфликтует с фиксированным перерывом."),
    "identity_unavailable": ("The planner could not reconcile the saved and candidate attraction identities safely.",
                             "לא ניתן להתאים בבטחה בין האטרקציות השמורות לאטרקציות בתצוגה המקדימה.",
                             "Не удалось надёжно сопоставить места в сохранённом и новом плане."),
    "destination_changed": ("The verified destination no longer matches the approved snapshot.",
                           "היעד המאומת כבר אינו תואם את תמונת התכנון המאושרת.",
                           "Проверенный пункт назначения больше не совпадает с утверждённым снимком плана."),
    "planning_busy": ("The planner is busy. Please try again shortly.", "שירות התכנון עסוק כרגע. אפשר לנסות שוב בעוד רגע.",
                     "Планировщик занят. Повторите запрос чуть позже."),
    "changes_ready": ("Preview only. The optimizer recalculated the full trip. Explicit approval is required.",
                      "תצוגה מקדימה בלבד. המסלול כולו חושב מחדש ונדרש אישור מפורש.",
                      "Предварительный вариант. Маршрут пересчитан на всю поездку. Требуется явное подтверждение."),
    "window_edit": ("Day {day} ({date}), local window {start}–{end}.", "יום {day} ({date}), השעות המקומיות {start}–{end}.",
                   "День {day} ({date}), местное время {start}–{end}."),
    "add_edit": ("Required addition · {name}", "אתר חובה שנוסף · {name}", "Добавлено обязательное место · {name}"),
    "remove_edit": ("Removed from the plan · {name}", "הוסר מהמסלול · {name}", "Убрано из маршрута · {name}"),
    "replace_edit": ("{old} replaced by required visit {new}", "{old} הוחלף בביקור חובה ב־{new}",
                     "Вместо {old} запланировано обязательное посещение {new}"),
    "pace_edit": ("Pace · {pace}. The visit count depends on the schedule and constraints.",
                  "קצב · {pace}. מספר הביקורים תלוי בלוח הזמנים ובאילוצים.",
                  "Темп · {pace}. Число посещений зависит от расписания и ограничений."),
    "relaxed": ("relaxed", "נינוח", "спокойный"),
    "moderate": ("moderate", "מתון", "умеренный"),
    "intensive": ("intensive", "אינטנסיבי", "интенсивный"),
    "changed_dates": ("Additional schedule changes · {dates}", "שינויים נוספים בלוח הזמנים · {dates}",
                      "Дополнительные изменения расписания · {dates}"),
    "ambiguous_poi": ("Which attraction did you mean?", "לאיזה אתר התכוונתם?", "Какое место вы имели в виду?"),
    "poi_not_found": ("I could not find a matching attraction within the requested itinerary or trip scope.",
                      "לא נמצא אתר מתאים במסלול או באזור החיפוש של הטיול.",
                      "Подходящее место в маршруте или в пределах поездки не найдено."),
    "name_replacement": ("Please name the replacement attraction.", "יש לציין את שם האתר החלופי.",
                          "Укажите название места для замены."),
    "mandatory_poi": ("This visit is marked as mandatory, so I did not remove or replace it and nothing was changed. "
                      "It can be swapped only after it is no longer mandatory in the trip plan.",
                      "הביקור הזה מסומן כביקור חובה, ולכן לא הסרתי ולא החלפתי אותו ושום דבר לא השתנה. "
                      "אפשר להחליף אותו רק לאחר שהוא כבר לא מסומן כחובה בתכנון הטיול.",
                      "Это посещение отмечено как обязательное, поэтому я не стал его убирать или заменять; ничего не изменено. "
                      "Заменить его можно только после того, как оно перестанет быть обязательным в плане поездки."),
    "request_downgraded": ("I did not prepare a smaller change than the one you asked for. Nothing was changed; tell me if you "
                           "want a different change instead.",
                           "לא הכנתי שינוי קטן יותר מזה שביקשתם. שום דבר לא השתנה; אפשר לבקש שינוי אחר במקום.",
                           "Я не стал готовить меньшее изменение, чем вы просили. Ничего не изменено; скажите, если нужно другое изменение."),
    "conflicting_changes": ("These edits conflict. Submit one compatible set of changes.",
                            "השינויים מתנגשים. יש לשלוח קבוצת שינויים תואמת אחת.",
                            "Изменения конфликтуют. Укажите один совместимый набор изменений."),
    "conflicting_day_selectors": ("The day references point to different days. Which day should I change?",
                                  "פרטי היום מצביעים על ימים שונים. איזה יום לשנות?",
                                  "Указаны разные дни. Какой день нужно изменить?"),
    "candidate_capacity": ("The requested edits exceed the saved planning limits.", "השינויים חורגים ממגבלות התכנון השמורות.",
                            "Изменения выходят за сохранённые ограничения планирования."),
    "localized_unsupported": ("This planner can preview a full-trip change. Keeping other days fixed is currently unavailable.",
                              "אפשר להציע שינוי למסלול כולו. שמירה על יתר הימים ללא שינוי אינה זמינה כרגע.",
                              "Можно пересчитать всю поездку. Сохранение других дней без изменений пока недоступно."),
    "day_assignment_unsupported": ("Attraction edits are available across the trip. Assigning an attraction to a specific day is unavailable.",
                                   "אפשר לשנות אתרים ברמת הטיול. שיבוץ אתר ביום מסוים אינו זמין.",
                                   "Места можно менять в рамках поездки. Закрепление места за конкретным днём недоступно."),
    "operation_not_satisfied": ("The candidate did not satisfy the requested attraction change.",
                                "המסלול המוצע לא עמד בשינוי האתר שהתבקש.", "Вариант не выполнил запрошенное изменение места."),
    "not_longer": ("Choose a time later than the planned end of that day.", "יש לבחור שעה מאוחרת משעת הסיום השמורה.",
                   "Выберите время позже запланированного окончания дня."),
    "unchanged": ("That setting or attraction is already in the plan.", "השעה, הקצב או האתר כבר כלולים בתכנון.",
                  "Этот параметр или место уже есть в плане."),
}


def language_for(text: str, previous: Language | None = None) -> Language:
    """Dominant script by word, so a Hebrew sentence with long Latin place names stays Hebrew.

    Text without any letters (or a tie with no Hebrew) falls back to the conversation's previous language."""
    words = {"he": 0, "ru": 0, "en": 0}
    for word in re.findall(r"[^\W\d_]+", text):
        script = unicodedata.name(word[0], "").split(" ", 1)[0]
        if script == "HEBREW":
            words["he"] += 1
        elif script == "CYRILLIC":
            words["ru"] += 1
        elif script == "LATIN":
            words["en"] += 1
    if not any(words.values()):
        return previous or "en"
    if words["he"] and words["he"] >= max(words["en"], words["ru"]):
        return "he"
    if words["ru"] and words["ru"] >= words["en"]:
        return "ru"
    return "en"


def message_for(locale: Language, key: str, **values: str | int) -> str:
    if key not in MESSAGES:
        return context_message(locale, {
            "clarify_weather_date": "invalid_weather_day", "clarify_weather_timezone": "timezone_required",
            "clarify_knowledge_entity": "name_required",
        }.get(key, key), **values)
    return MESSAGES[key][("en", "he", "ru").index(locale)].format(**values)


def render_replan(locale: Language, result: ReplanResult) -> str:
    preview = result.preview
    if preview is None:
        reason = result.reason or ("clarify_replan" if result.status == "clarification_required" else result.status)
        if reason == "day_or_time_needed":
            reason = "clarify_replan"
        lines = [message_for(locale, reason)]
        for choice in result.choices:
            label = display_text(choice.name)
            if choice.date:
                label += f" · {choice.date}"
            if choice.distance_km is not None:
                label += f" · {choice.distance_km:.2f} km"
            lines.append(label)
        return "\n".join(lines)
    by_date = {day.date: day for day in preview.diff.days}
    change = preview.change
    if isinstance(change, ResolvedShortenDay):
        day = by_date[change.date]
        lines = [message_for(locale, "replan_ready", day=change.day_number, date=day.date.isoformat(),
                             end=day.after.window_end, before=day.before.visit_count, after=day.after.visit_count)]
    else:
        lines = [message_for(locale, "changes_ready")]
        rendered_dates = set()
        for item in operations(change):
            if isinstance(item, ResolvedPOIChange):
                lines.append(message_for(locale, "add_edit" if item.operation == "add_poi" else "remove_edit",
                                         name=display_text(item.poi.name)))
            elif isinstance(item, ResolvedReplacement):
                lines.append(message_for(locale, "replace_edit", old=display_text(item.removed.name),
                                         new=display_text(item.added.name)))
            elif isinstance(item, ResolvedPace):
                lines.append(message_for(locale, "pace_edit", pace=message_for(locale, item.pace.value)))
            elif item.date not in rendered_dates:
                rendered_dates.add(item.date)
                day = by_date[item.date]
                lines.append(message_for(locale, "window_edit", day=item.day_number, date=day.date.isoformat(),
                                         start=day.after.window_start, end=day.after.window_end))
    if preview.diff.other_changed_dates:
        key = "other_days_changed" if isinstance(change, ResolvedShortenDay) else "changed_dates"
        lines.append(message_for(locale, key, dates=", ".join(day.isoformat() for day in preview.diff.other_changed_dates)))
    if preview.candidate.outcome != "feasible":
        lines.append(message_for(locale, "replan_estimates"))
    return "\n".join(lines)


def render_evidence(locale: Language, result: ToolResult) -> str:
    if isinstance(result, AttractionInfoResult):
        lines = [result.name or message_for(locale, "unverified_facts")]
        lines += [f"{fact.field}: {fact.summary or fact.status} ({fact.status})" for fact in result.facts]
        return "\n".join(lines)
    if isinstance(result, WeatherResult):
        return render_weather(locale, result)
    if isinstance(result, KnowledgeResult):
        return render_knowledge(locale, result)
    if isinstance(result, ReplanResult):
        return render_replan(locale, result)
    if isinstance(result, PreferenceResult):
        if result.proposal is not None:
            proposal = result.proposal
            lines = [message_for(locale, "preference_review", scope=message_for(locale, proposal.scope))]
            for choice in result.interpreted:
                before = proposal.before.get(choice.interest, "–")
                after = proposal.after.get(choice.interest, "–")
                lines.append(f"{choice.interest} · {before} → {after}")
            return "\n".join(lines)
        if result.status == "temporary":
            choices = ", ".join(f"{item.interest} ({item.level})" for item in result.interpreted)
            return f"{message_for(locale, 'temporary')}\n{choices}"
        return message_for(locale, "preferences_unchanged" if result.status == "unchanged" else result.status)
    if isinstance(result, RecommendationResult):
        if result.ranking is None:
            return message_for(locale, "clarify_destination")
        if not result.ranking.results:
            return message_for(locale, "no_matches", destination=display_text(result.destination))
        lines = [message_for(locale, "ranked_near", destination=display_text(result.destination))]
        for item in result.ranking.results:
            matches = ", ".join(
                f"{match.interest} ({message_for(locale, 'learned')})" if match.preference_origin == "learned"
                else str(match.interest) for match in item.matched_interests
            )
            match_text = f" · {matches}" if matches else ""
            lines.append(f"{display_text(item.name)} · {item.distance_km:.2f} km{match_text}")
        if not result.ranking.personalization_applied:
            lines.append(message_for(locale, "distance_ranked"))
        if result.ranking.unsupported_interests:
            lines.append(message_for(locale, "unmatched_interests",
                                     interests=", ".join(result.ranking.unsupported_interests)))
        lines.append(message_for(locale, "unverified_facts"))
        return "\n".join(lines)
    if isinstance(result, ItineraryResult):
        if result.status == "no_active_itinerary":
            return message_for(locale, result.status)
        if not result.items:
            return message_for(locale, "no_items")
        lines = [message_for(locale, "itinerary", number=result.version_number)]
        for item in result.items:
            start = f" {item.planned_start:%H:%M}" if item.planned_start else ""
            lines.append(f"{item.date}{start} · {item.name}")
        if result.truncated:
            lines.append(message_for(locale, "truncated", count=len(result.items)))
    else:
        if result.status == "destination_required":
            return message_for(locale, "clarify_destination")
        if result.status == "no_matches":
            return message_for(locale, "no_matches", destination=result.destination)
        lines = [message_for(locale, "poi", destination=result.destination), *(item.name for item in result.items)]
    return "\n".join(lines)


CHANGE_REQUEST = re.compile(
    r"\b(replace|swap|exchange|substitute|change|remove|drop|delete|add|move)\b|חליפ|חליף|החלפ|תסיר|להסיר|תוריד|להוריד|תוסי[פף]|להוסי[פף]|"
    r"הוסי[פף]|תעביר|להעביר|замен|смен|убер|удал|добав|перенес|поменя", re.IGNORECASE)
WEATHER_REQUEST = re.compile(r"weather|rain|forecast|outdoor|indoor|גשם|תחזית|מזג|מקורה|מקורים|מקורות|בחוץ|дожд|погод|прогноз|помещени|улиц",
                             re.IGNORECASE)
FALLBACK_FAILED = {
    "en": "I could not finish this request, and I did not change anything in your itinerary. Please try rephrasing it, for example "
          "with the attraction names and the date.",
    "he": "לא הצלחתי להשלים את הבקשה, ולא שיניתי דבר במסלול שלכם. אפשר לנסח אותה מחדש, למשל עם שמות האטרקציות והתאריך.",
    "ru": "Мне не удалось выполнить этот запрос, и я ничего не изменил в вашем маршруте. Попробуйте переформулировать его, "
          "например с названиями мест и датой.",
}


def fallback_message(locale: Language, results: Sequence[ToolResult], question: str) -> str:
    """Wording when the model could not finish but verified tool results exist: relevant, short and honest.

    A trip-wide weather question gets the deterministic outdoor advice; a change request never ends in a raw itinerary list (which
    looks like an answer); other results are shown as the fixed text of their tool."""
    pair = weather_pair(results)
    if pair is not None and (WEATHER_REQUEST.search(question) or not CHANGE_REQUEST.search(question)):
        return weather_outdoor_advice(locale, *pair)
    shown = [result for result in results if not isinstance(result, ItineraryResult)]
    if not shown:
        if CHANGE_REQUEST.search(question):
            return FALLBACK_FAILED[locale]
        shown = list(results)
    return "\n\n".join(render_evidence(locale, result) for result in shown)


def fallback_evidence(results: Sequence[ToolResult]) -> list[ToolResult]:
    """Evidence cards that accompany the fallback text: not the whole itinerary when other results answer the question."""
    others = [result for result in results if not isinstance(result, ItineraryResult)]
    return list(others or results)


def evidence_view(result: ToolResult, destination: str | None = None) -> dict:
    """Compact, id-free projection of a tool result for the model. Tool output remains untrusted data."""
    if isinstance(result, ReplanResult):
        return {"tool": result.tool, "status": result.status, "reason": result.reason,
                "summary": render_replan("en", result)}
    if isinstance(result, RecommendationResult):
        view = {"tool": result.tool, "status": result.status, "summary": render_evidence("en", result)}
        if result.ranking is not None:
            view["places"] = [{"name": display_text(item.name), "category": item.category,
                               **{key: value for key, value in setting_hint(item.name, item.category).items()
                                  if key != "evidence"}}
                              for item in result.ranking.results]
        return view
    if isinstance(result, PreferenceResult):
        return {"tool": result.tool, "status": result.status, "summary": render_evidence("en", result)}
    if isinstance(result, ItineraryResult):
        if result.days and result.summary is not None:
            return {"tool": result.tool, "status": result.status, "version_number": result.version_number,
                    "timezone": result.timezone, "truncated": not result.overview_complete,
                    "basis": result.basis.model_dump(mode="json") if result.basis else None,
                    **overview_view(result.days, result.summary, result.overview_complete)}
        view = result.model_dump(mode="json", exclude={"version_id": True, "days": True, "summary": True, "basis": True,
                                                       "items": {"__all__": {"id", "poi_id"}}})
        view["items"] = [item | {"setting_hint": setting_hint(item["name"])} for item in view["items"]]
        return view
    if isinstance(result, POIResult):
        view = result.model_dump(mode="json", exclude={"items": {"__all__": {"poi_id"}}})
        view["items"] = [item | {"setting_hint": setting_hint(item["name"], item.get("category"))} for item in view["items"]]
        return view
    if isinstance(result, WeatherResult):
        view = result.model_dump(mode="json", exclude={"source", "source_url", "units"})
        view["days"] = [day | {"assessment": weather_assessment(source)} for day, source in zip(view["days"], result.days, strict=True)]
        return view
    if isinstance(result, KnowledgeResult):
        if result.retrieval is not None:
            return model_view(result, destination)
        return result.model_dump(mode="json", exclude={"entity": {"source"}, "retrieval": True, "passages": True})
    return result.model_dump(mode="json")


def compact_tools(trace: ExecutionTrace) -> str:
    """`name:status:ms` list stored with the reply (an existing allow-listed metadata key; no payloads)."""
    return ",".join(f"{item.name or 'unknown'}:{item.failure or 'ok'}:{item.duration_ms}" for item in trace.tools)[:400]


def conversational_outcome(final: ModelDecision, evidence: list[ToolResult],
                           now: datetime | None = None) -> tuple[Outcome, str | None]:
    if final.decision != "use_results":
        return ("unsupported" if final.decision.startswith("unsupported") else "clarification"), final.decision
    # Stage 6.24: the outcome follows the FINAL state of the requested change, not the first planner call. A valid proposal wins
    # over earlier recoverable failures; without one, the last planner result decides. An invalid or expired "preview" is a failure.
    if real_proposal(evidence, now):
        return "preview", None
    plans = [result for result in evidence if isinstance(result, ReplanResult)]
    # a refused downgrade is the server's refusal, not the planner's answer: the planner's own last result still decides
    plans = [result for result in plans if result.reason != "request_downgraded"] or plans
    if plans:
        result = plans[-1]
        if result.status == "clarification_required":
            return "clarification", "clarify_replan"
        return ("unsupported", None) if result.status in {"unsupported_snapshot", "unsupported_change"} else ("failed", None)
    named = [result for result in evidence if isinstance(result, (KnowledgeResult, AttractionInfoResult))]
    if named and not any(result.status in {"grounded", "ok"} for result in named) and any(
            result.status in {"ambiguous_attraction", "entity_mismatch", "name_required"} for result in named):
        return "clarification", "clarify_knowledge_entity"  # the question to the user is part of the conversation
    return "answered", None


@dataclass
class Execution:
    session: SupabaseSession = field(repr=False)
    request: AgentRequest = field(repr=False)
    context: ExecutionContext = field(repr=False)
    trace: ExecutionTrace
    provider: ModelProvider = field(repr=False)
    exchanges: list[ToolExchange] = field(default_factory=list, repr=False)
    conversational: bool = False
    limits: ExecutionLimits = field(default_factory=ExecutionLimits)
    history: tuple[HistoryMessage, ...] = field(default=(), repr=False)
    seen: dict = field(default_factory=dict, repr=False)
    reply_language: Language = "en"
    # Kinds of change of the first rejected planner attempt of this turn (Stage 6.24 downgrade guard).
    rejected_kinds: frozenset[str] | None = None


class State(TypedDict):
    turn: ProviderTurn | None
    terminal: ToolResult | None


class Orchestrator:
    def __init__(
        self, provider: ModelProvider, tools: TripTools, limits: ExecutionLimits | None = None, *,
        provider_factory: Callable[[], ModelProvider] | None = None,
        conversations: ConversationStore | None = None, now: Callable[[], datetime] = lambda: datetime.now(UTC),
        trace_sink: TraceSink | None = None,
    ) -> None:
        self.trace_sink = trace_sink
        self.provider = provider
        self.provider_factory = provider_factory
        self.tools = tools
        self.explicit_limits = limits
        self.conversations = conversations
        self.now = now
        self._inflight: set[tuple[UUID, str]] = set()
        workflow = StateGraph(State, context_schema=Execution)
        workflow.add_node("model", self._model)
        workflow.add_node("tools", self._tools)
        workflow.add_edge(START, "model")
        workflow.add_conditional_edges("model", self._next)
        workflow.add_conditional_edges("tools", self._after_tools)
        self.graph = workflow.compile()

    def limits_for(self, conversational: bool) -> ExecutionLimits:
        return self.explicit_limits or (CONVERSATIONAL_LIMITS if conversational else ExecutionLimits())

    @staticmethod
    def _next(state: State) -> Literal["tools", "__end__"]:
        return "tools" if state["turn"].calls else END

    @staticmethod
    def _after_tools(state: State) -> Literal["model", "__end__"]:
        return END if state["terminal"] is not None or state["turn"].decision is not None else "model"

    async def _model(self, state: State, runtime: Runtime[Execution]) -> State:
        run = runtime.context
        if run.trace.model_calls >= run.limits.model_calls:
            raise ExecutionFailure("execution_budget")
        run.trace.model_calls += 1
        request = self._request(run, self.tools.definitions())
        reply = await run.provider.respond(request)
        message = request.message
        if not isinstance(reply, ModelResponse) or not isinstance(reply.turn, ProviderTurn):
            raise ExecutionFailure("invalid_model_output")
        return self._accept(run, reply, message)

    def _request(self, run: Execution, tools: list[dict], correction: dict | None = None) -> ModelRequest:
        trip = run.context.trip
        summary = {
            "start_date": trip.start_date.isoformat() if trip.start_date else None,
            "end_date": trip.end_date.isoformat() if trip.end_date else None,
            "itinerary_status": "active" if trip.active_version else "no_active_itinerary",
            "destination": {
                "status": trip.destination_status,
                "name": display_text(trip.destination.name) if trip.destination else None,
                "country_code": trip.destination.country_code if trip.destination else None,
            },
        }
        token = run.session.client.headers.get("Authorization", "").partition(" ")[2]
        key = os.environ.get("OPENAI_API_KEY", "")
        message = redact_credentials(run.request.message, token, key)
        history: tuple[HistoryMessage, ...] = ()
        if run.conversational:
            summary |= self._conversation_summary(run)
            history = tuple(HistoryMessage(item.role, redact_credentials(item.content, token, key), item.language,
                                           item.entities, item.action_state) for item in run.history)
            if run.trace.model_calls >= run.limits.model_calls:
                tools = []  # the last permitted model call must answer
        return ModelRequest(message, summary, tools, tuple(run.exchanges), history, run.conversational,
                            run.reply_language if run.conversational else None, correction)

    def _accept(self, run: Execution, reply: ModelResponse, message: str) -> dict:
        if reply.usage:
            run.trace.usage.append(reply.usage)
        turn = reply.turn
        if turn.calls:
            if turn.decision is not None or any(not isinstance(call, ToolCall) for call in turn.calls):
                raise ExecutionFailure("invalid_model_output")
            call_ids = [call.id for exchange in run.exchanges for call in exchange.turn.calls]
            call_ids.extend(call.id for call in turn.calls)
            if len(set(call_ids)) != len(call_ids):
                raise ExecutionFailure("invalid_model_output")
        elif not isinstance(turn.decision, ModelDecision):
            raise ExecutionFailure("invalid_model_output")
        decision = None if run.conversational else historical_request_decision(message)
        if decision:
            # Preserve the typed unsupported-history route and its grounded limitation.
            supported_route = False
            if len(turn.calls) == 1 and turn.calls[0].name == KNOWLEDGE_TOOL:
                try:
                    supported_route = KnowledgeArgs.model_validate_json(turn.calls[0].arguments).topic == "history"
                except ValidationError:
                    pass
            if decision.decision == "clarify_mixed_request" or not supported_route:
                turn = ProviderTurn(decision=decision)
        return {"turn": turn}

    def _stored_cards(self, trip_id, thread_id, request, meta) -> list:
        opener = getattr(self.conversations, "open_evidence", None)
        if opener is None or request.client_request_id is None:
            return []
        return opener(meta.get("evidence"), trip_id=trip_id, thread_id=thread_id, request_id=request.client_request_id.lower())

    def _stored_knowledge(self, trip_id, thread_id, request, meta):
        opener = getattr(self.conversations, "open_knowledge", None)
        if opener is None or request.client_request_id is None:
            return None
        return opener(meta.get("knowledge"), trip_id=trip_id, thread_id=thread_id, request_id=request.client_request_id.lower())

    async def _checked(self, run: Execution, final: ModelDecision, evidence: list[ToolResult],
                       language: Language) -> tuple[ModelDecision, list[ToolResult]]:
        """Verify the written answer against the server's decisions; ask for ONE corrected draft when it does not match.

        Checked: the reply language, a claimed proposal without a real one, a claimed applied change. When the correction
        is not possible or still wrong, the caller falls back to deterministic wording (language) or an honest notice (claims)."""
        everything = [result for exchange in run.exchanges for result in exchange.results]
        problem = self._problem(final, evidence, language, everything)
        if problem is None or run.trace.model_calls >= run.limits.model_calls:
            return self._fallback(final, evidence, language, problem), evidence
        run.trace.model_calls += 1
        try:
            reply = await run.provider.respond(self._request(run, [], {
                "problem": problem, "required_language": language, "proposal_exists": bool(real_proposal(evidence)),
                "rejected_draft": final.message[:1200],
                **({"allowed_citations": sorted(authorized_passages(everything))} if retrieval_state(everything) else {}),
                "instruction": "Rewrite the answer without the problem. Keep the same facts. Do not claim a proposal or applied "
                               "change that no tool result of this turn produced. Write only in the required language."
                               + (" Cite only refs listed in allowed_citations and set evidence_status truthfully: insufficient "
                                  "when the passages do not support the answer." if retrieval_state(everything) else "")}))
        except ExecutionFailure:
            return self._fallback(final, evidence, language, problem), evidence
        draft = reply.turn.decision if isinstance(reply, ModelResponse) and isinstance(reply.turn, ProviderTurn) else None
        if isinstance(reply, ModelResponse) and reply.usage:
            run.trace.usage.append(reply.usage)
        if (draft is None or draft.decision != "use_results" or not draft.message
                or self._problem(draft, evidence, language, everything) is not None):
            return self._fallback(final, evidence, language, problem), evidence
        return draft.model_copy(update={"evidence": final.evidence}), evidence

    @staticmethod
    def _problem(final: ModelDecision, evidence: list[ToolResult], language: Language, everything: list | None = None) -> str | None:
        if final.message and not reply_matches(final.message, language):
            return "wrong_language"
        if final.decision == "use_results" and final.message:
            return false_action_claim(final.message, final.proposal_claim, evidence) or knowledge_problem(final, everything or [])
        return None

    @staticmethod
    def _fallback(final: ModelDecision, evidence: list[ToolResult], language: Language, problem: str | None) -> ModelDecision:
        if problem != "wrong_language":
            return final  # claims are handled by an explicit notice appended to the answer
        text = "\n\n".join(render_evidence(language, result) for result in evidence) if evidence else ""
        return final.model_copy(update={"message": text or message_for(language, "failure"), "language": language,
                                        "knowledge_basis": "evidence" if evidence else "none", "proposal_claim": "none"})

    def _conversation_summary(self, run: Execution) -> dict:
        trip = run.context.trip
        zone = destination_timezone(trip.destination) if trip.destination else None
        today = self.now().astimezone(destination_zone(zone)).date() if zone else None
        day_number = None
        if today and trip.start_date and trip.end_date and trip.start_date <= today <= trip.end_date:
            day_number = (today - trip.start_date).days + 1
        recent = [item.action_state for item in run.history if item.role == "assistant" and item.action_state]
        return {"timezone": zone, "local_today": today.isoformat() if today else None, "trip_day_today": day_number,
                "active_itinerary_version": trip.active_version.version_number if trip.active_version else None,
                "reply_language": run.reply_language, "recently_discussed": focus(run.history),
                "last_proposal_state": recent[-1] if recent else "none"}

    async def _conversational_tools(self, state: State, run: Execution) -> dict:
        turn = state["turn"]
        keys = []
        for call in turn.calls:
            try:
                canonical = json.dumps(json.loads(call.arguments), sort_keys=True)
            except ValueError:
                canonical = call.arguments
            keys.append((call.name, canonical))
        to_run: dict[tuple, int] = {}
        for index, key in enumerate(keys):
            if key not in run.seen:
                to_run.setdefault(key, index)  # identical calls are executed once and the result is reused
        indexes = list(to_run.values())
        if (run.trace.tool_calls + len(indexes) > run.limits.tool_calls
                or (indexes and run.trace.model_calls >= run.limits.model_calls)):
            raise ExecutionFailure("execution_budget")
        # One ready proposal per request; a preview that needed clarification or was unsupported may be corrected (max 3 tries).
        replans = sum(item.name in REPLAN_TOOLS for item in run.trace.tools) + sum(
            turn.calls[index].name in REPLAN_TOOLS for index in indexes)
        ready = any(isinstance(result, ReplanResult) and result.status == "preview_ready" for result in run.seen.values())
        if replans > 3 or (ready and any(turn.calls[index].name in REPLAN_TOOLS for index in indexes)):
            raise ExecutionFailure("invalid_model_output")

        async def invoke(index: int) -> ToolResult:
            call = turn.calls[index]
            run.trace.tool_calls += 1
            trace = ToolTrace(name=call.name if call.name in self.tools.registry else None)
            run.trace.tools.append(trace)
            start = monotonic()
            try:
                if call.name in REPLAN_TOOLS:
                    kinds = request_kinds(call.name, call.arguments)
                    if downgraded(run.rejected_kinds, kinds):
                        # A replacement that failed must not silently become an addition only (or any smaller change): the
                        # planner is not asked, the answer explains, and the user decides. Nothing is changed.
                        blocked = ReplanResult(tool=call.name, status="invalid_change", reason="request_downgraded")
                        trace.result = result_label(blocked)
                        return blocked
                result = await self.tools.invoke(run.session, run.context, call)
                trace.result = result_label(result)
                if call.name in REPLAN_TOOLS and run.rejected_kinds is None and not real_proposal([result], self.now()):
                    run.rejected_kinds = request_kinds(call.name, call.arguments)
                return result
            except ExecutionFailure as exc:
                trace.failure = exc.code
                raise
            except asyncio.CancelledError:
                trace.failure = "execution_timeout"
                raise
            finally:
                trace.duration_ms = round((monotonic() - start) * 1000)

        reads = [index for index in indexes if turn.calls[index].name not in REPLAN_TOOLS]
        writes = [index for index in indexes if turn.calls[index].name in REPLAN_TOOLS]
        outputs = await asyncio.gather(*(invoke(index) for index in reads), return_exceptions=True)
        for output in outputs:
            if isinstance(output, BaseException):
                raise output
        for index, output in zip(reads, outputs, strict=True):
            run.seen[keys[index]] = output
        for index in writes:  # state-preparing previews run sequentially and only after the reads succeeded
            run.seen[keys[index]] = await invoke(index)
        results = tuple(run.seen[key] for key in keys)
        destination = display_text(run.context.trip.destination.name) if run.context.trip.destination else None
        run.exchanges.append(ToolExchange(turn, results, tuple(evidence_view(result, destination) for result in results)))
        return {}

    async def _tools(self, state: State, runtime: Runtime[Execution]) -> dict:
        run = runtime.context
        turn = state["turn"]
        if run.conversational:
            return await self._conversational_tools(state, run)
        terminal_read = any(call.name in TERMINAL_READ_TOOLS and call.name in self.tools.registry
                            for call in turn.calls)
        if terminal_read and (len(turn.calls) != 1 or run.exchanges):
            return {"turn": ProviderTurn(decision=ModelDecision(decision="clarify_mixed_request", evidence=[]))}
        atomic_preview = (len(turn.calls) == 1 and turn.calls[0].name == "preview_trip_changes"
                          and all(tool.name == "get_current_itinerary" for tool in run.trace.tools))
        if (run.trace.tool_calls + len(turn.calls) > run.limits.tool_calls
                or (not (atomic_preview or terminal_read) and run.trace.model_calls >= run.limits.model_calls)):
            raise ExecutionFailure("execution_budget")
        if sum(call.name in REPLAN_TOOLS for call in (*run.trace.tools, *turn.calls)) > 1:
            raise ExecutionFailure("invalid_model_output")
        results = []
        for call in turn.calls:
            run.trace.tool_calls += 1
            trace = ToolTrace(name=call.name if call.name in self.tools.registry else None)
            run.trace.tools.append(trace)
            start = monotonic()
            try:
                result = await self.tools.invoke(run.session, run.context, call)
                trace.result = result_label(result)
            except ExecutionFailure as exc:
                trace.failure = exc.code
                raise
            except asyncio.CancelledError:
                trace.failure = "execution_timeout"
                raise
            finally:
                trace.duration_ms = round((monotonic() - start) * 1000)
            results.append(result)
        run.exchanges.append(ToolExchange(turn, tuple(results)))
        if atomic_preview and isinstance(results[0], ReplanResult):
            return {"terminal": results[0]}
        if terminal_read:
            return {"terminal": results[0]}
        return {}

    def _record(self, session: SupabaseSession, trip_id: UUID, request_id: UUID, thread_id: str | None,
                trace: ExecutionTrace, started_at: datetime, outcome: str, code: str | None, action: str, language: str,
                provider: ModelProvider | None, retry_start: int, api_start: int, knowledge=None,
                collected: Sequence[ToolResult] = (), shown: Sequence[ToolResult] = ()) -> None:
        """Best-effort structured trace of the finished turn (identifiers, counts, durations, estimated cost; no content)."""
        if self.trace_sink is None:
            return
        try:
            retries = list(getattr(provider, "retry_log", ()))[retry_start:]
            proposal = proposal_trace(collected, shown)
            api = getattr(getattr(provider, "budget", None), "api_requests", None)
            self.trace_sink.write(build_record(
                trace_id=request_id, trip_id=trip_id, user_id=session.user.id, thread_id=thread_id, trace=trace,
                reasoning=getattr(provider, "reasoning", None), started_at=started_at, outcome=outcome, code=code,
                action_state=action, language=language, retries=retries,
                provider_requests=api - api_start if isinstance(api, int) else None,
                proposal_created=proposal["created"], proposal=proposal,
                knowledge=knowledge_trace(trace, knowledge)))
        except Exception:  # noqa: BLE001 - tracing must never affect the answer
            logger.warning("agent trace not recorded request_id=%s", request_id)

    def record_blocked(self, session: SupabaseSession, trip_id: UUID) -> None:
        """A turn refused before it started because the demo allowance or spending cap is used up."""
        self._record(session, trip_id, uuid4(), None, ExecutionTrace(), datetime.now(UTC), "failed", "execution_budget",
                     "none", "en", None, 0, 0)

    async def chat(self, session: SupabaseSession, trip_id: UUID, request: AgentRequest) -> AgentResponse:
        started = monotonic()
        started_at = datetime.now(UTC)
        request_id = uuid4()
        retry_start = api_start = 0
        locale = required = resolve_reply_language(request.message)[0]
        trace = ExecutionTrace(model=self.provider.model)
        outcome: Outcome = "failed"
        code = None
        evidence = []
        thread_id = message_id = knowledge_basis = None
        knowledge = None
        composed = False
        action = "none"
        entities = ""
        run = None
        inflight = None
        persisted = self.conversations is not None and request.client_request_id is not None

        async def store_reply() -> None:
            """Save the reply shown to the user (answers, clarifications, previews, evidence fallbacks) after its question."""
            nonlocal message_id
            if thread_id is None or not persisted:
                return
            try:
                stored = await self.conversations.finish_turn(
                    session, trip_id, UUID(thread_id), request.client_request_id.lower(), message,
                    {"outcome": outcome, "language": locale, "code": code, "composed": composed,
                     "knowledge_basis": knowledge_basis, "status": action, "entities": entities,
                     "knowledge": knowledge.model_dump(mode="json") if knowledge is not None else None,
                     "evidence": evidence,
                     "model_calls": trace.model_calls, "tool_calls": trace.tool_calls, "tools": compact_tools(trace)})
                message_id = str(stored.id) if stored else None
            except SupabaseError as exc:
                if exc.status == 401:
                    raise
                logger.warning("conversation reply not stored request_id=%s code=%s", request_id, exc.code)

        try:
            async with asyncio.timeout(self.explicit_limits.timeout_seconds if self.explicit_limits
                                       else CONVERSATIONAL_LIMITS.timeout_seconds) as deadline:
                context = await load_context(session, trip_id, request_id, self.tools.destinations)
                history: tuple[HistoryMessage, ...] = ()
                if persisted:
                    inflight = (session.user.id, request.client_request_id.lower())
                    if inflight in self._inflight:
                        raise SupabaseError(409, "request_in_progress", "This message is already being processed.")
                    self._inflight.add(inflight)
                    try:
                        turn_ref = await self.conversations.begin_turn(
                            session, trip_id, request.thread_id, request.client_request_id.lower(), request.message)
                    except SupabaseError as exc:
                        if exc.code != "conversation_unavailable":
                            raise
                        # Storage is unavailable (for example the migration is not installed): answer without saving.
                        logger.warning("conversation storage unavailable request_id=%s", request_id)
                        persisted, turn_ref = False, None
                    else:
                        thread_id = str(turn_ref.thread_id)
                if persisted:
                    if turn_ref.replay and turn_ref.reply is not None:
                        meta = turn_ref.reply.get("metadata") or {}
                        replay_language = meta.get("language") if meta.get("language") in ("en", "he", "ru") else locale
                        replay_outcome = meta.get("outcome") if meta.get("outcome") in (
                            "answered", "preview", "clarification", "unsupported", "failed") else "answered"
                        return AgentResponse(
                            request_id=request_id, outcome=replay_outcome, language=replay_language,
                            message=turn_ref.reply["content"], trace=trace, thread_id=thread_id,
                            message_id=str(turn_ref.reply["id"]), composed=bool(meta.get("composed")), replayed=True,
                            # the state stored with the original answer (a replay must not report a prepared proposal as "none")
                            action_state=meta.get("status") if meta.get("status") in (
                                "none", "clarification_required", "proposal_ready", "proposal_failed") else "none",
                            knowledge_basis=meta.get("knowledge_basis") if meta.get("knowledge_basis") in (
                                "evidence", "general", "mixed", "none") else None,
                            # restored from the verified stored object: no retrieval, embedding or generation request
                            knowledge=self._stored_knowledge(trip_id, turn_ref.thread_id, request, meta),
                            # the saved read-only cards, verified; no tool, attraction or provider request is made
                            evidence=self._stored_cards(trip_id, turn_ref.thread_id, request, meta))
                    if not turn_ref.created_thread:
                        try:
                            history = await self.conversations.history(session, trip_id, turn_ref.thread_id,
                                                                       turn_ref.user_seq)
                        except SupabaseError as exc:
                            if exc.status == 401:
                                raise
                            history = ()
                    locale = required = resolve_reply_language(request.message, history)[0]
                provider = self.provider_factory() if self.provider_factory is not None else self.provider
                trace.model = provider.model
                retry_start = len(getattr(provider, "retry_log", ()))
                api_start = getattr(getattr(provider, "budget", None), "api_requests", 0)
                conversational = bool(getattr(provider, "conversational", False))
                limits = self.limits_for(conversational)
                deadline.reschedule(asyncio.get_running_loop().time() + limits.timeout_seconds)
                run = Execution(session, request, context, trace, provider, conversational=conversational,
                                limits=limits, history=history, reply_language=required)
                mode = conversational_mode.set(conversational)
                budget_token = provider_deadline.set(monotonic() + limits.timeout_seconds)
                key_text = os.environ.get("OPENAI_API_KEY", "")
                question_token = turn_question.set(redact_credentials(
                    request.message, session.client.headers.get("Authorization", "").partition(" ")[2], key_text))
                provider_token = turn_provider.set(provider)
                if conversational:
                    self.tools.prefetch_knowledge(context.trip)
                try:
                    with tracing_context(enabled=False):
                        state = await self.graph.ainvoke({"turn": None, "terminal": None}, context=run)
                finally:
                    conversational_mode.reset(mode)
                    provider_deadline.reset(budget_token)
                    turn_question.reset(question_token)
                    turn_provider.reset(provider_token)
                if conversational:
                    final = state["turn"].decision
                    evidence = reconcile_evidence(select_evidence(final, tuple(run.exchanges)),
                                                  [r for exchange in run.exchanges for r in exchange.results], self.now())
                    if final.decision == "clarify_destination" and context.trip.destination_status == "verified":
                        raise ExecutionFailure("invalid_model_output")
                    locale = required  # the server decides the reply language; the model only follows it
                    final, evidence = await self._checked(run, final, evidence, locale)
                    outcome, code = conversational_outcome(final, evidence, self.now())
                    # internal field names that leaked into the answer become plain wording (never when diagnostics were requested)
                    message = humanize_internal_terms(final.message.strip(), locale, technical=asks_technical_details(request.message))
                    claim = false_action_claim(message, final.proposal_claim, evidence)
                    if claim:
                        # The correction did not remove the false claim: replace the whole answer with authoritative wording.
                        message = "\n\n".join((notice(locale, "not_applied" if claim == "applied_claim" else "no_proposal"),
                                                notice(locale, "ask_change")))
                        code = code or "proposal_not_created"
                        final = final.model_copy(update={"knowledge_basis": "none", "proposal_claim": "none"})
                    if outcome == "preview":
                        message += "\n\n" + message_for(locale, "preview_notice")
                    composed, knowledge_basis = not claim, final.knowledge_basis
                    if not claim and final.decision == "use_results":
                        knowledge, basis = assemble(final, [r for exchange in run.exchanges for r in exchange.results],
                                                    request.message)
                        if basis is not None:
                            knowledge_basis = basis
                        if knowledge is not None:
                            # internal passage refs never reach the user: they become [n] for the validated sources, or vanish
                            message = render_citations(message, knowledge.sources)
                        if knowledge is not None and knowledge.evidence_status == "unverified":
                            # Grounding was claimed but could not be validated (even after the bounded repair). The draft cannot be
                            # split safely into supported and unsupported parts, so it is withdrawn: it must not stay in the
                            # conversation looking authoritative. Evidence cards of other tools (itinerary, weather) still show.
                            message = context_message(locale, "unverified_fallback")
                            knowledge_basis = "none"
                        elif knowledge is not None and knowledge.currency == "snapshot_only":
                            message += "\n\n" + context_message(locale, "snapshot_caveat")
                    action = derive_action_state(evidence, clarification=outcome == "clarification", now=self.now())
                    entities = pack_entities(discussed_entities(
                        [result for exchange in run.exchanges for result in exchange.results]))
                else:
                    terminal = state["terminal"]
                    final = state["turn"].decision
                    evidence = [terminal] if terminal is not None else select_evidence(final, tuple(run.exchanges))
                    if terminal is not None or final.decision == "use_results":
                        outcome = "answered"
                        if all(result.status == "destination_required" for result in evidence):
                            outcome, code = "clarification", "clarify_destination"
                        if isinstance(terminal, PreferenceResult):
                            if terminal.status == "review_required":
                                outcome = "preview"
                            elif terminal.status == "trip_not_draft":
                                outcome, code = "unsupported", "unsupported_preference"
                        if isinstance(terminal, WeatherResult):
                            if terminal.status in {"destination_required", "ambiguous_destination"}:
                                outcome, code = "clarification", "clarify_destination"
                            elif terminal.status in {"trip_dates_required", "invalid_weather_day"}:
                                outcome, code = "clarification", "clarify_weather_date"
                            elif terminal.status == "timezone_required":
                                outcome, code = "clarification", "clarify_weather_timezone"
                            elif terminal.status == "weather_provider_unavailable":
                                outcome, code = "failed", "weather_provider_unavailable"
                            elif terminal.status == "forecast_unavailable":
                                reason = terminal.unavailable_periods
                                if reason and all(period.reason != "provider_gap" for period in reason):
                                    outcome, code = "unsupported", "unsupported_weather"
                        if isinstance(terminal, KnowledgeResult):
                            if terminal.status in {"destination_required", "ambiguous_destination"}:
                                outcome, code = "clarification", "clarify_destination"
                            elif terminal.status in {"name_required", "entity_mismatch", "ambiguous_attraction"}:
                                outcome, code = "clarification", "clarify_knowledge_entity"
                            elif terminal.status == "knowledge_unavailable":
                                outcome, code = "failed", "knowledge_unavailable"
                            elif terminal.status in {"source_unverified", "attraction_not_found", "unsupported_knowledge"}:
                                outcome, code = "unsupported", "unsupported_knowledge"
                        change = next((result for result in evidence if isinstance(result, ReplanResult)), None)
                        if change is not None:
                            if change.status == "preview_ready":
                                outcome = "preview"
                            elif change.status == "clarification_required":
                                outcome, code = "clarification", "clarify_replan"
                            elif change.status in {"unsupported_snapshot", "unsupported_change"}:
                                outcome = "unsupported"
                            else:
                                outcome = "failed"
                        message = "\n\n".join(render_evidence(locale, result) for result in evidence)
                    else:
                        if final.decision == "clarify_destination":
                            if context.trip.destination_status == "verified":
                                raise ExecutionFailure("invalid_model_output")
                            if context.trip.destination_status == "unavailable":
                                raise ExecutionFailure("tool_unavailable")
                        code = final.decision
                        outcome = "unsupported" if code.startswith("unsupported") else "clarification"
                        message = message_for(locale, code)
        except SupabaseError as exc:
            logger.info("agent context rejected request_id=%s code=%s", request_id, exc.code)
            raise
        except (ExecutionFailure, TimeoutError) as exc:
            code = exc.code if isinstance(exc, ExecutionFailure) else "execution_timeout"
            logger.info("agent failure request_id=%s code=%s stage=%s", request_id, code, getattr(exc, "stage", None))
            if isinstance(getattr(exc, "stage", None), str):
                trace.failure_stage = exc.stage
            key = {"provider_unavailable": "provider_unavailable", "stale_itinerary": "stale_itinerary",
                   "provider_timeout": "timeout", "execution_timeout": "timeout"}.get(code, "failure")
            message = message_for(locale, key)
            outcome, composed, evidence = "failed", False, []
            results = [result for exchange in run.exchanges for result in exchange.results] if run is not None else []
            if code in {"invalid_model_output"} and run is not None and run.conversational and results:
                # The model could not finish the answer, but the verified tool results exist: show them with fixed text.
                evidence = results[:12]
                message = fallback_message(locale, evidence, request.message)
                evidence = fallback_evidence(evidence)
                outcome, code = conversational_outcome(ModelDecision(decision="use_results", evidence=[1], message="x"), evidence, self.now())
                code = code or "invalid_model_output"
                # A verified fallback answer or clarification is real conversation history: keep it after its question.
                await store_reply()
        else:
            await store_reply()
        finally:
            if inflight is not None:
                self._inflight.discard(inflight)
        if run is not None:
            trace.knowledge = trace_entries([result for exchange in run.exchanges for result in exchange.results])
        trace.duration_ms = round((monotonic() - started) * 1000)
        logger.info("agent request_id=%s outcome=%s code=%s trace=%s", request_id, outcome, code,
                    trace.model_dump_json())
        self._record(session, trip_id, request_id, thread_id, trace, started_at, outcome, code, action, locale,
                     run.provider if run is not None else None, retry_start, api_start, knowledge,
                     [r for exchange in run.exchanges for r in exchange.results] if run is not None else [], evidence)
        return AgentResponse(request_id=request_id, outcome=outcome, language=locale, message=message,
                             code=code, evidence=evidence, trace=trace, thread_id=thread_id, message_id=message_id,
                             composed=composed, knowledge_basis=knowledge_basis, action_state=action,  # type: ignore[arg-type]
                             reply_language=required, knowledge=knowledge)
