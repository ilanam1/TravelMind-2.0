"""Read-only measurement of the Stage 6.22 indoor/outdoor classifier on the real catalog (no network, no writes).

Reports (1) coverage before/after (old name regex from HEAD~ vs the new classifier) for visitable places within 8 km of five
city centres, (2) accuracy on a hand-labelled sample of well-known places. The labels below were written from general
knowledge of the places BEFORE looking at classifier output, and are deliberately independent of the rule tables.
Coverage is not accuracy: a place can be "covered" and wrong.
"""
import re
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

import duckdb

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from backend.attraction_setting import classify_setting  # noqa: E402

PATH = ROOT / "data/processed/integrated/integrated_pois_v4.parquet"
CITIES = {"Prague": (50.0755, 14.4378), "Paris": (48.8566, 2.3522), "Rome": (41.9028, 12.4964),
          "Amsterdam": (52.3676, 4.9041), "Bangkok": (13.7563, 100.5018)}
VISITABLE = ("sightseeing", "nature", "activities")

# The Stage 6.19 classifier (name regexes only), read from git so the baseline is exactly what shipped.
old_source = subprocess.run(["git", "show", "4f162e9:backend/agents/setting.py"], cwd=ROOT, capture_output=True, text=True,
                            encoding="utf-8", check=True).stdout
old_ns: dict = {"re": re}
exec("OUTDOOR = re.compile" + old_source.split("OUTDOOR = re.compile", 1)[1].split("def setting_hint", 1)[0], old_ns)


def old_setting(name: str) -> str:
    outdoor, indoor = bool(old_ns["OUTDOOR"].search(name)), bool(old_ns["INDOOR"].search(name))
    return "unknown" if outdoor == indoor else ("outdoor" if outdoor else "indoor")


# (city, catalog name pattern, independent label). indoor / outdoor / mixed (substantial time both inside and outside).
LABELS = [
    ("Prague", "Národní muzeum|National Museum", "indoor"), ("Prague", "Rudolfinum", "indoor"), ("Prague", "Pražský hrad|Prague Castle", "mixed"),
    ("Prague", "Karlův most|Charles Bridge", "outdoor"), ("Prague", "Staroměstské náměstí|Old Town Square", "outdoor"), ("Prague", "Petřín", "outdoor"),
    ("Prague", "Vyšehrad", "mixed"), ("Prague", "Zoologická zahrada|Prague Zoo", "mixed"), ("Prague", "Obecní dům", "indoor"),
    ("Prague", "Václavské náměstí|Wenceslas Square", "outdoor"), ("Prague", "Letná", "outdoor"), ("Prague", "Vrtbovská zahrada|Vrtba", "outdoor"),
    ("Prague", "Strahovský klášter|Strahov", "indoor"), ("Prague", "Národní divadlo|National Theatre", "indoor"), ("Prague", "Židovské muzeum|Jewish Museum", "indoor"),
    ("Prague", "Tančící dům|Dancing House", "outdoor"), ("Prague", "Riegrovy sady|Riegrovy", "outdoor"), ("Prague", "Stromovka", "outdoor"),
    ("Prague", "Týnem|Church of Our Lady before", "indoor"), ("Prague", "sv. Víta|St. Vitus", "indoor"),
    ("Paris", "Musée du Louvre", "indoor"), ("Paris", "Musée d'Orsay", "indoor"), ("Paris", "Tour Eiffel", "mixed"),
    ("Paris", "Jardin des Tuileries", "outdoor"), ("Paris", "Jardin du Luxembourg|Luxembourg Garden", "outdoor"), ("Paris", "Arc de Triomphe", "outdoor"),
    ("Paris", "Notre-Dame de Paris|Notre Dame Cathedral", "indoor"), ("Paris", "Sainte-Chapelle", "indoor"), ("Paris", "Pompidou", "indoor"),
    ("Paris", "Garnier|Opéra", "indoor"), ("Paris", "Pont Neuf|Pont-Neuf", "outdoor"), ("Paris", "Place des Vosges", "outdoor"),
    ("Paris", "Musée Rodin", "mixed"), ("Paris", "Jardin des Plantes", "outdoor"), ("Paris", "Panthéon", "indoor"),
    ("Paris", "Buttes-Chaumont|Buttes Chaumont", "outdoor"), ("Paris", "Musée de l'Orangerie", "indoor"), ("Paris", "Sacré-Cœur|Sacré-Coeur|Sacre Coeur", "indoor"),
    ("Rome", "Colosseo", "mixed"), ("Rome", "Foro Romano", "outdoor"), ("Rome", "Pantheon", "indoor"), ("Rome", "Fontana di Trevi", "outdoor"),
    ("Rome", "Piazza Navona", "outdoor"), ("Rome", "Piazza di Spagna", "outdoor"), ("Rome", "Basilica di San Pietro", "indoor"),
    ("Rome", "Musei Vaticani", "indoor"), ("Rome", "Galleria Borghese", "indoor"), ("Rome", "Musei Capitolini", "indoor"),
    ("Rome", "Castel Sant'Angelo", "mixed"), ("Rome", "Terme di Caracalla", "mixed"), ("Rome", "Palatino", "outdoor"),
    ("Rome", "Circo Massimo", "outdoor"), ("Rome", "Teatro dell'Opera", "indoor"), ("Rome", "Basilica di Santa Maria Maggiore", "indoor"),
    ("Amsterdam", "Rijksmuseum", "indoor"), ("Amsterdam", "Van Gogh Museum", "indoor"), ("Amsterdam", "Anne Frank", "indoor"),
    ("Amsterdam", "Vondelpark", "outdoor"), ("Amsterdam", "Museumplein", "outdoor"), ("Amsterdam", "Koninklijk Paleis|Royal Palace", "indoor"),
    ("Amsterdam", "Hortus Botanicus", "mixed"), ("Amsterdam", "Artis", "mixed"), ("Amsterdam", "Stedelijk Museum", "indoor"),
    ("Amsterdam", "Oude Kerk", "indoor"), ("Amsterdam", "Begijnhof", "outdoor"), ("Amsterdam", "Bloemenmarkt", "outdoor"),
    ("Amsterdam", "Albert Cuyp", "outdoor"), ("Amsterdam", "Rembrandthuis|Rembrandt House", "indoor"), ("Amsterdam", "Westerpark", "outdoor"),
    ("Amsterdam", "Magere Brug", "outdoor"), ("Amsterdam", "Scheepvaartmuseum", "indoor"), ("Amsterdam", "NEMO", "indoor"),
    ("Bangkok", "Wat Pho", "mixed"), ("Bangkok", "Wat Arun", "mixed"), ("Bangkok", "Grand Palace", "mixed"),
    ("Bangkok", "Jim Thompson House", "mixed"), ("Bangkok", "Lumphini Park", "outdoor"), ("Bangkok", "Siam Paragon", "indoor"),
    ("Bangkok", "MBK Center", "indoor"), ("Bangkok", "National Museum", "indoor"), ("Bangkok", "Wat Saket", "mixed"),
    ("Bangkok", "Asiatique", "outdoor"), ("Bangkok", "Khao San Road", "outdoor"), ("Bangkok", "Yaowarat", "outdoor"),
    ("Bangkok", "Vimanmek Mansion", "indoor"), ("Bangkok", "Erawan Shrine", "outdoor"), ("Bangkok", "Benjakitti Park", "outdoor"),
    ("Bangkok", "ICONSIAM", "indoor"), ("Bangkok", "Bangkok Art and Culture Centre", "indoor"), ("Bangkok", "Ocean World", "indoor"),
    ("Bangkok", "Giant Swing", "outdoor"), ("Bangkok", "Chatuchak", "mixed"),
]

con = duckdb.connect()
SELECT = """SELECT poi_id, coalesce(name, name_en, osm_name_raw, wv_name) AS name, name_en, travel_category,
            latitude, longitude FROM read_parquet(?) WHERE latitude BETWEEN ? AND ? AND longitude BETWEEN ? AND ?
            AND coalesce(name, name_en, osm_name_raw, wv_name) IS NOT NULL"""


def fold(text: str) -> str:
    import unicodedata
    return "".join(c for c in unicodedata.normalize("NFKD", text.lower()) if not unicodedata.combining(c))


print("== Coverage: visitable places (sightseeing, nature, activities) within ~8 km of the centre ==")
print(f"{'city':10} {'places':>7} | {'old known':>9} {'new known':>9} | {'indoor':>6} {'outdoor':>7} {'mixed':>6} {'unknown':>7} | "
      f"{'new conflict':>12} {'us/place':>8}")
cache = {}
for city, (lat, lon) in CITIES.items():
    rows = con.execute(SELECT, [str(PATH), lat - 0.15, lat + 0.15, lon - 0.2, lon + 0.2]).fetchall()
    cache[city] = rows
    near = [r for r in rows if r[3] in VISITABLE and abs(r[4] - lat) < 0.072 and abs(r[5] - lon) < 0.11]
    old = Counter(old_setting(r[1]) for r in near)
    started = time.perf_counter()
    new = [classify_setting((r[1], r[2]) if r[2] and r[2] != r[1] else r[1], r[3]) for r in near]
    elapsed = (time.perf_counter() - started) / max(len(near), 1) * 1e6
    count = Counter(a.setting for a in new)
    print(f"{city:10} {len(near):>7} | {len(near) - old['unknown']:>9} {len(near) - count['unknown']:>9} | {count['indoor']:>6} "
          f"{count['outdoor']:>7} {count['mixed']:>6} {count['unknown']:>7} | {sum(a.conflict for a in new):>12} {elapsed:>8.1f}")
    strong = Counter(a.strength for a in new if a.setting != "unknown")
    print(f"{'':10} strength of known: strong {strong['strong']}, moderate {strong['moderate']}, weak {strong['weak']}; "
          f"basis: {dict(Counter(a.basis for a in new if a.setting != 'unknown'))}")

print("\n== Accuracy on the hand-labelled sample (labels written independently of the classifier) ==")
results, missing = [], []
for city, pattern, label in LABELS:
    lat, lon = CITIES[city]
    wanted = [fold(x) for x in pattern.split("|")]
    visitable = [r for r in cache[city] if r[3] in VISITABLE]  # accommodation / food are never replacement candidates
    hits = [r for r in visitable if any(fold(r[1]).startswith(w) or fold(r[1]) == w or (r[2] and fold(r[2]).startswith(w)) for w in wanted)]
    if not hits:  # fall back to "contains" for names such as "Colosseo - Parco Archeologico"
        hits = [r for r in visitable if any(w in fold(r[1]) or (r[2] and w in fold(r[2])) for w in wanted)]
    if not hits:
        missing.append((city, pattern))
        continue
    best = min(hits, key=lambda r: (r[4] - lat) ** 2 + (r[5] - lon) ** 2)
    a = classify_setting((best[1], best[2]) if best[2] and best[2] != best[1] else best[1], best[3])
    results.append((city, pattern, best[1], best[3], label, a, old_setting(best[1])))
total = len(results)
known = [r for r in results if r[5].setting != "unknown"]
correct = [r for r in known if r[5].setting == r[4]]
old_known = [r for r in results if r[6] != "unknown"]
old_correct = [r for r in old_known if r[6] == r[4]]
confident = [r for r in known if r[5].confident]
print(f"labelled places found in the catalog: {total} of {len(LABELS)} (missing: {missing})")
print(f"NEW  coverage {len(known)}/{total} = {len(known)/total:.0%}; accuracy on covered {len(correct)}/{len(known)} = "
      f"{len(correct)/max(len(known),1):.0%}; end-to-end correct {len(correct)}/{total} = {len(correct)/total:.0%}")
print(f"OLD  coverage {len(old_known)}/{total} = {len(old_known)/total:.0%}; accuracy on covered {len(old_correct)}/{len(old_known)} = "
      f"{len(old_correct)/max(len(old_known),1):.0%}; end-to-end correct {len(old_correct)}/{total} = {len(old_correct)/total:.0%}")
wrong = [r for r in known if r[5].setting != r[4]]
risky = [r for r in wrong if (r[5].setting, r[4]) == ("outdoor", "indoor") or (r[5].setting, r[4]) == ("indoor", "outdoor")]
print(f"wrong but classified: {len(wrong)}; hard errors (indoor<->outdoor): {len(risky)}")
for confusion in sorted({(r[4], r[5].setting) for r in results}):
    n = sum(1 for r in results if (r[4], r[5].setting) == confusion)
    print(f"  label {confusion[0]:8} -> classified {confusion[1]:8} {n}")
print("\n-- classified wrong --")
for r in wrong:
    print(f"  {r[0]:9} {r[2][:44]:44} label={r[4]:7} got={r[5].setting}/{r[5].strength} ({r[5].basis}, conflict={r[5].conflict})")
print("-- left unknown (not guessed) --")
for r in results:
    if r[5].setting == "unknown":
        print(f"  {r[0]:9} {r[2][:44]:44} label={r[4]}")
print("-- representative correct --")
for r in correct[:12]:
    print(f"  {r[0]:9} {r[2][:44]:44} {r[5].setting}/{r[5].strength} via {r[5].basis} {list(r[5].evidence)[:2]}")
print(f"\nconfident (strong/moderate) classified places: {len(confident)}; of those correct {sum(1 for r in confident if r[5].setting == r[4])}")
