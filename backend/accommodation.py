"""One shared rule that separates accommodation facilities from tourist attractions.

Why it exists (Stage 6.20): the integrated catalog already labels most lodging (`travel_category = accommodation`), and the
recommendation pool excludes that label. Lodging still leaked through other paths because (a) a record can carry lodging only as
a *secondary* tag (`travelmind_categories = ["food_drink", "accommodation"]`), (b) a few Wikivoyage "sleep" listings carry another
travel category, (c) OSM hotels with no lodging tag are labelled sightseeing/nature/activities, (d) the attraction search paths
(`/pois/search`, the assistant search tool) applied no accommodation filter at all unless a category was given, and (e) external
discovery had no lodging check.

Decision order (the same rule in SQL for the catalog and in Python for single records):
1. STRUCTURED lodging evidence, any of: travel_category / primary_category = accommodation, recommendation_role = lodging,
   Wikivoyage listing_type = sleep, or "accommodation" among travelmind_categories. These exclude the record.
2. NAME evidence, only for records that are *not* otherwise classified as food/nightlife/shopping (sightseeing, nature, activities
   or unclassified) and have no attraction evidence (Wikivoyage see/do listing, any Wikidata id) and no visitor-venue word in the
   name (museum, casino, theatre, town hall, ...): a multilingual lodging word (hotel, hostel, guesthouse, B&B, ...) excludes it.
Everything else stays eligible: Hôtel de Ville / Hôtel des Invalides (Wikivoyage "see"), museums in former hotels, and a restaurant,
bar or casino that is its own record, even when its name contains "hotel".
The rule never deletes or rewrites data; it only keeps lodging out of *new* attraction candidate sets.
"""

import re
import unicodedata
from collections.abc import Iterable, Mapping

ACCOMMODATION = "accommodation"
LODGING_WIKIDATA_CLASSES = frozenset({"Q27686", "Q654772", "Q180846", "Q875157"})  # hotel, hostel, motel, resort
NAME_RULE_CATEGORIES = ("sightseeing", "activities", "nature", "")

_SPACED = (r"hotels?|hostels?|hostal(?:es)?|motels?|aparthotels?|apart hotel|guest ?houses?|b ?& ?b|bed and breakfast|"
           r"albergo|alberghi|ostello|herberg|gasthof|gasthaus|ryokan|otel|отель|отели|гостиниц\w*|хостел|гостевой дом|"
           r"מלון|אכסניה|فندق")
_UNSPACED = r"โรงแรม|เกสต์เฮาส์|ホテル|旅館|旅馆|酒店|宾馆|호텔"
_VENUES = (r"museum|musee|museo|museu|muzeum|gallery|galerie|casino|theatre|theater|teatro|cinema|opera|church|cathedral|"
           r"chapel|temple|library|memorial|monument|town hall|city hall|ville|dieu|invalides|mairie|музей|מוזיאון")


def _pattern(words: str, letter: str) -> str:
    return rf"(^|[^{letter}])({words})([^{letter}]|$)"


# SQL (RE2) uses \p{L}; Python's re has no \p{L}, so its letter class is [^\W\d_].
SQL_LODGING = _pattern(_SPACED, r"\p{L}") + "|" + _UNSPACED
SQL_VENUE = _pattern(_VENUES, r"\p{L}")
_PY_LODGING = re.compile(rf"(?:(?<![^\W\d_])(?:{_SPACED})(?![^\W\d_]))|{_UNSPACED}")
_PY_VENUE = re.compile(rf"(?<![^\W\d_])(?:{_VENUES})(?![^\W\d_])")


def fold(text: str | None) -> str:
    """Lower-case and strip combining marks (Hôtel -> hotel), matching DuckDB's lower(strip_accents(x))."""
    decomposed = unicodedata.normalize("NFD", (text or "").lower())
    return unicodedata.normalize("NFC", "".join(ch for ch in decomposed if not unicodedata.combining(ch)))


def _text(record: Mapping, key: str) -> str:
    value = record.get(key)
    return value.strip().lower() if isinstance(value, str) else ""


def structured_lodging(record: Mapping) -> bool:
    category = _text(record, "travel_category") or _text(record, "category")
    tags = record.get("travelmind_categories")
    return (category == ACCOMMODATION or _text(record, "primary_category") == ACCOMMODATION
            or _text(record, "recommendation_role") == "lodging" or _text(record, "listing_type") == "sleep"
            or (isinstance(tags, str) and f'"{ACCOMMODATION}"' in tags))


def name_lodging(record: Mapping, *, trust_attraction_evidence: bool = True) -> bool:
    category = _text(record, "travel_category") or _text(record, "category")
    if category not in NAME_RULE_CATEGORIES:
        return False
    if trust_attraction_evidence and (_text(record, "listing_type") in ("see", "do") or any(
            _text(record, key) for key in ("wikidata", "wikidata_osm", "wikidata_wv"))):
        return False
    name = fold(record.get("name") if isinstance(record.get("name"), str) else "")
    return bool(_PY_LODGING.search(name)) and not _PY_VENUE.search(name)


def is_accommodation(record: Mapping, *, trust_attraction_evidence: bool = True) -> bool:
    """True when the catalog-style record is an accommodation facility (see the module docstring)."""
    return structured_lodging(record) or name_lodging(record, trust_attraction_evidence=trust_attraction_evidence)


def external_is_accommodation(name: str, category: str | None, wikidata_classes: Iterable[str] = ()) -> bool:
    """Externally discovered place: Wikidata class first, then the name rule (a Wikidata id is not attraction evidence here)."""
    return bool(set(wikidata_classes) & LODGING_WIKIDATA_CLASSES) or is_accommodation(
        {"name": name, "category": category}, trust_attraction_evidence=False)


def _quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def lodging_sql(columns: Iterable[str]) -> str:
    """SQL predicate equivalent to `is_accommodation` over the columns that exist in this catalog file.

    Only columns present in `columns` are referenced, so smaller catalogs (tests, older snapshots) keep working; with just
    `travel_category` the predicate reduces to the pre-6.20 category check."""
    have = set(columns)

    def col(name: str) -> str:
        return f"lower(trim(coalesce({name}, '')))" if name in have else "''"

    structured = [f"{col('travel_category')} = 'accommodation'"]
    structured += [f"{col(name)} = {_quote(value)}" for name, value in (
        ("primary_category", "accommodation"), ("recommendation_role", "lodging"), ("listing_type", "sleep")) if name in have]
    if "travelmind_categories" in have:
        structured.append("coalesce(travelmind_categories, '') LIKE '%\"accommodation\"%'")
    evidence = " || ".join(f"coalesce({name}, '')" for name in ("wikidata", "wikidata_osm", "wikidata_wv") if name in have) or "''"
    folded = "lower(strip_accents(coalesce(name, '')))"
    scope = ", ".join(_quote(value) for value in NAME_RULE_CATEGORIES)
    named = (f"({col('travel_category')} IN ({scope}) AND {col('listing_type')} NOT IN ('see', 'do') "
             f"AND trim({evidence}) = '' AND regexp_matches({folded}, {_quote(SQL_LODGING)}) "
             f"AND NOT regexp_matches({folded}, {_quote(SQL_VENUE)}))")
    return "(" + " OR ".join([*structured, named]) + ")"
