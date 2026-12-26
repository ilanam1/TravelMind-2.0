"""Stage 6.26 regression tests (deterministic; scripted providers, mocked planner, no network, no paid request).

Covers: attraction prominence ordering (3a), the visitor-information website pointer (3b), weather-aware trip-wide answers (6),
entity resolution of explicitly named places (7) and category based replacement requests (8). Offline tests prove the server-side
guarantees; they do NOT prove how a real model behaves (see STAGE_6_26_MANUAL_ACCEPTANCE.md).
"""

import asyncio
from datetime import date
from types import SimpleNamespace
from uuid import UUID

import pytest

from backend.agents import entity_resolution
from backend.agents.context_agents import requested_dates
from backend.agents.context_contracts import WeatherArgs, WeatherDay, WeatherResult
from backend.agents.contracts import ItineraryResult
from backend.agents.itinerary_contracts import DayOverview, VisitOverview
from backend.agents.orchestrator import fallback_evidence, fallback_message
from backend.agents.replan_categories import category_rule
from backend.agents.replan_changes import outgoing_visit, resolve_changes
from backend.agents.replan_contracts import ChangeSet, ReplacePOI, ResolvedPOI
from backend.agents.replan_entities import ReplanEntities, ReplanRejected
from backend.agents.weather_advice import weather_outdoor_advice
from backend.models import POI
from backend.planning.evaluation_fixtures import IDS, days_for, fixture
from backend.recommendations.features import CatalogCandidate
from backend.recommendations.preferences import resolve_preferences
from backend.recommendations.ranking import (
    Constraints, RankingMethod, prepare_candidates, prominence_scores, rank_candidates,
)


# ---- 3a: prominence ordering ---------------------------------------------------------------------------------------------

def candidate(poi_id, category="sightseeing", distance=1.0, wikidata="", visit_info=False):
    return CatalogCandidate(
        poi_id=poi_id, name=poi_id, latitude=1.0, longitude=2.0, distance_km=distance, category=category, country_code=None,
        source_type=None, osm_source_id=None, wv_source_id=None, wikidata=wikidata, visit_info=visit_info)


def ranked(rows, preferences=None, **options):
    pool = prepare_candidates(rows, Constraints(radius_km=20))
    return [item.poi_id for item in rank_candidates(pool, resolve_preferences(preferences or {}), limit=10, **options).results]


def test_notable_places_outrank_nearer_unremarkable_shops_when_nothing_is_stated():
    rows = [candidate("shop", "shopping", 0.2), candidate("cafe", "food_drink", 0.3),
            candidate("landmark", "sightseeing", 3.0, wikidata="Q1", visit_info=True),
            candidate("church", "sightseeing", 4.0, wikidata="Q2")]
    assert ranked(rows)[:2] == ["landmark", "church"]


def test_prominence_uses_only_catalog_evidence():
    rows = [candidate("a", wikidata="Q1", visit_info=True), candidate("b", wikidata="Q1"), candidate("c", "shopping"),
            candidate("d", wikidata=None)]
    scores = prominence_scores(rows)
    assert scores["a"] == pytest.approx(1.0) and scores["b"] == pytest.approx(1.0)   # same entity, listed twice, one listing informed
    assert scores["c"] == 0.0 and scores["d"] == 0.0                                # nothing is invented for plain or unknown records
    assert prominence_scores([candidate("x", wikidata=None)]) == {"x": 0.0}          # a snapshot without the column is unchanged


def test_stated_interests_and_explicit_distance_are_never_overridden_by_prominence():
    rows = [candidate("shop", "shopping", 0.2), candidate("landmark", "sightseeing", 3.0, wikidata="Q1", visit_info=True)]
    assert ranked(rows, {"shopping": 5})[0] == "shop"                                # a stated interest still decides
    assert ranked(rows, {"shopping": 0})[0] == "shop"                                # explicit zero is stated, not unspecified
    assert ranked(rows, method=RankingMethod.DISTANCE)[0] == "shop"                  # explicit distance ranking is pure distance


def test_ranking_is_deterministic():
    rows = [candidate(f"p{i}", wikidata=f"Q{i}", distance=i / 3) for i in range(8)]
    assert ranked(rows) == ranked(list(reversed(rows)))


# ---- 7: a named place is the place that is resolved ------------------------------------------------------------------------

def record(poi_id, name, category, latitude, longitude, distance):
    return {"poi_id": poi_id, "name": name, "latitude": latitude, "longitude": longitude, "distance_km": distance,
            "category": category, "country_code": "FR", "source_type": None, "osm_source_id": None, "wv_source_id": None,
            "labels": [name.lower()]}


class Catalog:
    """Local stand-in for the POI search: records are returned for the query's distinctive words."""

    def __init__(self, rows):
        self.rows = rows

    def entity_candidates(self, latitude, longitude, radius, tokens, country, limit, *, fuzzy_query=None):
        return [row for row in self.rows if all(any(token in label for label in row["labels"]) for token in tokens)]


LOUVRE = record("p-museum", "Musée du Louvre", "sightseeing", 48.8606, 2.3376, 0.5)
LOUVRE_EN = record("p-museum-en", "The Louvre", "sightseeing", 48.8606, 2.3377, 0.5) | {"labels": ["the louvre", "louvre museum"]}
CARROUSEL = record("p-mall", "Le Carrousel du Louvre", "shopping", 48.8625, 2.3352, 0.6)
HOTEL = record("p-hotel", "Hôtel de la Place du Louvre", "accommodation", 48.8601, 2.3405, 0.7)
SIMILAR = record("p-other", "Louvre Saint-Honoré Boutique", "shopping", 48.8650, 2.3340, 0.9)
CATALOG = Catalog([LOUVRE, LOUVRE_EN, CARROUSEL, HOTEL, SIMILAR])
ITINERARY = ((CARROUSEL["name"], CARROUSEL["latitude"], CARROUSEL["longitude"]),)


def resolve(name, hints=()):
    token = entity_resolution.itinerary_hints.set(hints)
    try:
        return entity_resolution.resolve_attraction(CATALOG, 48.85, 2.35, "FR", name)
    finally:
        entity_resolution.itinerary_hints.reset(token)


@pytest.mark.parametrize("name", ["Louvre", "Louvre Museum", "Musée du Louvre", "The Louvre"])
@pytest.mark.parametrize("hints", [(), ITINERARY])
def test_the_museum_is_never_replaced_by_a_shopping_centre_in_the_itinerary(name, hints):
    resolution = resolve(name, hints)
    assert resolution.status == "resolved"
    assert resolution.place.best.poi.category == "sightseeing"
    assert resolution.place.best.poi.name in {"Musée du Louvre", "The Louvre"}


def test_the_shopping_centre_is_still_found_by_its_own_name_and_stays_a_separate_place():
    for hints in ((), ITINERARY):
        resolution = resolve("Carrousel du Louvre", hints)
        assert resolution.status == "resolved" and resolution.place.best.poi.name == "Le Carrousel du Louvre"
    museum, mall = resolve("Louvre").place, resolve("Carrousel du Louvre").place
    assert {item.poi.poi_id for item in museum.members}.isdisjoint({item.poi.poi_id for item in mall.members})


def test_itinerary_context_still_breaks_ties_between_equally_good_matches():
    twin_a = record("p-a", "Chapelle Saint Louis", "sightseeing", 48.85, 2.30, 0.4)
    twin_b = record("p-b", "Chapelle Saint Louis", "sightseeing", 48.90, 2.40, 0.5)
    catalog = Catalog([twin_a, twin_b])
    token = entity_resolution.itinerary_hints.set((("Chapelle Saint Louis", 48.90, 2.40),))
    try:
        resolution = entity_resolution.resolve_attraction(catalog, 48.85, 2.35, "FR", "Chapelle Saint Louis")
    finally:
        entity_resolution.itinerary_hints.reset(token)
    assert resolution.status == "resolved" and resolution.place.best.poi.poi_id == "p-b"


def test_genuinely_different_places_with_the_same_name_stay_ambiguous():
    first = record("p-1", "Place de la Concorde Cafe", "food_drink", 48.8656, 2.3212, 0.4)
    second = record("p-2", "Place de la Concorde Cafe", "food_drink", 48.9000, 2.4000, 0.5)
    resolution = entity_resolution.resolve_attraction(Catalog([first, second]), 48.85, 2.35, "FR", "Place de la Concorde Cafe")
    assert resolution.status == "ambiguous" and len(resolution.places) == 2


# ---- 8: category requests and dates ----------------------------------------------------------------------------------------

@pytest.mark.parametrize(("phrase", "key"), [
    ("shopping center", "shopping"), ("one shopping centre", "shopping"), ("מרכז קניות", "shopping"), ("торговый центр", "shopping"),
    ("a good museum", "museum"), ("מוזיאון טוב", "museum"), ("хороший музей", "museum"), ("museum", "museum"),
    ("park", "park"), ("restaurant", "food"),
])
def test_category_words_are_recognised_in_every_supported_language(phrase, key):
    assert category_rule(phrase).key == key


@pytest.mark.parametrize("phrase", ["Le Carrousel du Louvre", "Musée du Louvre", "Louvre Museum", "Centre Pompidou", "BHV",
                                    "Jardin des Tuileries", "", "x" * 40])
def test_names_of_particular_places_are_never_treated_as_categories(phrase):
    assert category_rule(phrase) is None


def test_category_rules_decide_membership_from_catalog_category_or_name():
    shopping, museum = category_rule("shopping"), category_rule("museum")
    assert shopping.accepts("BHV", "shopping") and not shopping.accepts("Louvre", "sightseeing")
    assert museum.accepts("Musée d'Orsay", "sightseeing") and museum.accepts("Rijksmuseum", None)
    assert not museum.accepts("Le Carrousel du Louvre", "shopping")


BHV, CARROUSEL_ID, PARK, BON = "wv:wv_1", "wv:wv_2", "wv:wv_3", "wv:wv_4"
SAVED = [(BHV, date(2026, 12, 24), "BHV"), (CARROUSEL_ID, date(2026, 12, 25), "Le Carrousel du Louvre"),
         (PARK, date(2026, 12, 25), "Jardin des Tuileries"), (BON, date(2026, 12, 26), "Le Bon Marché")]
CATEGORIES = {BHV: "shopping", CARROUSEL_ID: "shopping", PARK: "nature", BON: "shopping"}


def entities(mandatory=(), suggest=None, planned=None):
    ids = {key: UUID(int=index + 1) for index, (key, _, _) in enumerate(SAVED)}
    proposal = SimpleNamespace(mandatory_aliases={key: key for key in mandatory})
    request = SimpleNamespace(mandatory_poi_ids=tuple(mandatory))
    found = ReplanEntities.__new__(ReplanEntities)
    found.saved, found.identities, found.categories = SAVED, ids, CATEGORIES
    found.names = {key: name for key, _, name in SAVED}
    found.snapshot = SimpleNamespace(proposal=proposal, request=request)
    found.suggest = suggest

    async def existing(name):
        for key, _, label in SAVED:
            if label == name:
                return ResolvedPOI(catalog_id=key, canonical_poi_id=ids[key], name=label)
        raise ReplanRejected("planning_unavailable", "poi_not_found")

    async def nearby(name):
        if name in (planned or {}):
            return planned[name]
        raise ReplanRejected("planning_unavailable", "poi_not_found")

    found.existing, found.nearby = existing, nearby
    return found


def run(coroutine):
    return asyncio.run(coroutine)


def test_one_optional_shopping_visit_on_the_stated_date_is_chosen():
    chosen = run(entities().existing_by_category(category_rule("shopping"), date(2026, 12, 25)))
    assert chosen.name == "Le Carrousel du Louvre"                              # the only shopping visit on that date
    assert run(entities().existing_by_category(category_rule("shopping"))).name == "BHV"   # no date: first in itinerary order


def test_mandatory_shopping_visits_are_skipped_and_never_chosen_when_optional_ones_exist():
    chosen = run(entities(mandatory=(BHV,)).existing_by_category(category_rule("shopping")))
    assert chosen.name == "Le Carrousel du Louvre"


def test_when_every_matching_visit_is_mandatory_the_request_is_refused_with_their_names():
    with pytest.raises(ReplanRejected) as rejected:
        run(entities(mandatory=(BHV,)).existing_by_category(category_rule("shopping"), date(2026, 12, 24)))
    assert rejected.value.result.reason == "mandatory_poi" and [c.name for c in rejected.value.result.choices] == ["BHV"]


def test_no_visit_of_the_category_on_that_date_is_not_found():
    with pytest.raises(ReplanRejected) as rejected:
        run(entities().existing_by_category(category_rule("museum"), date(2026, 12, 24)))
    assert rejected.value.result.reason == "poi_not_found"


def test_a_date_outside_the_saved_days_is_reported_not_guessed():
    with pytest.raises(ReplanRejected) as rejected:
        run(outgoing_visit(entities(), "shopping center", "2026-12-30"))
    assert rejected.value.result.reason == "day_unavailable"
    with pytest.raises(ReplanRejected) as rejected:
        run(outgoing_visit(entities(), "BHV", "2026-12-26"))                      # the named visit is on another day
    assert rejected.value.result.reason == "day_unavailable"
    assert run(outgoing_visit(entities(), "BHV", "2026-12-24")).name == "BHV"


def test_the_incoming_place_is_the_best_ranked_museum_that_is_not_already_planned():
    orsay = ResolvedPOI(catalog_id="wv:wv_9", canonical_poi_id=UUID(int=50), name="Musée d'Orsay")
    already = ResolvedPOI(catalog_id=PARK, canonical_poi_id=UUID(int=3), name="Musée du Jardin")

    async def suggest(rule):
        assert rule.key == "museum"
        return ["Musée du Jardin", "Musée Inconnu", "Musée d'Orsay"]

    found = entities(suggest=suggest, planned={"Musée du Jardin": already, "Musée d'Orsay": orsay})
    assert run(found.nearby_by_category(category_rule("museum"))).name == "Musée d'Orsay"
    with pytest.raises(ReplanRejected) as rejected:
        run(entities(suggest=suggest).nearby_by_category(category_rule("museum")))
    assert rejected.value.result.reason == "poi_not_found"
    with pytest.raises(ReplanRejected) as rejected:                               # category requests unavailable: clarification
        run(entities().nearby_by_category(category_rule("museum")))
    assert rejected.value.result.reason == "name_replacement"


def test_a_category_replacement_becomes_one_real_replace_edit_and_mandatory_visits_stay():
    plan = fixture(count=4, days=days_for(2), mandatory=(IDS[0],))
    mall = ResolvedPOI(catalog_id=IDS[1], canonical_poi_id=UUID(int=2), name="BHV")
    orsay = ResolvedPOI(catalog_id=IDS[3], canonical_poi_id=UUID(int=3), name="Musée d'Orsay")
    resolver = SimpleNamespace(
        identities={IDS[1]: mall.canonical_poi_id, IDS[0]: UUID(int=100)},
        snapshot=SimpleNamespace(proposal=SimpleNamespace(mandatory_aliases={IDS[0]: IDS[0]})),
        saved=[(IDS[1], plan.request.days[0].date, "BHV")], suggest=object(),
        existing_by_category=lambda rule, on_date=None: _value(mall), nearby_by_category=lambda rule: _value(orsay),
        existing=lambda name: _value(mall), nearby=lambda name: _value(orsay))
    edit = {"operation": "replace_poi", "name": "shopping center", "replacement": "museum", "replacement_kind": "category",
            "day_requested": False, "visit_date": plan.request.days[0].date.isoformat()}
    change, revised = run(resolve_changes(plan.request, plan.trip, ChangeSet.model_validate(
        {"scope": "full_trip", "changes": [edit]}), plan.destination.timezone, resolver))
    assert change.operation == "replace_poi" and change.removed.name == "BHV" and change.added.name == "Musée d'Orsay"
    assert IDS[1] in revised.excluded_poi_ids and IDS[3] in revised.mandatory_poi_ids and IDS[0] in revised.mandatory_poi_ids


async def _value(value):
    return value


def test_the_tool_schema_exposes_the_visit_date_as_a_required_nullable_slot():
    schema = ChangeSet.model_json_schema()["$defs"]["ReplacePOI"]
    assert "visit_date" in schema["required"] and set(schema["required"]) == set(schema["properties"])
    assert ReplacePOI.model_validate({"operation": "replace_poi", "name": "a", "replacement": "b", "replacement_kind": "named",
                                      "day_requested": False}).visit_date is None


# ---- 6: weather-aware answers ----------------------------------------------------------------------------------------------

def forecast_day(day, rain):
    return WeatherDay(date=day, temperature_min=5.0, temperature_max=9.0, precipitation_probability_max=90 if rain else 5,
                      precipitation_sum=6.0 if rain else 0.0, wind_speed_max=10.0, weather_code=63 if rain else 3,
                      condition="rain" if rain else "cloudy", missing_fields=())


def visit(name, setting, strength="strong", mandatory=False, category=None):
    return VisitOverview(name=name, position=1, setting={"setting": setting, "strength": strength, "inferred": True},
                         mandatory=mandatory, category=category)


def itinerary():
    from backend.agents.contracts import ItineraryVisit
    from uuid import uuid4
    items = [ItineraryVisit(id=uuid4(), poi_id=uuid4(), name="Musée d'Orsay", date=date(2026, 12, 24), position=1,
                            planned_start=None, planned_end=None)]
    days = [DayOverview(date=date(2026, 12, 24), weekday="Thursday", visit_count=1, visits=[visit("Musée d'Orsay", "indoor")]),
            DayOverview(date=date(2026, 12, 26), weekday="Saturday", visit_count=4, visits=[
                visit("Jardin des Tuileries", "outdoor"), visit("Pont Neuf", "outdoor", mandatory=True),
                visit("Place Vendôme", "unknown", "none"), visit("Louvre", "indoor")])]
    return ItineraryResult(status="ok", items=items, days=days)


def forecast(*days, outside=()):
    from backend.agents.context_contracts import MissingWeatherPeriod
    return WeatherResult(status="partial_forecast" if outside else "forecast", destination="Paris", days=tuple(days),
                         unavailable_periods=tuple(MissingWeatherPeriod(start=a, end=b, reason="outside_forecast") for a, b in outside))


@pytest.mark.parametrize("locale", ["en", "he", "ru"])
def test_the_trip_wide_advice_names_outdoor_visits_of_adverse_days_only(locale):
    text = weather_outdoor_advice(locale, itinerary(), forecast(forecast_day(date(2026, 12, 24), False),
                                                                 forecast_day(date(2026, 12, 26), True)))
    assert "26/12" in text and "24/12" not in text.split("\n\n")[1]
    assert "Jardin des Tuileries" in text                                   # optional, confidently outdoor: a swap candidate
    assert text.count("Pont Neuf") == 1 and "Place Vendôme" in text         # mandatory visit kept (named once); unknown stays
    assert "Musée d'Orsay" not in text and "Louvre" not in text             # indoor visits are not swap candidates
    assert "Active itinerary" not in text and "09:" not in text            # never the raw itinerary list


def test_dry_forecast_means_no_swaps_and_the_horizon_is_stated():
    text = weather_outdoor_advice("en", itinerary(), forecast(forecast_day(date(2026, 12, 24), False),
                                                                outside=[(date(2026, 12, 26), date(2026, 12, 27))]))
    assert "no swaps are needed" in text and "26/12-27/12" in text and "Nothing in your itinerary was changed" in text


def test_the_fallback_for_a_weather_question_is_the_advice_and_not_the_itinerary_list():
    results = [itinerary(), forecast(forecast_day(date(2026, 12, 26), True))]
    text = fallback_message("he", results, "אם צפוי גשם, אילו אטרקציות במסלול שלי כדאי להחליף במקומות מקורים?")
    assert "Jardin des Tuileries" in text and "מסלול פעיל" not in text
    assert [type(item).__name__ for item in fallback_evidence(results)] == ["WeatherResult"]


def test_the_fallback_for_a_change_request_is_a_short_honest_message_never_a_raw_itinerary_list():
    results = [itinerary()]
    for question, language in (("תחליף לי בתאריך 24.12 מרכז קניות אחד למוזיאון במקומו", "he"),
                               ("Replace one shopping centre with a museum", "en"),
                               ("Замени один торговый центр на музей", "ru")):
        text = fallback_message(language, results, question)
        assert "Musée d'Orsay" not in text and "did not change" in text or "לא שיניתי" in text or "ничего не изменил" in text


def test_the_fallback_still_shows_the_itinerary_when_that_is_what_was_asked():
    assert "Musée d'Orsay" in fallback_message("en", [itinerary()], "show my itinerary")


def test_several_weather_selectors_are_accepted_only_when_they_name_the_same_day():
    trip = SimpleNamespace(start_date=date(2026, 12, 24), end_date=date(2026, 12, 27))
    today = date(2026, 12, 22)
    same = requested_dates(trip, WeatherArgs(day_number=3, day_date="2026-12-26", relative_day=None), today)
    assert same == (date(2026, 12, 26), date(2026, 12, 26))
    with pytest.raises(ValueError):
        requested_dates(trip, WeatherArgs(day_number=3, day_date="2026-12-25", relative_day=None), today)
    assert requested_dates(trip, WeatherArgs(day_number=None, day_date=None, relative_day=None), today) == (
        date(2026, 12, 24), date(2026, 12, 27))                                  # no selector: the whole saved trip


# ---- the assistant turn end to end (scripted model, mocked planner) ------------------------------------------------------

from test_agents import READ, chat, setup  # noqa: E402,F401
from test_stage_617_assistant import Conversational, FakeStore, Weather, many, trip_dates  # noqa: E402
from test_stage_619_assistant import PREVIEW, ready_result  # noqa: E402
from backend.agents import planning_agent  # noqa: E402
from backend.agents.context_contracts import WEATHER_TOOL  # noqa: E402
from backend.agents.provider import ProviderOutputFailure  # noqa: E402
from test_weather_and_knowledge import weather_args  # noqa: E402
from test_agents import agent_catalog  # noqa: E402,F401


@pytest.fixture(autouse=True)
def fake_conversation_store(monkeypatch):
    monkeypatch.setattr("backend.trips.ConversationStore", FakeStore)


@pytest.mark.parametrize("message", [
    "אם צפוי גשם, אילו אטרקציות במסלול שלי כדאי להחליף במקומות מקורים?",
    "If it rains, which attractions in my itinerary should I swap for indoor places?",
    "Если будет дождь, какие места в моём маршруте стоит заменить на закрытые?",
])
def test_a_trip_wide_weather_question_that_the_model_cannot_finish_gets_the_advice_not_the_itinerary(setup, message):
    provider = Conversational(many((READ, {}), (WEATHER_TOOL, weather_args())), ProviderOutputFailure("decision_schema"))
    app, _ = setup(provider, weather_provider=Weather(), trip_dates=trip_dates())
    data = chat(app, message).json()
    assert data["code"] != "invalid_tool_arguments" and data["trace"]["failure_stage"] == "decision_schema"
    assert "Active itinerary" not in data["message"] and "מסלול פעיל, גרסה" not in data["message"]
    assert "Nothing in your itinerary was changed" in data["message"] or "דבר במסלול שלכם לא שונה" in data["message"] \
        or "Ваш маршрут не изменён" in data["message"]


def test_a_failed_replacement_turn_never_ends_in_a_raw_itinerary_list(setup, monkeypatch):
    async def never(self, session, context, args):
        raise AssertionError("the planner must not run when the model produced no valid call")

    monkeypatch.setattr(planning_agent.PlanningAgent, "preview_changes", never)
    provider = Conversational(many((READ, {})), ProviderOutputFailure("output_item"))
    app, _ = setup(provider)
    data = chat(app, "תחליף לי בתאריך 24.12 מרכז קניות אחד למוזיאון במקומו").json()
    assert data["outcome"] == "answered" or data["outcome"] == "failed"
    assert "מסלול פעיל, גרסה" not in data["message"] and "לא שיניתי דבר" in data["message"]


def test_a_category_replacement_reaches_the_planner_as_a_replace_edit_with_the_date(setup, monkeypatch):
    seen = []

    async def preview_changes(self, session, context, args):
        seen.append(args)
        return ready_result()

    monkeypatch.setattr(planning_agent.PlanningAgent, "preview_changes", preview_changes)
    edit = {"scope": "full_trip", "changes": [{"operation": "replace_poi", "name": "shopping center", "replacement": "museum",
                                               "replacement_kind": "category", "day_requested": False,
                                               "visit_date": "2026-12-24"}]}
    from test_agents import action
    from test_stage_624 import final
    provider = Conversational(many((READ, {}), (PREVIEW, edit)),
                              final("הצעה מוכנה לבדיקתכם. דבר לא נשמר עד לאישור.", 1, 2, language="he", claim="ready"))
    app, _ = setup(provider)
    data = chat(app, "תחליף לי בתאריך 24.12 מרכז קניות אחד למוזיאון במקומו").json()
    [args] = seen
    assert args.changes[0].replacement_kind == "category" and args.changes[0].visit_date == "2026-12-24"
    assert data["outcome"] == "preview" and data["action_state"] == "proposal_ready"


def test_the_instructions_cover_trip_wide_weather_category_replacements_and_named_places():
    from backend.agents.provider import CONVERSATIONAL_INSTRUCTIONS as text
    for fragment in ("NEVER ask the user for a single date", "do NOT call\n  preview_trip_changes", "replacement_kind \"category\"",
                     "visit_date", "keep the ORIGINAL request", "pass the place\n  the user NAMED"):
        assert fragment in text.replace("\r\n", "\n"), fragment


# ---- 3b: the website named by the catalog is a pointer, never a verified fact -----------------------------------------------

def test_the_catalog_website_is_offered_only_for_a_single_public_http_address(tmp_path):
    import duckdb
    from backend.catalog_identity import TrustedPOICatalog
    from backend.db import DuckDBQueryService
    path = tmp_path / "pois.parquet"
    duckdb.connect().execute(f"""COPY (SELECT * FROM (VALUES
        ('p1', 'http://www.louvre.fr/'), ('p2', ''), ('p3', 'javascript:alert(1)'), ('p4', 'http://127.0.0.1/admin'),
        ('p5', 'https://a.example/'), ('p5', 'https://b.example/')) t(poi_id, url)) TO '{path.as_posix()}' (FORMAT PARQUET)""")
    catalog = TrustedPOICatalog.__new__(TrustedPOICatalog)
    catalog._db, catalog._path = DuckDBQueryService(), path
    assert catalog.listed_website("p1") == "http://www.louvre.fr/"
    assert catalog.listed_website("p2") is None and catalog.listed_website("p3") is None
    assert catalog.listed_website("ext:abc") is None and catalog.listed_website("p5") is None   # conflicting listings: none
    with pytest.raises(Exception):
        catalog.listed_website("p4") or (_ for _ in ()).throw(Exception("none"))
