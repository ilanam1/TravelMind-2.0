import asyncio
import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import duckdb
import httpx
import pytest

from backend.agents.context_agents import WeatherAgent
from backend.agents.context_contracts import KNOWLEDGE_TOOL, WEATHER_TOOL, WeatherArgs
from backend.agents.contracts import DestinationScope, TripContext
from backend.agents.provider import ModelResponse, ProviderTurn
from backend.db import DatasetUnavailable
from backend.weather import DAILY_FIELDS, FORECAST_URL, OpenMeteoProvider, WeatherUnavailable, parse_forecast
from test_agents import PRIVATE, Script, action, chat, final_decision, setup, agent_catalog
from test_recommendation_api import write_recommendation_pois
from test_trips import OWNER, PARIS_US, TRIP_ID, call, mock_token

TODAY = date(2026, 12, 16)
NOW = datetime(2026, 12, 16, 23, 30, tzinfo=UTC)


def daily_payload(today, *, timezone="Europe/Paris", count=2):
    return {
        "timezone": timezone,
        "daily_units": {field: unit for field, (_, unit) in DAILY_FIELDS.items()},
        "daily": {
            "time": [(today + timedelta(days=index)).isoformat() for index in range(count)],
            "temperature_2m_min": [12.5] * count, "temperature_2m_max": [34.0] * count,
            "precipitation_probability_max": [85] * count, "precipitation_sum": [3.0] * count,
            "wind_speed_10m_max": [23.0] * count, "weather_code": [61] * count,
        },
    }


def weather_args(**values):
    return {"day_number": None, "day_date": None, "relative_day": None} | values


def profile(entity="destination", name=None, topic="profile"):
    return {"entity": entity, "name": name, "topic": topic}


@pytest.mark.parametrize("variant", ["units", "length", "date", "timezone", "range", "probability"])
def test_provider_rejects_invalid_weather(variant):
    body = daily_payload(TODAY)
    if variant == "units":
        body["daily_units"]["temperature_2m_max"] = "°F"
    if variant == "length":
        body["daily"]["temperature_2m_max"].pop()
    if variant == "date":
        body["daily"]["time"][0] = "2026-12-15"
    if variant == "timezone":
        body["timezone"] = "America/New_York"
    if variant == "range":
        body["daily"]["temperature_2m_max"][0] = 10
    if variant == "probability":
        body["daily"]["precipitation_probability_max"][0] = 101
    with pytest.raises(WeatherUnavailable):
        parse_forecast(json.dumps(body).encode(), "Europe/Paris", TODAY, NOW)


def test_destination_local_date_selectors_and_no_historical_calls():
    class Provider:
        def __init__(self):
            self.calls = []

        async def forecast(self, latitude, longitude, timezone, today):
            self.calls.append((latitude, longitude, timezone, today))
            return parse_forecast(json.dumps(daily_payload(today)).encode(), timezone, today, NOW)

    provider = Provider()
    agent = WeatherAgent(provider, now=lambda: NOW)
    scope = DestinationScope("Paris", 48.85, 2.35, "FR", "Europe/Paris")
    trip = TripContext(None, date(2026, 12, 15), date(2026, 12, 28), None, scope, "verified", False)

    def forecast(**kwargs):
        return asyncio.run(agent.weather(None, trip, WeatherArgs(**weather_args(**kwargs))))

    relative = forecast(relative_day="today")
    assert relative.days[0].date == date(2026, 12, 17)  # Paris has crossed midnight.
    assert provider.calls == [(48.85, 2.35, "Europe/Paris", date(2026, 12, 17))]
    assert relative.days[0].condition == "rain"
    assert relative.days[0].suggestions == ("consider_indoor", "consider_shade_and_breaks")
    assert relative.units.temperature == "°C" and relative.units.wind_speed == "km/h"
    assert forecast(day_number=1).unavailable_periods[0].reason == "past"
    assert forecast(day_date="2026-12-27").unavailable_periods[0].reason == "outside_forecast"
    assert forecast(day_date="2026-02-30").status == "invalid_weather_day"
    # Stage 6.26: several selectors are accepted only when they name the same day (see test_stage_626); competing ones stay invalid.
    assert forecast(day_number=2, relative_day="today").status == "invalid_weather_day"
    assert len(provider.calls) == 1
    partial = forecast()
    assert partial.status == "partial_forecast"
    assert {item.reason for item in partial.unavailable_periods} == {"past", "provider_gap", "outside_forecast"}
    assert [day.date for day in partial.days] == [date(2026, 12, 17), date(2026, 12, 18)]


def test_weather_http_uses_verified_geonames_center_and_only_public_fields(setup):
    sent = []
    today = datetime.now(ZoneInfo("Europe/Paris")).date()
    body = daily_payload(today)
    body["daily"]["temperature_2m_min"][0] = None
    body["daily"]["weather_code"][0] = 444

    def intercept(request):
        sent.append(request)
        assert str(request.url.copy_with(query=None)) == FORECAST_URL
        assert set(request.url.params) == {
            "latitude", "longitude", "timezone", "forecast_days", "daily", "temperature_unit", "precipitation_unit",
            "wind_speed_unit",
        }
        assert request.url.params["latitude"] == "48.85" and request.url.params["longitude"] == "2.35"
        assert request.url.params["timezone"] == "Europe/Paris" and request.url.params["forecast_days"] == "7"
        assert "authorization" not in request.headers and not request.content
        assert all(value not in str(request.url) for value in (OWNER, TRIP_ID, PRIVATE, mock_token()))
        return httpx.Response(200, json=body)

    provider = OpenMeteoProvider(transport=httpx.MockTransport(intercept))
    script = Script(action(WEATHER_TOOL, weather_args(relative_day="today")),
                    action(WEATHER_TOOL, weather_args(relative_day="today")))
    app, calls = setup(script, destination=False, weather_provider=provider)
    result = chat(app, "מה התחזית להיום?").json()
    ev, = result["evidence"]
    assert result["language"] == "he" and result["trace"]["model_calls"] == 1
    assert ev["status"] == "partial_forecast" and ev["source"] == "Open-Meteo" and ev["retrieved_at"]
    assert ev["days"][0]["temperature_min"] is None and ev["days"][0]["condition"] is None
    assert ev["days"][0]["missing_fields"] == ["temperature_min", "condition"]
    assert "444" in result["message"] and "34 °C" in result["message"]
    assert chat(app, "Weather today?").json()["evidence"][0] == ev
    assert len(sent) == 1 and "/rest/v1/itinerary_items" not in calls


def test_weather_and_knowledge_use_saved_trip_center_before_legacy_itinerary_context(setup):
    def intercept(request):
        assert request.url.params["latitude"] == "33.66"
        assert request.url.params["longitude"] == "-95.56"
        assert request.url.params["timezone"] == "America/Chicago"
        today = datetime.now(ZoneInfo("America/Chicago")).date()
        return httpx.Response(200, json=daily_payload(today, timezone="America/Chicago"))

    weather = OpenMeteoProvider(transport=httpx.MockTransport(intercept))
    app, calls = setup(
        Script(action(WEATHER_TOOL, weather_args(relative_day="today")), action(KNOWLEDGE_TOOL, profile())),
        saved_destination=PARIS_US, weather_provider=weather,
    )
    forecast, = chat(app, "Weather today?").json()["evidence"]
    assert forecast["timezone"] == "America/Chicago" and forecast["days"]
    knowledge, = chat(app, "Tell me about my destination").json()["evidence"]
    assert knowledge["entity"]["country_code"] == "US"
    assert knowledge["entity"]["source"]["reference"] == PARIS_US["geonameid"]
    assert "/rest/v1/trip_destinations" not in calls


def test_workspace_weather_uses_owned_trip_without_model_call(setup):
    def intercept(request):
        assert request.url.params["timezone"] == "America/Chicago"
        today = datetime.now(ZoneInfo("America/Chicago")).date()
        return httpx.Response(200, json=daily_payload(today, timezone="America/Chicago"))

    today = datetime.now(ZoneInfo("America/Chicago")).date().isoformat()
    script = Script()
    app, _ = setup(script, saved_destination=PARIS_US, trip_dates={"start_date": today, "end_date": today},
                   weather_provider=OpenMeteoProvider(transport=httpx.MockTransport(intercept)))
    path = f"/trips/{TRIP_ID}/weather"
    assert call(app, "GET", path).status_code == 401
    response = call(app, "GET", path, mock_token())
    assert response.status_code == 200
    assert response.json()["days"][0]["date"] == today
    assert not script.requests


@pytest.mark.parametrize("error", ["timeout", "status"])
def test_weather_provider_failure_is_controlled(setup, error):
    def intercept(request):
        if error == "timeout":
            raise httpx.ReadTimeout("mock", request=request)
        return httpx.Response(503)

    app, _ = setup(Script(action(WEATHER_TOOL, weather_args(relative_day="today"))),
                   weather_provider=OpenMeteoProvider(transport=httpx.MockTransport(intercept)))
    data = chat(app, "Какая погода сегодня?").json()
    assert data["outcome"] == "failed" and data["code"] == "weather_provider_unavailable"
    assert data["language"] == "ru" and "временно недоступен" in data["message"]
    assert not data["evidence"][0]["days"]


def test_missing_timezone_and_foreign_trip_do_not_dispatch_weather(setup):
    def intercept(request):
        pytest.fail("weather network must not be reached")

    provider = OpenMeteoProvider(transport=httpx.MockTransport(intercept))
    options = {"weather_provider": provider}
    for status, kwargs in (("timezone_required", {"timezone": None}), ("ambiguous_destination", {"destination": 2}),
                           ("destination_required", {"destination": False, "active": False})):
        app, _ = setup(Script(action(WEATHER_TOOL, weather_args(relative_day="today"))), **options, **kwargs)
        result = chat(app, "Weather today?").json()
        assert result["outcome"] == "clarification" and result["evidence"][0]["status"] == status
    script = Script(action(WEATHER_TOOL, weather_args(relative_day="today")))
    app, _ = setup(script, visible=None, **options)
    assert chat(app, "Weather today?").status_code == 404 and not script.requests


def test_grounded_destination_and_attraction_source_provenance(setup, agent_catalog, tmp_path):
    path = tmp_path / "profiles.parquet"
    cafe, *_ = write_recommendation_pois(path)
    script = Script(action(KNOWLEDGE_TOOL, profile()),
                    action(KNOWLEDGE_TOOL, profile("attraction", "Fixture Cafe")))
    app, calls = setup(script, destination=False, settings=replace(agent_catalog, pois_path=path))
    destination = chat(app, "מהו אזור הזמן של היעד?").json()
    evidence, = destination["evidence"]
    assert destination["language"] == "he" and destination["trace"]["model_calls"] == 1
    assert evidence["entity"]["source"]["kind"] == "geonames"
    assert evidence["entity"]["source"]["reference"] == "0001"
    assert evidence["entity"]["timezone"] == "Europe/Paris" and evidence["entity"]["country_code"] == "FR"
    result = chat(app, "Какая категория у Fixture Cafe?").json()
    evidence, = result["evidence"]
    assert result["outcome"] == "answered" and result["language"] == "ru"
    entity = evidence["entity"]
    assert entity["name"] == "Fixture Cafe" and entity["category"] == "food_drink"
    assert entity["source"]["catalog_id"] == cafe and entity["source"]["reference"] == "tm:osm:node/70000"
    assert len(entity["source"]["snapshot_sha256"]) == 64 and "opening_hours" in evidence["unverified_properties"]
    assert "http" not in result["message"] and "/rest/v1/itinerary_items" not in calls


def test_ambiguous_or_unverified_knowledge_and_unsupported_questions(setup, agent_catalog, tmp_path):
    ambiguous = tmp_path / "duplicate_name.parquet"
    with duckdb.connect() as db:
        db.read_parquet(str(agent_catalog.pois_path)).project(
            "* REPLACE (CASE WHEN poi_id IN ('first','second') THEN 'Twin Name' ELSE name END AS name), "
            "NULL::VARCHAR AS article_id, NULL::VARCHAR AS article_title, NULL::VARCHAR AS matching_method, "
            "NULL::VARCHAR AS resolution_status",
        ).write_parquet(str(ambiguous))
    script = Script(action(KNOWLEDGE_TOOL, profile("attraction", "Twin Name")),
                    action(KNOWLEDGE_TOOL, profile("attraction", "Café")),
                    action(KNOWLEDGE_TOOL, profile("attraction", "Twin Name", "history")),
                    final_decision("unsupported_knowledge"))
    app, _ = setup(script, settings=replace(agent_catalog, pois_path=ambiguous))
    result = chat(app, "Tell me about Twin Name.").json()
    assert result["outcome"] == "clarification" and result["evidence"][0]["status"] == "ambiguous_attraction"
    assert len(result["evidence"][0]["choices"]) == 2 and result["evidence"][0]["entity"] is None
    result = chat(app, "Tell me about Café.").json()
    assert result["outcome"] == "unsupported" and result["evidence"][0]["status"] == "source_unverified"
    result = chat(app, "When was Twin Name built?").json()
    assert result["outcome"] == "unsupported" and result["evidence"][0]["entity"] is None
    assert chat(app, "Who designed Notre-Dame?").json()["code"] == "unsupported_knowledge"


def test_knowledge_error_and_mixed_request_preserve_no_write_boundary(setup):
    class Unavailable:
        async def describe(self, scope, args):
            raise DatasetUnavailable

    mixed = action(WEATHER_TOOL, weather_args()).turn.calls + action(
        "preview_trip_changes", {}, id="second",
    ).turn.calls
    app, calls = setup(Script(action(KNOWLEDGE_TOOL, profile()), ModelResponse(ProviderTurn(calls=mixed))),
                       knowledge_provider=Unavailable())
    unavailable = chat(app, "Tell me about the destination.").json()
    assert unavailable["outcome"] == "failed" and unavailable["code"] == "knowledge_unavailable"
    mixed_data = chat(app, "Get the weather and automatically change my plan.").json()
    assert mixed_data["code"] == "clarify_mixed_request" and mixed_data["trace"]["tool_calls"] == 0
    assert "/rest/v1/itinerary_items" not in calls
