"""Deterministic indoor / outdoor / mixed classification of an attraction (Stage 6.22, C3).

The integrated catalog has no OSM tags, no Wikidata classes and no sub-category: only a coarse `travel_category`
(sightseeing, nature, activities, ...), the place names and (for Wikivoyage records) free text. Attraction Intelligence does not
extract a place's setting. This module therefore combines the evidence that really exists, without any LLM call:

* NAME evidence: multilingual place-type words (museum, park, castle, bridge, ...), matched on accent-folded text.
* CATEGORY evidence: `travel_category = nature` leans outdoor (moderate); other categories carry no setting signal.

Every term has a weight (strong 3, moderate 2, weak 1). The result is `indoor`, `outdoor`, `mixed` or `unknown`:
the best weight of each setting is compared; a tie, or opposing indoor and outdoor evidence of equal weight, is `mixed`; evidence
that points both ways is flagged `conflict` and its strength is lowered one level. Everything is an INFERENCE (never verified), and
`unknown` stays the answer whenever nothing recognisable is present. Compound words follow their head noun
(`Museumplein` is a square, `Stadtpark` a park). The classification of one place never changes a plan by itself: the planner and
the user's approval do that.
"""

import re
import unicodedata
from dataclasses import dataclass

STRENGTH = {3: "strong", 2: "moderate", 1: "weak"}
LEVEL = {"strong": 3, "moderate": 2, "weak": 1, "none": 0}


def fold(text: str) -> str:
    decomposed = unicodedata.normalize("NFD", text.lower())
    return unicodedata.normalize("NFC", "".join(ch for ch in decomposed if not unicodedata.combining(ch)))


# Term syntax (applied to accent-folded text): `word` whole word; `stem*` word prefix; `~suffix` end of a (compound) word;
# `~~inside` anywhere in a word (long, specific stems only). Non-Latin scripts without word spaces use `~~`.
INDOOR_STRONG = (
    "museum museums musee* museo* museu* muzeum* muzea muzej* muzeu* ~~museum ~~muzeum ~~musee ~~museo gallery galleries galeri* "
    "galerie* galeria* aquarium oceanarium theatre theater teatr* teatro* theatr* ~theater ~~theatre opera* operahaus cinema* kino "
    "library bibliothek* bibliotec* biblioteca knihovna planetari* ~~planetari concert~hall konzerthaus philharmoni* "
    "exhibition* escape~room indoor bowling casino* "
    "музей* галере* аквариум* театр* опер* кинотеатр библиотек* планетари* "
    "מוזיאון גלריה אקווריום תיאטרון אופרה קולנוע ספרייה ספריה קניון "
    "~~พิพิธภัณฑ์ ~~หอศิลป์ ~~โรงละคร ~~โรงภาพยนตร์ ~~ห้องสมุด ~~ห้างสรรพสินค้า ~~ศูนย์การค้า "
    "~~博物館 ~~博物馆 ~~美術館 ~~美术馆 ~~水族館 ~~水族馆 ~~図書館 ~~图书馆 ~~劇場 ~~剧场 ~~박물관 ~~미술관"
)
INDOOR_MODERATE = (
    "mall shopping~centre shopping~center shopping~mall department~store "
    "cathedral* kathedral* catedral* cattedral* cathedrale* katedral* basilica* basilique* bazilik* church churches kerk chiesa iglesia eglise "
    "kirche kostel* chram* dom~svateho chapel* kapel* capilla chapelle* mosque* moschea mezquita mosquee moschee synagog* sinagog* "
    "собор* церков* храм* мечеть торговый~центр "
    "קתדרלה כנסייה מסגד בית~כנסת "
)
OUTDOOR_STRONG = (
    "park parks parc* parque* parco* ~park ~parken garden gardens giardin* jardin* jardim* zahrad* ~garten ~tuin tuin* "
    "beach* plage* spiaggia playa praia ~strand "
    "square* piazza* piazzale ~platz ~plein namesti* rynek plac "
    "bridge* pont ponte puente ~brug ~brucke most ponts "
    "viewpoint* lookout belvedere trail* promenade boardwalk waterfront embankment quay "
    "lake* lago lac river* fluss ~fluss island* isola isla eiland waterfall* "
    "cemetery* friedhof hrbitov* "
    "парк* сад* пляж* мост* площад* набережн* озеро река остров* "
    "פארק גן גנים חוף גשר כיכר טיילת אגם נהר "
    "~~公園 ~~公园 ~~庭園 ~~庭园 ~~広場 ~~广场 ~~海岸 ~~橋 ~~桥 ~~公园 ~~หาด ~~สวน ~~สะพาน ~~อุทยาน"
)
OUTDOOR_MODERATE = (
    "fountain* fontana fontaine ~brunnen statue* monument* memorial* obelisk* column* colonnade arch gate hill* mount* mountain* "
    "volcano* canal* mirador sady ~~ถนน "
)
MIXED_STRONG = (
    "zoo zoos zoolog* safari botanic* botanick* botanical botanique botanico arboretum "
    "~~botanic ~~zoo "
)
MIXED_MODERATE = (
    "castle* chateau* schloss* ~schloss burg hrad* zamek zamok castello* castillo* kasteel* "
    "palace* palais palazzo* palacio* palac* palast ~palast дворец* замок* "
    "fortress* fort citadel* fortif* ruins* archaeolog* archeolog* temple* shrine* pagoda* abbey* monastery* convent* kloster "
    "stadium* arena market* markt ~markt tower* turm ~turm rozhledna* "
    "tour~eiffel wat ~~วัด ~~寺 ~~神社 ~~เจดีย์ "
    "ארמון טירה מצודה שוק "
    "ruins "
)


def _compile(spec: str, letter: str = r"[^\W\d_]") -> list[tuple[str, re.Pattern[str], bool]]:
    patterns = []
    for raw in spec.split():
        text = raw
        suffix = text.startswith("~") and not text.startswith("~~")
        inside = text.startswith("~~")
        core = text.lstrip("~").replace("~", " ")
        prefix = core.endswith("*")
        core = core.rstrip("*")
        body = re.escape(fold(core)).replace(r"\ ", r"\s+")
        if re.search(r"[\u0590-\u05ff]", core) and not inside:
            # Hebrew attaches the article and prepositions (ה, ב, ל, מ, ו, ש, כ) to the noun.
            pattern = rf"(?<![\u0590-\u05ff])[הבלמוכש]{{0,2}}{body}"
        elif inside:
            pattern = body
        elif suffix:
            pattern = rf"{body}(?!{letter})"
        elif prefix:
            pattern = rf"(?<!{letter}){body}"
        else:
            pattern = rf"(?<!{letter}){body}(?!{letter})"
        patterns.append((core, re.compile(pattern), suffix))
    return patterns


_TABLES = {
    ("indoor", 3): _compile(INDOOR_STRONG), ("indoor", 2): _compile(INDOOR_MODERATE),
    ("outdoor", 3): _compile(OUTDOOR_STRONG), ("outdoor", 2): _compile(OUTDOOR_MODERATE),
    ("mixed", 3): _compile(MIXED_STRONG), ("mixed", 2): _compile(MIXED_MODERATE),
}


@dataclass(frozen=True)
class SettingAssessment:
    setting: str  # indoor | outdoor | mixed | unknown
    strength: str  # strong | moderate | weak | none
    basis: str  # name | category | name+category | none
    conflict: bool
    evidence: tuple[str, ...]

    @property
    def confident(self) -> bool:
        """Strong or moderate evidence: enough to act on in a weather-based proposal (never `unknown`)."""
        return self.setting != "unknown" and LEVEL[self.strength] >= 2

    def as_dict(self) -> dict:
        return {"setting": self.setting, "strength": self.strength, "basis": self.basis, "inferred": self.setting != "unknown",
                "conflict": self.conflict, **({"evidence": list(self.evidence)} if self.evidence else {})}


UNKNOWN = SettingAssessment("unknown", "none", "none", False, ())


def _name_signals(names: tuple[str, ...]) -> list[tuple[str, int, str]]:
    signals: list[tuple[str, int, str]] = []
    for name in names:
        text = fold(name)
        found = []
        for (setting, weight), table in _TABLES.items():
            for term, pattern, suffix in table:
                for match in pattern.finditer(text):
                    found.append((setting, weight, term, suffix, match.start(), match.end()))
        # A compound follows its head noun: when a suffix term ends a word, other terms inside that same word are ignored.
        for _, _, _, suffix, start, end in [item for item in found if item[3]]:
            left = text.rfind(" ", 0, start) + 1
            found = [item for item in found if item[3] or not (left <= item[4] and item[5] <= end)]
        signals += [(setting, weight, term) for setting, weight, term, _, _, _ in found]
    return signals


def classify_setting(names: str | tuple[str, ...] | list[str], category: str | None = None) -> SettingAssessment:
    """Classify one place from its name(s) and travel category. Pure, deterministic and free."""
    name_list = (names,) if isinstance(names, str) else tuple(item for item in names if item)
    signals = _name_signals(name_list)
    basis_parts = ["name"] if signals else []
    if (category or "").strip().lower() == "nature":
        signals.append(("outdoor", 2, "category:nature"))
        basis_parts.append("category")
    if not signals:
        return UNKNOWN
    best = {setting: max((w for s, w, _ in signals if s == setting), default=0) for setting in ("indoor", "outdoor", "mixed")}
    top = max(best.values())
    leaders = [setting for setting, weight in best.items() if weight == top]
    setting = leaders[0] if len(leaders) == 1 else "mixed"
    conflict = best["indoor"] > 0 and best["outdoor"] > 0
    level = top - 1 if conflict or len(leaders) > 1 else top
    level = max(1, min(3, level))
    terms = tuple(dict.fromkeys(term for s, w, term in signals if w >= 1))[:5]
    return SettingAssessment(setting, STRENGTH[level], "+".join(dict.fromkeys(basis_parts)), conflict, terms)
