import bz2
import json
import os
import tempfile
from hashlib import file_digest, sha256
from pathlib import Path
from xml.etree import ElementTree as ET

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq

BASE = Path(__file__).resolve().parent
ROOT = BASE.parents[1]
OUT = BASE / "v1"
DATA = ROOT / "data/processed"
WV = DATA / "wikivoyage"
DUMP = ROOT / "data/raw/wikivoyage/enwikivoyage-latest-pages-articles.xml.bz2"
SECTIONS = WV / "wikivoyage_sections.parquet"
PINS = ["Rome", "Bangkok", "Paris", "Paris (Texas)", "Paris (disambiguation)", "Paris/1st arrondissement",
        "Honolulu", "Cañon City", "EuroVelo 10", "'s-Hertogenbosch", "Japan", "Kenya", "Brazil", "Tasmania",
        "Sicily", "Easter Island", "New Zealand", "Honolulu/Waikiki", "French phrasebook", "Travel insurance"]


def digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def save_json(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2, allow_nan=False)
        f.write("\n")
    os.replace(f.name, path)


def select(db):
    db.read_parquet(str(SECTIONS)).create_view("s", replace=True)
    pages = dict(db.execute("select distinct article_title,article_id from s").fetchall())
    chosen = {pages[t]: "named case" for t in PINS if t in pages}
    strata = {"country": "country", "region": "region", "district": "district", "city": "(small|big|huge)?city",
              "itinerary": "itinerary", "topic": "(travel)?topic", "phrasebook": "phrasebook"}
    for label, suffix in strata.items():
        ids = db.execute("""select distinct article_id,sha256(article_id) h from s where
            regexp_matches(text_raw,?,'i') order by h limit 8""",
                         [r"\{\{\s*(outline|usable|guide|star)" + suffix + r"\s*[|}]"]).fetchall()
        for key, _ in ids:
            chosen.setdefault(key, label)
    for label, predicate in [("cleaning loss","potentially_over_cleaned"), ("media","contains(text_clean,'thumb|')"),
                             ("empty after template","became_empty and contains(text_raw,'{{see')")]:
        for key, in db.execute(f"select distinct article_id from s where {predicate} order by sha256(article_id) limit 8").fetchall():
            chosen.setdefault(key, label)
    for key in sorted(pages.values(), key=lambda k: sha256(("pilot-v1:"+k).encode()).digest()):
        if len(chosen) >= 120:
            break
        chosen.setdefault(key, "hash fill")
    return chosen, sorted(set(PINS)-pages.keys())


def extract(path, chosen, snapshot):
    rows = []
    with bz2.open(path, "rb") as f:
        events = ET.iterparse(f, events=("start","end"))
        _, root = next(events)
        lang = root.attrib["{http://www.w3.org/XML/1998/namespace}lang"]
        for event, node in events:
            if event != "end":
                continue
            if node.tag.endswith("}siteinfo"):
                site = node.findtext("{*}dbname")
            if not node.tag.endswith("}page"):
                continue
            key = node.findtext("{*}id")
            redirect = node.find("{*}redirect")
            if key in chosen or (key == "11" and redirect is not None):
                rev = node.find("{*}revision")
                body = rev.findtext("{*}text") or ""
                rid = rev.findtext("{*}id")
                rows.append(dict(page_id=key, title=node.findtext("{*}title"), namespace=node.findtext("{*}ns"),
                                 revision=rid, timestamp=rev.findtext("{*}timestamp"), language=lang, site=site,
                                 url=f"https://en.wikivoyage.org/w/index.php?oldid={rid}", snapshot=snapshot,
                                 body=body, body_sha256=sha256(body.encode()).hexdigest(), xml_sha1=rev.findtext("{*}sha1"),
                                 license="CC BY-SA 4.0", attribution="Wikivoyage contributors",
                                 redirect=redirect.get("title") if redirect is not None else None))
            root.clear()
    if set(chosen) - {r["page_id"] for r in rows}:
        raise ValueError("Selected XML pages missing")
    return rows


def cached_source():
    OUT.mkdir(exist_ok=True)
    inputs = {p.name: digest(p) for p in (DUMP, SECTIONS, Path(__file__))}
    manifest = OUT / "sample.json"
    cache = OUT / "pages.parquet"
    if manifest.exists():
        m = json.loads(manifest.read_bytes())
        if m["inputs"] != inputs or digest(cache) != m["cache_sha256"]:
            raise ValueError("Source checkpoint mismatch. Use a new version.")
        return pq.read_table(cache).to_pylist(), m
    with duckdb.connect() as db:
        chosen, absent = select(db)
    records = extract(DUMP, chosen, inputs[DUMP.name])
    ordered = sorted(chosen, key=lambda k: sha256(("holdout:"+k).encode()).digest())
    tmp = cache.with_suffix(".tmp")
    pq.write_table(pa.Table.from_pylist(records), tmp, compression="zstd")
    os.replace(tmp, cache)
    m = dict(inputs=inputs, cache_sha256=digest(cache), holdout=ordered[:24], unavailable=absent,
             pages=[dict(page_id=r["page_id"], title=r["title"], reason=chosen.get(r["page_id"],"redirect fixture"))
                    for r in records])
    save_json(manifest,m)
    return records,m


if __name__ == "__main__":
    pages, _ = cached_source()
    print(len(pages))

