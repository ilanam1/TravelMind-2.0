"""Stage 6.14: Wikidata-verified thumbnails, English-first display names and conservative duplicate collapse."""
import asyncio
import json

import httpx
import pytest

import backend.attraction_images as images
from backend.attraction_images import AttractionImageResolver, plain_text, qids_for
from backend.discovery_store import DiscoveryOverlay
from backend.recommendations.near_duplicates import (
    alias_duplicate, display_names, is_latin, names_compatible, names_destination, near_duplicate, recommendation_labels,
)

THUMB = "https://upload.wikimedia.org/wikipedia/commons/thumb/a/ab/Tower.jpg/320px-Tower.jpg"
FILE_PAGE = "https://commons.wikimedia.org/wiki/File:Tower.jpg"


class Requests:
    def __init__(self, *, fail=False, thumb=THUMB, p18=True):
        self.calls, self.fail, self.thumb, self.p18 = [], fail, thumb, p18

    def __call__(self, request):
        self.calls.append(request.url.host)
        assert "TravelMind" in request.headers["user-agent"]
        if self.fail:
            return httpx.Response(503)
        if request.url.host == "www.wikidata.org":
            claims = {"P18": [{"rank": "normal", "mainsnak": {"datavalue": {"value": "Tower.jpg"}}}]} if self.p18 else {}
            return httpx.Response(200, json={"entities": {q: {"claims": claims} for q in request.url.params["ids"].split("|")}})
        assert request.url.params["iiurlwidth"] == "320" and request.url.params["titles"] == "File:Tower.jpg"
        return httpx.Response(200, json={"query": {"pages": {"1": {"title": "File:Tower.jpg", "imageinfo": [{
            "thumburl": self.thumb, "descriptionurl": FILE_PAGE, "extmetadata": {
                "Artist": {"value": '<a href="//x">Jane <b>Doe</b></a>'}, "LicenseShortName": {"value": "CC BY-SA 4.0"},
                "LicenseUrl": {"value": "https://creativecommons.org/licenses/by-sa/4.0"}}}]}}}})


def resolver(tmp_path, handler, monkeypatch, metadata):
    monkeypatch.setattr(images, "identity_labels", lambda *_: metadata)
    return AttractionImageResolver(DiscoveryOverlay(tmp_path / "o.sqlite"), None, tmp_path / "c.parquet",
                                   transport=httpx.MockTransport(handler))


def test_verified_wikidata_p18_resolves_with_license_and_attribution_and_is_cached(tmp_path, monkeypatch):
    requests = Requests()
    r = resolver(tmp_path, requests, monkeypatch, {"wv:1": {"wikidata": "Q243", "wikidata_wv": "Q243"}, "osm:2": {"wikidata_osm": "Q243"}})
    first = asyncio.run(r.resolve(["wv:1", "osm:2"]))
    for poi in ("wv:1", "osm:2"):  # both source records share one image association
        image = first[poi]
        assert image.status == "resolved" and image.thumbnail_url == THUMB and image.page_url == FILE_PAGE
        assert image.author == "Jane Doe" and image.license == "CC BY-SA 4.0" and image.provider == "Wikimedia Commons"
        assert image.license_url.startswith("https://creativecommons.org/") and image.retrieved_at
    assert requests.calls == ["www.wikidata.org", "commons.wikimedia.org"]
    reopened = AttractionImageResolver(DiscoveryOverlay(tmp_path / "o.sqlite"), None, tmp_path / "c.parquet",
                                       transport=httpx.MockTransport(lambda _: pytest.fail("cache must be reused")))
    assert asyncio.run(reopened.resolve(["wv:1"]))["wv:1"].status == "resolved"


def test_ambiguous_or_unverified_identity_gets_a_placeholder_without_requests(tmp_path, monkeypatch):
    requests = Requests()
    r = resolver(tmp_path, requests, monkeypatch, {"a": {"wikidata": "Q1", "wikidata_osm": "Q2"}, "b": {"name_en": "Same Name"}})
    result = asyncio.run(r.resolve(["a", "b", "c"]))
    assert [result[k].status for k in "abc"] == ["ambiguous", "none", "none"]
    assert requests.calls == []


def test_provider_failure_degrades_and_is_not_retried_immediately(tmp_path, monkeypatch):
    requests = Requests(fail=True)
    r = resolver(tmp_path, requests, monkeypatch, {"a": {"wikidata": "Q5"}})
    assert asyncio.run(r.resolve(["a"]))["a"].status == "unavailable"
    assert asyncio.run(r.resolve(["a"]))["a"].status == "unavailable"
    assert len(requests.calls) == 1


def test_missing_p18_untrusted_thumbnail_host_and_disabled_mode(tmp_path, monkeypatch):
    (tmp_path / "x").mkdir()
    r = resolver(tmp_path / "x", Requests(p18=False), monkeypatch, {"a": {"wikidata": "Q5"}})
    assert asyncio.run(r.resolve(["a"]))["a"].status == "none"
    (tmp_path / "y").mkdir()
    r = resolver(tmp_path / "y", Requests(thumb="https://evil.example/t.jpg"), monkeypatch, {"a": {"wikidata": "Q5"}})
    assert asyncio.run(r.resolve(["a"]))["a"].status == "none"
    (tmp_path / "z").mkdir()
    monkeypatch.setenv("TRAVELMIND_IMAGES_ALLOW_LIVE", "0")
    r = resolver(tmp_path / "z", lambda _: pytest.fail("disabled mode must not call out"), monkeypatch, {"a": {"wikidata": "Q5"}})
    assert asyncio.run(r.resolve(["a"]))["a"].status == "disabled"


def test_qids_and_text_helpers():
    assert qids_for(["ext:wd:Q12", "x"], {}, {"x": {"Q7"}}) == {"ext:wd:Q12": "Q12", "x": "Q7"}
    assert plain_text('<a href="x">A &amp; <i>B</i></a>') == "A & B"


@pytest.mark.parametrize("name, metadata, display, local", [
    ("ทิพย์สมัย", {"name_en": "Thip Samai"}, "Thip Samai", "ทิพย์สมัย"),
    ("Eiffel Tower", {"wv_name": "Eiffel Tower"}, "Eiffel Tower", None),
    ("ผ่านฟ้าลีลาศ", {}, "ผ่านฟ้าลีลาศ", None),  # no reliable English name: keep the original, never invent one
    ("天安门", {"wv_name": "Tiananmen"}, "Tiananmen", "天安门"),
    ("วัดโพธิ์", {"name_en": "วัดโพธิ์", "wv_name": "Wat Pho"}, "Wat Pho", "วัดโพธิ์"),
])
def test_english_first_display_names_never_translate(name, metadata, display, local):
    assert display_names(name, metadata) == (display, local)
    assert is_latin("Café") and not is_latin("วัด")


def test_duplicate_collapse_is_conservative():
    assert names_compatible("Louvre", "Louvre Museum", .01)
    assert not names_compatible("Pizza Napoli 1", "Pizza Napoli 2", 0)           # branches
    assert not names_compatible("Notre Dame Museum", "Notre Dame Cathedral", 0)  # different attraction, same place
    assert not names_compatible("Louvre", "Louvre Museum", .5)                  # too far apart
    a = ("Cafe Central", "food_drink", 41.0, 12.0)
    assert not near_duplicate(a, [("Cafe Central", "food_drink", 41.0006, 12.0)])  # same name, 66 m apart: two shops
    assert near_duplicate(a, [("Cafe Central", "food_drink", 41.0001, 12.0)])
    labels, qid, _ = recommendation_labels("Cafe Central", {})
    other_labels, other_qid, _ = recommendation_labels("Cafe Central", {"wikidata": "Q9"})
    assert alias_duplicate(a, labels, qid, a, other_labels, other_qid)           # only one side has a verified id
    assert not alias_duplicate(a, {"cafe central"}, "Q9", a, {"cafe central"}, "Q10")  # conflicting verified identities


def test_destination_named_listings_are_not_attractions():
    assert names_destination("Paris", "Paris") and names_destination("Paris, France", "Paris")
    assert not names_destination("Paris Catacombs", "Paris") and not names_destination("Notre-Dame de Paris", "Paris")
    assert not names_destination("Paris", None)


def test_thumbnail_host_observed_from_live_commons_is_accepted(tmp_path, monkeypatch):
    live = "https://thumb.wikimedia.org/wikipedia/commons/thumb/8/85/Tower.jpg/330px-Tower.jpg?utm_source=commons.wikimedia.org"
    r = resolver(tmp_path, Requests(thumb=live), monkeypatch, {"a": {"wikidata": "Q243"}})
    assert asyncio.run(r.resolve(["a"]))["a"].thumbnail_url == live


def test_multilingual_descriptor_equivalence_matches_the_louvre_pair_but_not_neighbours():
    # Real catalog pair: "The Louvre" (no Wikidata id) and "Musée du Louvre" (Q19675) at the same point.
    assert names_compatible("The Louvre", "Musée du Louvre", 0)
    assert not names_compatible("Louvre Pyramid", "Musée du Louvre", 0)           # a different named object
    assert not names_compatible("Musée du Louvre", "Hôtel du Louvre", 0)          # different kind of place
    assert not names_compatible("The Louvre", "Musée du Louvre", .5)              # proximity is required
    labels, qid, _ = recommendation_labels("The Louvre", {})
    other, other_qid, _ = recommendation_labels("Musée du Louvre", {"wikidata": "Q19675"})
    here = ("The Louvre", "sightseeing", 48.861089, 2.33575)
    there = ("Musée du Louvre", "sightseeing", 48.861089, 2.33575)
    assert alias_duplicate(here, labels, qid, there, other, other_qid)
    _, conflicting, _ = recommendation_labels("Musée du Louvre", {"wikidata": "Q1"})
    assert not alias_duplicate(there, other, "Q19675", there, other, conflicting)
