import re
from unicodedata import name as unicode_name, normalize

from .features import category_key
from ..discovery_store import km_between
from ..pois import normalized_poi_name

Suggestion = tuple[str, str | None, float, float]
# Words that never distinguish one attraction from another when a listing adds or drops them.
STOPWORDS = frozenset({"the", "de", "la", "le", "du", "des", "of", "di", "del", "della", "el", "los", "las", "and",
                       "et", "y", "e", "a", "an", "il", "lo", "l", "d", "der", "die", "das", "von", "van", "het"})
DESCRIPTORS = frozenset({"museum", "cathedral", "tower", "palace", "church", "park", "market", "temple", "castle",
                         "gallery", "basilica", "square", "fountain", "bridge", "monument", "garden", "gardens",
                         # the same generic kinds of place in other Latin-script languages (accents are stripped)
                         "musee", "museo", "museu", "muzeum", "museen", "cathedrale", "catedral", "cattedrale",
                         "kathedrale", "tour", "torre", "turm", "palais", "palazzo", "palacio", "palast", "eglise",
                         "iglesia", "chiesa", "kirche", "igreja", "parc", "parque", "parco", "marche", "mercado",
                         "mercato", "markt", "temple", "tempio", "chateau", "castillo", "castello", "schloss",
                         "galerie", "galeria", "galleria", "basilique", "basilica", "place", "plaza", "piazza",
                         "platz", "fontaine", "fontana", "brunnen", "pont", "puente", "ponte", "jardin", "jardines",
                         "giardino", "garten", "monument", "monumento", "denkmal"})


def is_latin(text: str | None) -> bool:
    letters = [char for char in text or "" if char.isalpha()]
    return bool(letters) and all("LATIN" in unicode_name(char, "") for char in letters)


def display_names(name: str, metadata: dict) -> tuple[str, str | None]:
    """English-first display name and, when it differs in script, the original local name.

    Order: catalog English name, the source name when already Latin, Wikivoyage name, raw OSM name, original.
    Nothing is translated or transliterated; the original name is the fallback.
    """
    for candidate in (metadata.get("name_en"), name, metadata.get("wv_name"), metadata.get("osm_name_raw")):
        if isinstance(candidate, str) and candidate.strip() and is_latin(candidate):
            display = " ".join(candidate.split())
            return display, (name if name and not is_latin(name) else None)
    return name, None


def names_destination(name: str, city: str | None) -> bool:
    """A listing that only names the destination ("Paris", "Paris, France") is the city, not an attraction in it."""
    if not city:
        return False
    label, target = alias_label(name), alias_label(city)
    if not target:
        return False
    head, _, tail = name.partition(",")
    return label == target or (bool(tail.strip()) and "," not in tail and len(tail.split()) <= 3 and alias_label(head) == target)


def _tokens(label: str) -> set[str]:
    return {token for token in label.split() if token not in STOPWORDS}


def names_compatible(first: str, second: str, distance_km: float) -> bool:
    """Same-point listings whose names agree beyond word order, articles and generic descriptors.

    Identical labels are handled by callers. Here a name that only adds a generic descriptor matches within
    20 m, and names sharing at least two words (and 60% of the shorter name) match only at the same point
    (5 m). Differing numbers (branch 1 vs 2) never match.
    """
    a, b = _tokens(alias_label(first)), _tokens(alias_label(second))
    if not a or not b or {t for t in a if t.isdigit()} != {t for t in b if t.isdigit()}:
        return False
    shorter, longer = (a, b) if len(a) <= len(b) else (b, a)
    shared = shorter & longer
    if shorter <= longer and (longer - shorter) <= DESCRIPTORS and distance_km <= .02:
        return True
    # A differing generic descriptor (cathedral vs museum) names a different attraction in the same place.
    return (distance_km <= .005 and len(shared) >= 2 and len(shared) / len(shorter) >= .6
            and not ((a ^ b) & DESCRIPTORS))


def alias_label(value: str) -> str:
    # Thai combining marks are part of venue names and cannot be discarded as accents.
    if any("\u0e00" <= char <= "\u0e7f" for char in value):
        return " ".join(normalize("NFKC", value).casefold().split())
    return normalized_poi_name(value)


def recommendation_labels(name: str, metadata: dict) -> tuple[set[str], str | None, str | None]:
    english = metadata.get("name_en") or None
    labels = {alias_label(label) for label in (
        name, english, metadata.get("osm_name_raw"), metadata.get("wv_name"),
    ) if label}
    ids = {value for key in ("wikidata", "wikidata_osm", "wikidata_wv")
           if (value := metadata.get(key)) and re.fullmatch(r"Q[1-9][0-9]*", value)}
    return labels - {""}, next(iter(ids)) if len(ids) == 1 else None, english


def alias_duplicate(candidate: Suggestion, labels: set[str], qid: str | None,
                    previous: Suggestion, other_labels: set[str], other_qid: str | None) -> bool:
    _, category, latitude, longitude = candidate
    _, other_category, other_latitude, other_longitude = previous
    if not category or category_key(category) != category_key(other_category):
        return False
    if qid and other_qid:
        return qid == other_qid and km_between(latitude, longitude, other_latitude, other_longitude) <= .15
    meters = km_between(latitude, longitude, other_latitude, other_longitude)
    return (bool(labels & other_labels) and meters <= .035) or any(
        names_compatible(first, second, meters) for first in labels for second in other_labels)


def suggestion_label(name: str, city: str | None) -> str:
    label = alias_label(name)
    suffixes = [" cathedral"]
    if city:
        suffixes.append(" de " + normalized_poi_name(city))
    for suffix in suffixes:
        if label.endswith(suffix) and len(label.removesuffix(suffix).split()) >= 2:
            return label.removesuffix(suffix)
    return label


def near_duplicate(candidate: Suggestion, previous: list[Suggestion], city: str | None = None) -> bool:
    name, category, latitude, longitude = candidate
    label = suggestion_label(name, city)
    if not label or not category:
        return False
    return any(
        category_key(category) == category_key(other_category) and (
            (label == suggestion_label(other_name, city)
             and km_between(latitude, longitude, other_latitude, other_longitude) <= .035)
            or names_compatible(name, other_name, km_between(latitude, longitude, other_latitude, other_longitude)))
        for other_name, other_category, other_latitude, other_longitude in previous
    )
