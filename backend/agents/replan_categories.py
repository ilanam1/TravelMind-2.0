"""Category requests inside assistant replacements (Stage 6.26).

A user may say "replace one shopping centre with a good museum" without naming either place. The planner's contracts need two
named catalog places, so the server resolves the category words deterministically:

* the OUTGOING visit is one of the saved visits that belongs to the category (optional visits first; a mandatory visit is never
  chosen while an optional one exists and is never removed at all - the existing protection still applies afterwards),
* the INCOMING place is a recommendation of the category near the trip destination that is not already in the itinerary.

Nothing here changes a plan: the result is still an ordinary replace edit that the planner validates and the user approves. The
vocabulary is generic (English, Hebrew, Russian category words), never a list of places.
"""

import re
from dataclasses import dataclass

from ..attraction_setting import fold
from ..recommendations.preferences import Interest


@dataclass(frozen=True)
class CategoryRule:
    key: str
    interest: Interest | None
    categories: frozenset[str]
    name_pattern: re.Pattern | None = None

    def accepts(self, name: str, category: str | None) -> bool:
        """True when a catalog record (saved visit or candidate) belongs to this category."""
        if self.name_pattern is not None:
            return bool(self.name_pattern.search(fold(name)))
        return (category or "").lower() in self.categories


# Compound names (Rijksmuseum, Kunstmuseum) count: the stem may sit inside a word; "gallery" words must be whole words.
MUSEUM = re.compile(r"museum|musee|museo|museu|muzeum|muzej|muzeu|\b(gallery|galerie|galleria|galeria)\b|музей|מוזיאון")
RULES = {
    "museum": CategoryRule("museum", Interest.MUSEUMS_ART, frozenset(), MUSEUM),
    "shopping": CategoryRule("shopping", Interest.SHOPPING, frozenset({"shopping"})),
    "park": CategoryRule("park", Interest.NATURE, frozenset({"nature"})),
    "food": CategoryRule("food", Interest.FOOD, frozenset({"food_drink"})),
}
VOCABULARY = {
    "museum": "museum museums gallery galleries מוזיאון מוזיאונים גלריה музей музеи галерея",
    "shopping": "shopping mall malls shop shops store stores market markets center centre centres centers department "
                "קניות קניון קניונים מרכז מרכזי חנות חנויות שוק торговый торговые центр центры магазин магазины шопинг рынок",
    "park": "park parks garden gardens פארק פארקים גן גנים парк парки сад сады",
    "food": "restaurant restaurants cafe cafes food eatery מסעדה מסעדות בית קפה אוכל ресторан рестораны кафе еда",
}
# Words that carry no category: articles, quantity, "place", generic praise ("a good museum"), and Hebrew/Russian equivalents.
FILLER = frozenset(fold("a an the one some any another other of place places stop stops spot visit good great nice best famous "
                   "popular classic major main אחד אחת מקום מקומות טוב טובה יפה מפורסם מפורסמת אחר אחרת "
                   "один одна одно место места хороший хорошая известный другой другая").split())
_WORDS = {key: frozenset(fold(value).replace("-", " ").split()) for key, value in VOCABULARY.items()}


def category_rule(text: str) -> CategoryRule | None:
    """The category a phrase consists of, or None when it names (or may name) a particular place."""
    tokens = [token for token in re.split(r"[^\w]+", fold(text)) if token and token not in FILLER]
    if not tokens or len(tokens) > 4:
        return None
    for key, words in _WORDS.items():
        if all(token in words for token in tokens):
            return RULES[key]
    return None
