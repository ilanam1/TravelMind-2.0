"""Stage 6.17-R1: attraction identity resolution, clarification persistence and ordering (deterministic, no paid calls)."""

import asyncio
from dataclasses import replace
from uuid import uuid4

import duckdb
import pytest

from backend.agents.context_contracts import KNOWLEDGE_TOOL
from backend.agents.contracts import ExecutionFailure
from backend.agents.entity_resolution import itinerary_hints, resolve_attraction
from backend.db import DuckDBQueryService
from backend.pois import POISearchService
from test_agents import READ, action, agent_catalog, chat, setup  # noqa: F401
from test_stage_617_assistant import Conversational, FakeStore, answer, stored  # noqa: F401
from test_weather_and_knowledge import profile

PARIS, ROME, BANGKOK = (48.8566, 2.3522, "FR"), (41.9028, 12.4964, "IT"), (13.7563, 100.5018, "TH")
# (poi_id, name, name_en, lat, lon, category, country)
ROWS = [
    ("wv:1", "Louvre", None, 48.8606, 2.3376, "sightseeing", "FR"),
    ("wv:2", "Musée du Louvre", None, 48.8607, 2.3377, "sightseeing", "FR"),
    ("wv:3", "The Louvre", None, 48.8606, 2.3375, "sightseeing", "FR"),
    ("osm:4", "Musée du Louvre", "Louvre Museum", 48.8610, 2.3380, "sightseeing", "FR"),
    ("wv:5", "Hôtel de la Place du Louvre", None, 48.8601, 2.3412, "accommodation", "FR"),
    ("wv:6", "Le Carrousel du Louvre", None, 48.8620, 2.3331, "shopping", "FR"),
    ("wv:7", "Eglise Saint-Germain-des-Prés", None, 48.8540, 2.3350, "sightseeing", "FR"),
    ("wv:8", "Saint-Germain l'Auxerrois", None, 48.8599, 2.3408, "sightseeing", "FR"),
    ("wv:9", "Musée Rodin", None, 48.8553, 2.3158, "sightseeing", "FR"),
    ("wv:10", "Rodin Museum", None, 48.8554, 2.3159, "sightseeing", "FR"),
    ("osm:11", "Colosseo", "Colosseum", 41.8902, 12.4922, "sightseeing", "IT"),
    ("wv:12", "Colosseum", None, 41.8896, 12.4925, "sightseeing", "IT"),
    ("osm:13", "พระบรมมหาราชวัง", "Grand Palace", 13.7500, 100.4913, "sightseeing", "TH"),
    ("wv:14", "Grand Palace", None, 13.7502, 100.4915, "sightseeing", "TH"),
    ("wv:15", "Twin Park", None, 48.8700, 2.3000, "nature", "FR"),
    ("wv:16", "Twin Park", None, 48.8300, 2.4000, "nature", "FR"),
    ("wv:17", "Sagrada Familia", None, 41.4036, 2.1744, "accommodation", "ES"),
    ("wv:18", "Basílica de la Sagrada Família", None, 41.4036, 2.1744, "sightseeing", "ES"),
]


@pytest.fixture(scope="module")
def pois(tmp_path_factory):
    path = tmp_path_factory.mktemp("r1") / "pois.parquet"
    with duckdb.connect() as db:
        db.execute("CREATE TABLE r (poi_id VARCHAR, name VARCHAR, name_en VARCHAR, latitude DOUBLE, longitude DOUBLE, "
                   "cat VARCHAR, cc VARCHAR)")
        db.executemany("INSERT INTO r VALUES (?, ?, ?, ?, ?, ?, ?)", ROWS)
        db.sql("""SELECT poi_id, name, name_en, NULL::VARCHAR AS wv_name, NULL::VARCHAR AS osm_name_raw, latitude, longitude,
                         cat AS travel_category, cc AS country_iso2_for_use, 'wv_only' AS source_type,
                         NULL::VARCHAR AS osm_source_id, NULL::VARCHAR AS wv_source_id FROM r""").write_parquet(str(path))
    return POISearchService(DuckDBQueryService(), path)


def resolve(pois, name, where=PARIS, **kwargs):
    return resolve_attraction(pois, *where[:2], where[2], name, **kwargs)


@pytest.mark.parametrize("name", ["Louvre", "Louvre Museum", "Musée du Louvre", "musee du louvre", "the louvre"])
def test_hebrew_louvre_history_request_resolves_one_place_from_duplicate_records(pois, name):
    # A and B: the model passes a Latin spelling for the user's Hebrew question; four records are one place.
    result = resolve(pois, name)
    assert result.status == "resolved" and len(result.place.members) == 4
    assert result.place.best.poi.category == "sightseeing"
    assert all(member.poi.category == "sightseeing" for member in result.place.members)  # hotel and shop never merge in


def test_multilingual_alias_and_cross_script_records_are_one_attraction_in_other_destinations(pois):
    # C: the Latin catalog name and the English alias of a local-script record are the same physical place.
    assert resolve(pois, "Colosseum", ROME).status == "resolved"
    assert resolve(pois, "Colosseo", ROME).status == "resolved"
    grand = resolve(pois, "Grand Palace", BANGKOK)
    assert grand.status == "resolved" and {m.poi.poi_id for m in grand.place.members} == {"osm:13", "wv:14"}


def test_reasonable_spelling_variations_still_resolve(pois):
    assert resolve(pois, "Colloseum", ROME).status == "resolved"
    assert resolve(pois, "Nonexistent Wonder").status == "not_found"


def test_translated_generic_word_is_not_a_second_attraction(pois):
    result = resolve(pois, "Rodin")
    assert result.status == "resolved" and len(result.place.members) == 2


def test_genuinely_different_places_stay_ambiguous_with_distinguishable_choices(pois):
    # D
    result = resolve(pois, "Saint Germain")
    assert result.status == "ambiguous" and len(result.places) == 2
    assert {place.best.poi.name for place in result.places} == {"Eglise Saint-Germain-des-Prés", "Saint-Germain l'Auxerrois"}
    twin = resolve(pois, "Twin Park")
    assert twin.status == "ambiguous" and len({place.best.poi.latitude for place in twin.places}) == 2


def test_itinerary_context_resolves_otherwise_ambiguous_names(pois):
    token = itinerary_hints.set((("Saint-Germain l'Auxerrois", 48.8599, 2.3408),))
    try:
        result = resolve(pois, "Saint Germain")
    finally:
        itinerary_hints.reset(token)
    assert result.status == "resolved" and result.place.best.in_itinerary
    assert result.place.best.poi.name == "Saint-Germain l'Auxerrois"


def test_category_prefers_the_attraction_over_a_same_named_hotel(pois):
    result = resolve(pois, "Sagrada Familia", (41.4036, 2.1744, "ES"))
    assert result.status == "resolved" and result.place.best.poi.category == "sightseeing"


# ---- Clarification persistence, ordering and continuation --------------------------------------------------------

def twin_setup(setup, agent_catalog, tmp_path, provider):
    path = tmp_path / "twin.parquet"
    with duckdb.connect() as db:
        db.read_parquet(str(agent_catalog.pois_path)).project(
            "* REPLACE (CASE WHEN poi_id IN ('first','second') THEN 'Twin Name' ELSE name END AS name), "
            "NULL::VARCHAR AS article_id, NULL::VARCHAR AS article_title, NULL::VARCHAR AS matching_method, "
            "NULL::VARCHAR AS resolution_status").write_parquet(str(path))
    return setup(provider, settings=replace(agent_catalog, pois_path=path))


def test_clarification_is_persisted_in_order_and_the_answer_continues_the_original_question(
        setup, stored, agent_catalog, tmp_path):
    # E, G, H, I: ambiguous name -> saved clarification -> user choice -> answer to the ORIGINAL question.
    ask = profile("attraction", "Twin Name", "history")
    provider = Conversational(
        action(KNOWLEDGE_TOOL, ask), answer("איזה Twin Name התכוונת? יש שניים בקרבת היעד.", 1),
        action(KNOWLEDGE_TOOL, profile("attraction", "Fixture Cafe", "history")),
        answer("זו הקדמה כללית שלא אומתה: ההיסטוריה של המקום.", 1, basis="general"))
    app, _ = twin_setup(setup, agent_catalog, tmp_path, provider)
    first = chat(app, "ספר לי על ההיסטוריה של Twin Name", client_request_id=str(uuid4())).json()
    assert first["outcome"] == "clarification" and first["code"] == "clarify_knowledge_entity"
    assert first["message_id"] and first["evidence"][0]["status"] == "ambiguous_attraction"
    assert not (first["evidence"][0]["choices"][0].get("in_itinerary"))
    second = chat(app, "הכוונה לקפה", thread_id=first["thread_id"], client_request_id=str(uuid4())).json()
    rows = stored.last.rows
    assert [row["role"] for row in rows] == ["user", "assistant", "user", "assistant"]
    assert [row["seq"] for row in rows] == sorted(row["seq"] for row in rows)
    assert rows[1]["metadata"]["outcome"] == "clarification" and rows[1]["content"].startswith("איזה Twin Name")
    history = provider.requests[2].history  # the saved clarification is model context for the follow-up
    assert [item.role for item in history] == ["user", "assistant"] and "איזה Twin Name" in history[1].content
    assert second["outcome"] == "answered" and second["knowledge_basis"] == "general"
    assert second["thread_id"] == first["thread_id"]


def test_unfinished_model_clarification_is_still_saved_but_plain_failures_are_not(
        setup, stored, agent_catalog, tmp_path):
    # The model could not write the question: the verified fixed clarification is shown AND stored (the reported defect).
    provider = Conversational(action(KNOWLEDGE_TOOL, profile("attraction", "Twin Name", "history")),
                              ExecutionFailure("invalid_model_output"))
    app, _ = twin_setup(setup, agent_catalog, tmp_path, provider)
    data = chat(app, "Tell me about Twin Name", client_request_id=str(uuid4())).json()
    assert data["outcome"] == "clarification" and data["message_id"] and "Which one do you mean" in data["message"]
    assert [row["role"] for row in stored.last.rows] == ["user", "assistant"]
    assert stored.last.rows[1]["metadata"]["outcome"] == "clarification"

    provider = Conversational(ExecutionFailure("invalid_model_output"))
    app, _ = twin_setup(setup, agent_catalog, tmp_path, provider)
    failed = chat(app, "hello", client_request_id=str(uuid4())).json()
    assert failed["outcome"] == "failed" and failed["message_id"] is None
    assert [row["role"] for row in stored.last.rows] == ["user"]


def test_clarification_retry_with_the_same_request_id_does_not_duplicate_rows(setup, stored, agent_catalog, tmp_path):
    # J: replay returns the saved clarification without another model call or write.
    provider = Conversational(action(KNOWLEDGE_TOOL, profile("attraction", "Twin Name", "history")),
                              answer("Which Twin Name do you mean?", 1, language="en"))
    app, _ = twin_setup(setup, agent_catalog, tmp_path, provider)
    request_id = str(uuid4())
    first = chat(app, "History of Twin Name?", client_request_id=request_id).json()
    again = chat(app, "History of Twin Name?", thread_id=first["thread_id"], client_request_id=request_id).json()
    assert again["replayed"] is True and again["outcome"] == "clarification" and again["message"] == first["message"]
    assert len(provider.requests) == 2 and [row["role"] for row in stored.last.rows] == ["user", "assistant"]
