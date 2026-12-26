"""Deterministic, server-composed answer to "if it rains, which of my attractions should I swap for indoor places?" (Stage 6.26).

Used as the verified fallback when the model could not finish such an answer, and by tests as the reference for what a
correct trip-wide answer contains. It reads only server data: the saved itinerary overview (visit date, inferred setting,
mandatory flag) and the forecast with its fixed-threshold assessment. It never changes a plan: swapping is a separate,
user-approved proposal. Indoor/outdoor is an inference from names and category, never a verified fact.
"""

from .contracts import ItineraryResult
from .context_contracts import WeatherResult
from .setting import weather_assessment

CONFIDENT = {"strong", "moderate"}
MAX_NAMES = 8

TEXT = {
    "en": {
        "intro": "I checked the forecast for your trip dates against your saved itinerary.",
        "none": "No day in the available forecast looks adverse for outdoor visits, so no swaps are needed.",
        "day": "{date} ({reason}): outdoor visits you could swap for indoor places: {names}.",
        "none_outdoor": "{date} ({reason}): no visit is clearly outdoors, so nothing needs swapping.",
        "kept": "Kept as they are: {names} (mandatory visits are never swapped).",
        "unknown": "Visits whose setting could not be determined ({names}) were left as they are.",
        "horizon": "The forecast does not cover {dates}; for those days prepare a flexible plan with indoor options.",
        "unavailable": "The forecast is unavailable right now, so I cannot say which days are affected.",
        "footer": "Indoor or outdoor is inferred from place names and categories, not verified, and opening hours are unverified. "
                  "Nothing in your itinerary was changed. Ask me to prepare a replacement proposal and I will suggest indoor "
                  "places for you to review.",
        "reasons": {"rain": "rain expected", "wind": "strong wind", "heat": "extreme heat", "cold": "extreme cold"},
    },
    "he": {
        "intro": "בדקתי את התחזית לתאריכי הטיול מול המסלול השמור שלכם.",
        "none": "אף יום בתחזית הזמינה לא נראה בעייתי לביקורים בחוץ, ולכן אין צורך בהחלפות.",
        "day": "{date} ({reason}): ביקורים בחוץ שאפשר להחליף במקומות מקורים: {names}.",
        "none_outdoor": "{date} ({reason}): אין ביקור שברור שהוא בחוץ, ולכן אין מה להחליף.",
        "kept": "נשארים כפי שהם: {names} (ביקורי חובה אף פעם לא מוחלפים).",
        "unknown": "ביקורים שלא ניתן לקבוע אם הם בחוץ או בפנים ({names}) נשארו כפי שהם.",
        "horizon": "התחזית לא מכסה את {dates}; לימים האלה כדאי להכין תוכנית גמישה עם אפשרויות מקורות.",
        "unavailable": "התחזית אינה זמינה כרגע, ולכן אי אפשר לומר אילו ימים מושפעים.",
        "footer": "ההבחנה בין בחוץ לבפנים מבוססת על שמות וקטגוריות של מקומות, לא על מידע מאומת, ושעות הפתיחה לא אומתו. "
                  "דבר במסלול שלכם לא שונה. אפשר לבקש ממני להכין הצעת החלפה, ואציע מקומות מקורים לבדיקתכם.",
        "reasons": {"rain": "צפוי גשם", "wind": "רוח חזקה", "heat": "חום קיצוני", "cold": "קור קיצוני"},
    },
    "ru": {
        "intro": "Я сверил прогноз на даты поездки с вашим сохранённым маршрутом.",
        "none": "В доступном прогнозе нет дней, неблагоприятных для прогулок на улице, поэтому замены не нужны.",
        "day": "{date} ({reason}): посещения на улице, которые можно заменить местами в помещении: {names}.",
        "none_outdoor": "{date} ({reason}): явно уличных посещений нет, менять нечего.",
        "kept": "Остаются без изменений: {names} (обязательные посещения никогда не заменяются).",
        "unknown": "Посещения, для которых не удалось определить, на улице они или в помещении ({names}), оставлены как есть.",
        "horizon": "Прогноз не охватывает {dates}; на эти дни стоит подготовить гибкий план с вариантами в помещении.",
        "unavailable": "Прогноз сейчас недоступен, поэтому сказать, какие дни затронуты, нельзя.",
        "footer": "Деление на «на улице» и «в помещении» выводится из названий и категорий мест, а не проверено; часы работы не "
                  "проверены. Ваш маршрут не изменён. Попросите меня подготовить предложение замены, и я предложу места в "
                  "помещении для вашей проверки.",
        "reasons": {"rain": "ожидается дождь", "wind": "сильный ветер", "heat": "сильная жара", "cold": "сильный холод"},
    },
}


def _reason(codes: list[str], words: dict[str, str]) -> str:
    if {"high_precipitation_probability", "significant_precipitation", "rain_snow_or_storm_code"} & set(codes):
        return words["rain"]
    for code, key in (("strong_wind", "wind"), ("extreme_heat", "heat"), ("extreme_cold", "cold")):
        if code in codes:
            return words[key]
    return words["rain"]


def _names(names: list[str]) -> str:
    shown = names[:MAX_NAMES]
    return ", ".join(shown) + (f" +{len(names) - MAX_NAMES}" if len(names) > MAX_NAMES else "")


def applies(results) -> tuple[ItineraryResult, WeatherResult] | None:
    itinerary = next((item for item in results if isinstance(item, ItineraryResult) and item.days), None)
    weather = next((item for item in results if isinstance(item, WeatherResult)), None)
    return (itinerary, weather) if itinerary is not None and weather is not None else None


def weather_outdoor_advice(locale: str, itinerary: ItineraryResult, weather: WeatherResult) -> str:
    text = TEXT[locale]
    if not weather.days:
        return "\n\n".join((text["unavailable"], text["footer"]))
    visits_by_date = {day.date: day.visits for day in itinerary.days}
    lines, adverse_any = [], False
    for forecast in weather.days:
        assessment = weather_assessment(forecast)
        if not assessment["adverse_for_outdoor"]:
            continue
        adverse_any = True
        label = f"{forecast.date:%d/%m}"
        reason = _reason(assessment["reasons"], text["reasons"])
        visits = visits_by_date.get(forecast.date, [])
        outdoor = [item.name for item in visits
                   if item.setting.get("setting") == "outdoor" and item.setting.get("strength") in CONFIDENT and not item.mandatory]
        locked = [item.name for item in visits
                  if item.setting.get("setting") == "outdoor" and item.setting.get("strength") in CONFIDENT and item.mandatory]
        unknown = [item.name for item in visits if item.setting.get("setting") in {"unknown", "mixed"}]
        lines.append(text["day"].format(date=label, reason=reason, names=_names(outdoor)) if outdoor
                     else text["none_outdoor"].format(date=label, reason=reason))
        if locked:
            lines.append(text["kept"].format(names=_names(locked)))
        if unknown:
            lines.append(text["unknown"].format(names=_names(unknown)))
    parts = [text["intro"], *(lines if adverse_any else [text["none"]])]
    outside = [period for period in weather.unavailable_periods if period.reason == "outside_forecast"]
    if outside:
        dates = ", ".join(f"{p.start:%d/%m}" + (f"-{p.end:%d/%m}" if p.end != p.start else "") for p in outside)
        parts.append(text["horizon"].format(dates=dates))
    parts.append(text["footer"])
    return "\n\n".join(parts)
