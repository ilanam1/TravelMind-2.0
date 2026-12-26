"""Non-billable helper: which candidate city has an adverse-weather day in the next 7 days?

Reads the same free Open-Meteo daily forecast the assistant's weather tool uses and applies the assistant's own fixed
thresholds (`backend/agents/setting.py`). It needs no API key, makes at most one GET per city, and changes nothing.
Run from the repository root:  .\.venv\Scripts\python.exe -X utf8 evaluation\stage_6_19\find_adverse_forecast.py
"""

import asyncio
import sys
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from backend.agents.setting import weather_assessment  # noqa: E402
from backend.weather import OpenMeteoProvider  # noqa: E402

CITIES = {  # name: (latitude, longitude, timezone)
    "Paris": (48.8566, 2.3522, "Europe/Paris"), "London": (51.5072, -0.1276, "Europe/London"),
    "Amsterdam": (52.3676, 4.9041, "Europe/Amsterdam"), "Rome": (41.9028, 12.4964, "Europe/Rome"),
    "Barcelona": (41.3874, 2.1686, "Europe/Madrid"), "Berlin": (52.52, 13.405, "Europe/Berlin"),
    "Vienna": (48.2082, 16.3738, "Europe/Vienna"), "Lisbon": (38.7223, -9.1393, "Europe/Lisbon"),
    "Prague": (50.0755, 14.4378, "Europe/Prague"), "Bergen": (60.3913, 5.3221, "Europe/Oslo"),
}


async def main() -> None:
    provider = OpenMeteoProvider()
    found = False
    for name, (latitude, longitude, zone) in CITIES.items():
        today = datetime.now(UTC).astimezone(ZoneInfo(zone)).date()
        try:
            forecast = await provider.forecast(latitude, longitude, zone, today)
        except Exception as error:  # report and continue with the next city
            print(f"{name}: forecast unavailable ({type(error).__name__})")
            continue
        for day in forecast.days:
            if day.date <= today:
                continue  # trip planning needs a future date; today may already have started
            result = weather_assessment(day)
            if result["adverse_for_outdoor"] and result["data_complete"]:
                found = True
                print(f"{name}: {day.date} ADVERSE {result['reasons']} (rain chance {day.precipitation_probability_max}%, "
                      f"{day.precipitation_sum} mm, wind {day.wind_speed_max} km/h)")
    if not found:
        print("No candidate city has an adverse forecast day tomorrow or later this week. Retry in a few hours or on another day;"
              " do not count an honest 'weather is fine, no change' reply as a weather-aware replan.")


asyncio.run(main())
