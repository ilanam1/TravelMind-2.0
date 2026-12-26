"""Deterministic, evidence-labelled helpers for weather-aware suggestions.

`setting_hint` delegates to `backend.attraction_setting.classify_setting` (indoor / outdoor / mixed / unknown from the place
names and the catalog category, always labelled as an inference with its strength and basis). `weather_assessment` applies
fixed, documented thresholds to the forecast so the model does not have to judge "bad weather" itself. Neither helper changes a
plan: a change is only ever a preview prepared by the planner and approved by the user.
"""

from ..attraction_setting import classify_setting
from .context_contracts import WeatherDay


def setting_hint(name: str, category: str | None = None, *, other_names: tuple[str, ...] = ()) -> dict:
    """Setting of a place as an inference: {setting, strength, basis, inferred, conflict, evidence}."""
    return classify_setting((name, *other_names), category).as_dict()


# WMO weather codes 51-99 are drizzle, rain, snow, showers and thunderstorms; 45/48 are fog.
RAIN_PROBABILITY = 60
RAIN_AMOUNT_MM = 2.0
GUSTS_KMH = 50.0
HEAT_C = 35.0
COLD_C = -5.0


def weather_assessment(day: WeatherDay) -> dict:
    """Fixed-threshold reading of one forecast day. `adverse_for_outdoor` is False when the data is merely missing."""
    reasons = []
    if day.precipitation_probability_max is not None and day.precipitation_probability_max >= RAIN_PROBABILITY:
        reasons.append("high_precipitation_probability")
    if day.precipitation_sum is not None and day.precipitation_sum >= RAIN_AMOUNT_MM:
        reasons.append("significant_precipitation")
    if day.weather_code is not None and day.weather_code >= 51:
        reasons.append("rain_snow_or_storm_code")
    if day.wind_speed_max is not None and day.wind_speed_max >= GUSTS_KMH:
        reasons.append("strong_wind")
    if day.temperature_max is not None and day.temperature_max >= HEAT_C:
        reasons.append("extreme_heat")
    if day.temperature_min is not None and day.temperature_min <= COLD_C:
        reasons.append("extreme_cold")
    known = any(value is not None for value in (day.precipitation_probability_max, day.precipitation_sum, day.weather_code))
    return {"adverse_for_outdoor": bool(reasons), "reasons": reasons, "data_complete": not day.missing_fields and known,
            "rule": f"probability>={RAIN_PROBABILITY}% or precipitation>={RAIN_AMOUNT_MM}mm or wmo>=51 or wind>={GUSTS_KMH:.0f}km/h "
                    f"or max>={HEAT_C:.0f}C or min<={COLD_C:.0f}C"}
