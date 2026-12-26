from .context_contracts import KnowledgeResult, WeatherResult
from .contracts import Language


CONTEXT_MESSAGES = {
    "evidence_retrieved": ("Source passages were found, but no written answer could be composed from them.",
                           "נמצאו קטעי מקור, אך לא ניתן היה לנסח מהם תשובה.",
                           "Найдены фрагменты источника, но составить из них ответ не удалось."),
    "evidence_insufficient": ("The available knowledge source does not contain enough information to answer this.",
                              "מקור הידע הזמין אינו כולל מספיק מידע כדי לענות על כך.",
                              "В доступном источнике недостаточно информации для ответа."),
    "retrieval_unavailable": ("The destination knowledge source is temporarily unavailable.",
                              "מקור הידע על היעד אינו זמין כרגע.",
                              "Источник знаний о пункте назначения временно недоступен."),
    "unverified_fallback": ("I could not match my answer to verified passages of the knowledge source, so I am not presenting it as "
                            "source-based and have withdrawn it. Please rephrase or ask about a specific place.",
                            "לא הצלחתי לקשר את תשובתי לקטעים מאומתים של מקור הידע, ולכן איני מציג אותה כמבוססת מקורות והסרתי אותה. "
                            "נסו לנסח מחדש או לשאול על מקום מסוים.",
                            "Я не смог сопоставить ответ с проверенными фрагментами источника знаний, поэтому не выдаю его за "
                            "основанный на источниках и снял его. Переформулируйте вопрос или спросите о конкретном месте."),
    "snapshot_caveat": ("Note: I have no verified current information for the hours, prices, booking or accessibility details asked "
                        "about here. Any such details come from an archived snapshot or general background and may be outdated; "
                        "please check the official source.",
                        "הערה: אין לי מידע עדכני ומאומת על שעות הפתיחה, המחירים, ההזמנה או הנגישות שנשאלו כאן. כל פרט כזה מגיע "
                        "מצילום מצב ארכיוני או מרקע כללי ועלול להיות לא מעודכן; מומלץ לבדוק במקור הרשמי.",
                        "Примечание: у меня нет проверенных актуальных данных о часах работы, ценах, бронировании или доступности, "
                        "о которых здесь спрашивали. Такие сведения взяты из архивного снимка или общего фона и могут быть "
                        "устаревшими; проверьте на официальном сайте."),
    "unverified_sources": ("Note: this answer could not be linked to verified source passages, so it is not shown as source-based.",
                           "הערה: לא ניתן היה לקשר את התשובה לקטעי מקור מאומתים, ולכן היא אינה מוצגת כמבוססת מקורות.",
                           "Примечание: ответ не удалось связать с проверенными фрагментами источника, поэтому он не показан как основанный на источниках."),
    "destination_required": ("This trip needs a resolved destination.", "יש להגדיר יעד מזוהה לטיול.", "Для поездки нужен определённый пункт назначения."),
    "ambiguous_destination": ("This trip has multiple saved destinations. Choose one before asking about it.",
                              "לטיול יש כמה יעדים שמורים. יש לבחור יעד אחד לפני ששואלים עליו.",
                              "В поездке несколько сохранённых пунктов. Сначала выберите один."),
    "timezone_required": ("The saved destination needs a verified timezone for daily forecasts.",
                          "לתחזית יומית דרוש אזור זמן מאומת של היעד.",
                          "Для прогноза по дням нужен проверенный часовой пояс пункта назначения."),
    "trip_dates_required": ("Set trip dates or ask for a specific destination-local date.",
                            "יש להגדיר תאריכי טיול או לבקש תאריך מקומי מסוים.",
                            "Укажите даты поездки или конкретную местную дату."),
    "invalid_weather_day": ("Choose one date within the saved trip dates.",
                            "בחרו תאריך אחד במסגרת התאריכים השמורים.",
                            "Выберите одну дату в пределах сохранённых дат поездки."),
    "unsupported_weather": ("Daily forecasts cover up to seven destination-local days. Historical and climate data are unavailable here.",
                            "התחזית היומית מכסה עד שבעה ימים מקומיים ביעד. נתוני עבר ואקלים אינם זמינים כאן.",
                            "Прогноз доступен на семь местных дней. Исторические и климатические данные недоступны."),
    "forecast_unavailable": ("There is no daily forecast for the requested dates.",
                             "אין תחזית יומית לתאריכים המבוקשים.",
                             "На запрошенные даты нет ежедневного прогноза."),
    "weather_provider_unavailable": ("Open-Meteo is temporarily unavailable.",
                                     "שירות Open-Meteo אינו זמין כרגע.", "Сервис Open-Meteo временно недоступен."),
    "weather_heading": ("Daily forecast for {destination} · {timezone} · Open-Meteo",
                        "תחזית יומית ל{destination} · {timezone} · Open-Meteo",
                        "Прогноз на день для {destination} · {timezone} · Open-Meteo"),
    "past": ("Past dates", "תאריכים שעברו", "Прошедшие даты"),
    "outside_forecast": ("Beyond the seven-day forecast", "מעבר לשבעת ימי התחזית", "За пределами семидневного прогноза"),
    "provider_gap": ("Daily data missing", "חסרים נתונים יומיים", "Данные за день отсутствуют"),
    "provider_unavailable": ("Weather service unavailable", "שירות התחזית אינו זמין", "Сервис прогноза недоступен"),
    "temperature": ("Temperature", "טמפרטורה", "Температура"),
    "probability": ("Max precipitation chance", "סיכוי מרבי למשקעים", "Максимальная вероятность осадков"),
    "precipitation": ("Precipitation total", "כמות משקעים", "Количество осадков"),
    "wind": ("Max wind", "מהירות רוח מרבית", "Максимальный ветер"),
    "unknown_weather_code": ("Weather code {code}", "קוד מזג אוויר {code}", "Код погоды {code}"),
    "missing_weather_fields": ("Some values are unavailable.", "חלק מהערכים אינם זמינים.", "Часть значений недоступна."),
    "consider_indoor": ("Consider an indoor option if precipitation affects your plans.",
                        "אפשר לשקול פעילות במבנה סגור אם המשקעים משפיעים על התכנון.",
                        "Подумайте о занятиях в помещении, если осадки мешают планам."),
    "consider_shade_and_breaks": ("Consider shade, breaks and cooler hours for outdoor activities.",
                                  "אפשר לשקול צל, הפסקות ושעות קרירות יותר לפעילות בחוץ.",
                                  "Для прогулок можно выбрать более прохладные часы, тень и перерывы."),
    "clear": ("Clear", "בהיר", "Ясно"), "mainly_clear": ("Mainly clear", "בהיר ברובו", "Преимущественно ясно"),
    "partly_cloudy": ("Partly cloudy", "מעונן חלקית", "Переменная облачность"),
    "overcast": ("Overcast", "מעונן", "Пасмурно"), "fog": ("Fog", "ערפל", "Туман"),
    "drizzle": ("Drizzle", "טפטוף", "Морось"), "freezing_drizzle": ("Freezing drizzle", "טפטוף קופא", "Ледяная морось"),
    "rain": ("Rain", "גשם", "Дождь"), "freezing_rain": ("Freezing rain", "גשם קופא", "Ледяной дождь"),
    "snow": ("Snow", "שלג", "Снег"), "snow_grains": ("Snow grains", "גרגרי שלג", "Снежные зёрна"),
    "rain_showers": ("Rain showers", "ממטרי גשם", "Ливневый дождь"),
    "snow_showers": ("Snow showers", "ממטרי שלג", "Снежные заряды"),
    "thunderstorm": ("Thunderstorm", "סופת רעמים", "Гроза"),
    "thunderstorm_hail": ("Thunderstorm with hail", "סופת רעמים עם ברד", "Гроза с градом"),
    "unsupported_knowledge": ("The available destination and attraction sources cannot verify that detail.",
                               "מקורות המידע הזמינים על היעד והאתרים אינם יכולים לאמת את הפרט הזה.",
                               "Доступные источники о маршруте и достопримечательностях не позволяют проверить эту деталь."),
    "knowledge_unavailable": ("The verified catalog source is unavailable.", "מקור הקטלוג המאומת אינו זמין.",
                              "Проверенный источник каталога недоступен."),
    "source_unverified": ("I could not verify the source identity for that attraction.",
                          "לא ניתן לאמת את זהות המקור של האתר.",
                          "Не удалось проверить идентификатор места в источнике."),
    "name_required": ("Which attraction do you mean?", "לאיזה אתר התכוונתם?", "Какое место вы имеете в виду?"),
    "entity_mismatch": ("Do you mean the saved destination for this trip?", "האם הכוונה ליעד השמור בטיול?",
                        "Вы имеете в виду сохранённый пункт назначения?"),
    "attraction_not_found": ("I found no matching verified attraction near this destination.",
                             "לא נמצא אתר מאומת מתאים בסביבת היעד.",
                             "Рядом с пунктом назначения не найдено подходящего места."),
    "ambiguous_attraction": ("Multiple nearby listings match. Which one do you mean?",
                             "נמצאו כמה אתרים תואמים. לאיזה מהם התכוונתם?",
                             "Найдено несколько совпадений. Какое место вы имеете в виду?"),
    "country_code": ("Country code", "קוד מדינה", "Код страны"),
    "timezone": ("Timezone", "אזור זמן", "Часовой пояс"),
    "category": ("Catalog category", "קטגוריית קטלוג", "Категория каталога"),
    "geonames": ("GeoNames", "GeoNames", "GeoNames"),
    "saved_trip_destination": ("Saved trip destination", "יעד הטיול השמור", "Сохранённый пункт поездки"),
    "integrated_poi_catalog": ("TravelMind catalog", "קטלוג TravelMind", "Каталог TravelMind"),
    "source": ("Source", "מקור", "Источник"),
}


def context_message(locale: Language, key: str, **values: str | int) -> str:
    return CONTEXT_MESSAGES[key][("en", "he", "ru").index(locale)].format(**values)


def render_weather(locale: Language, result: WeatherResult) -> str:
    if result.days:
        lines = [context_message(locale, "weather_heading", destination=result.destination, timezone=result.timezone)]
        for day in result.days:
            fields = [day.date.isoformat()]
            if day.condition:
                fields.append(context_message(locale, day.condition))
            elif day.weather_code is not None:
                fields.append(context_message(locale, "unknown_weather_code", code=day.weather_code))
            temperatures = [f"{value:g}" if value is not None else "–"
                            for value in (day.temperature_min, day.temperature_max)]
            if day.temperature_min is not None or day.temperature_max is not None:
                fields.append(f"{context_message(locale, 'temperature')} {' / '.join(temperatures)} °C")
            for key, value, unit in (
                ("probability", day.precipitation_probability_max, "%"), ("precipitation", day.precipitation_sum, "mm"),
                ("wind", day.wind_speed_max, "km/h"),
            ):
                if value is not None:
                    fields.append(f"{context_message(locale, key)} {value:g} {unit}")
            if day.missing_fields:
                fields.append(context_message(locale, "missing_weather_fields"))
            lines.append(" · ".join(fields))
            lines.extend(context_message(locale, suggestion) for suggestion in day.suggestions)
    else:
        lines = [context_message(locale, result.status)]
    for period in result.unavailable_periods:
        dates = str(period.start) if period.start == period.end else f"{period.start} – {period.end}"
        lines.append(f"{dates} · {context_message(locale, period.reason)}")
    return "\n".join(lines)


def render_knowledge(locale: Language, result: KnowledgeResult) -> str:
    if result.entity is None:
        return "\n".join([context_message(locale, result.status),
                          *(" · ".join(part for part in (' '.join(item.name.split())[:160], item.category,
                                                          f"{item.distance_km:.2f} km",
                                                          "in your itinerary" if item.in_itinerary else None) if part)
                            for item in result.choices)])
    entity = result.entity
    lines = [" ".join(entity.name.split())[:160]]
    for field in ("country_code", "timezone", "category"):
        if value := getattr(entity, field):
            lines.append(f"{context_message(locale, field)} · {value}")
    source = context_message(locale, entity.source.kind)
    if entity.source.reference:
        source += f" · {entity.source.reference}"
    lines.append(f"{context_message(locale, 'source')} · {source}")
    return "\n".join(lines)
