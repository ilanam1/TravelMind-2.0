import asyncio
from collections import OrderedDict
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from time import monotonic
from typing import Annotated, Protocol

import httpx
from pydantic import BaseModel, Field, ValidationError

from .agents.context_contracts import WeatherDay, WeatherUnits

FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
FORECAST_DAYS = 7
DAILY_FIELDS = {
    "temperature_2m_min": ("temperature_min", "°C"),
    "temperature_2m_max": ("temperature_max", "°C"),
    "precipitation_probability_max": ("precipitation_probability_max", "%"),
    "precipitation_sum": ("precipitation_sum", "mm"),
    "wind_speed_10m_max": ("wind_speed_max", "km/h"),
    "weather_code": ("weather_code", "wmo code"),
}
CONDITIONS = {
    0: "clear", 1: "mainly_clear", 2: "partly_cloudy", 3: "overcast",
    45: "fog", 48: "fog", 51: "drizzle", 53: "drizzle", 55: "drizzle",
    56: "freezing_drizzle", 57: "freezing_drizzle", 61: "rain", 63: "rain", 65: "rain",
    66: "freezing_rain", 67: "freezing_rain", 71: "snow", 73: "snow", 75: "snow", 77: "snow_grains",
    80: "rain_showers", 81: "rain_showers", 82: "rain_showers", 85: "snow_showers", 86: "snow_showers",
    95: "thunderstorm", 96: "thunderstorm_hail", 97: "thunderstorm", 99: "thunderstorm_hail",
}
Temperature = Annotated[float, Field(strict=True, allow_inf_nan=False)]
Amount = Annotated[float, Field(strict=True, ge=0, allow_inf_nan=False)]
Probability = Annotated[int, Field(strict=True, ge=0, le=100)]
WmoCode = Annotated[int, Field(strict=True, ge=0, le=999)]


class DailyValues(BaseModel):
    time: list[str] = Field(min_length=1, max_length=FORECAST_DAYS)
    temperature_2m_min: list[Temperature | None] | None = None
    temperature_2m_max: list[Temperature | None] | None = None
    precipitation_probability_max: list[Probability | None] | None = None
    precipitation_sum: list[Amount | None] | None = None
    wind_speed_10m_max: list[Amount | None] | None = None
    weather_code: list[WmoCode | None] | None = None


class OpenMeteoResponse(BaseModel):
    timezone: str
    daily_units: dict[str, str]
    daily: DailyValues


@dataclass(frozen=True)
class Forecast:
    retrieved_at: datetime
    units: WeatherUnits
    days: tuple[WeatherDay, ...]


class WeatherUnavailable(Exception):
    pass


class WeatherProvider(Protocol):
    async def forecast(self, latitude: float, longitude: float, timezone: str, today: date) -> Forecast: ...


def parse_forecast(body: bytes, timezone: str, today: date, retrieved_at: datetime) -> Forecast:
    try:
        result = OpenMeteoResponse.model_validate_json(body)
        utc_aliases = {"GMT", "UTC", "Etc/UTC", "Etc/GMT"}
        if result.timezone != timezone and not {result.timezone, timezone} <= utc_aliases:
            raise ValueError("Forecast timezone mismatch")
        dates = [date.fromisoformat(value) for value in result.daily.time]
        if ([value.isoformat() for value in dates] != result.daily.time or dates != sorted(set(dates))
                or dates[0] < today or dates[-1] >= today + timedelta(days=FORECAST_DAYS)):
            raise ValueError("Invalid forecast dates")
        series = {}
        for key, (name, unit) in DAILY_FIELDS.items():
            values = getattr(result.daily, key)
            if values is not None and (len(values) != len(dates) or result.daily_units.get(key) != unit):
                raise ValueError("Invalid forecast units or series length")
            series[name] = [None] * len(dates) if values is None else values

        days = []
        for index, day in enumerate(dates):
            values = {name: items[index] for name, items in series.items()}
            if all(value is None for value in values.values()):
                continue
            minimum, maximum = values["temperature_min"], values["temperature_max"]
            if minimum is not None and maximum is not None and minimum > maximum:
                raise ValueError("Invalid temperature range")
            condition = CONDITIONS.get(values["weather_code"])
            missing = [name for name, value in values.items() if value is None]
            if values["weather_code"] is not None and condition is None:
                missing.append("condition")
            suggestions = []
            if (values["precipitation_probability_max"] or 0) >= 60 or (values["precipitation_sum"] or 0) >= 2:
                suggestions.append("consider_indoor")
            if maximum is not None and maximum >= 32:
                suggestions.append("consider_shade_and_breaks")
            days.append(WeatherDay(date=day, condition=condition, missing_fields=tuple(missing),
                                   suggestions=tuple(suggestions), **values))
        return Forecast(retrieved_at, WeatherUnits(), tuple(days))
    except (ValidationError, ValueError) as error:
        raise WeatherUnavailable("Invalid forecast response") from error


class OpenMeteoProvider:
    """Fetch only public location and daily fields from the free forecast endpoint."""

    def __init__(self, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.transport = transport
        self.cache: OrderedDict[tuple[float, float, str, date], tuple[float, Forecast]] = OrderedDict()

    async def forecast(self, latitude: float, longitude: float, timezone: str, today: date) -> Forecast:
        key = (latitude, longitude, timezone, today)
        if (cached := self.cache.get(key)) and monotonic() - cached[0] < 600:
            self.cache.move_to_end(key)
            return cached[1]
        params = {
            "latitude": latitude, "longitude": longitude, "timezone": timezone, "forecast_days": FORECAST_DAYS,
            "daily": ",".join(DAILY_FIELDS), "temperature_unit": "celsius", "precipitation_unit": "mm", "wind_speed_unit": "kmh",
        }
        try:
            async with asyncio.timeout(8), httpx.AsyncClient(
                timeout=httpx.Timeout(6, connect=2), follow_redirects=False, trust_env=False, transport=self.transport,
            ) as client:
                async with client.stream("GET", FORECAST_URL, params=params) as response:
                    if response.status_code != 200:
                        raise WeatherUnavailable(f"Forecast HTTP {response.status_code}")
                    body = bytearray()
                    async for part in response.aiter_bytes():
                        if len(body) + len(part) > 65_536:
                            raise WeatherUnavailable("Forecast response too large")
                        body.extend(part)
            forecast = parse_forecast(bytes(body), timezone, today, datetime.now(UTC))
        except (httpx.HTTPError, TimeoutError) as error:
            raise WeatherUnavailable("Forecast service unreachable") from error
        self.cache[key] = (monotonic(), forecast)
        self.cache.move_to_end(key)
        if len(self.cache) > 32:
            self.cache.popitem(last=False)
        return forecast
