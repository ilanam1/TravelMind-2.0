"""Build the Stage 6.23B district-parent overlay (read-only on the accepted geographic inventory).

Problem measured: 506 Wikivoyage district pages (e.g. ``Berlin/Mitte``) carry ``district_title_prefix`` but no accepted
parent settlement, because the accepted resolver compared case-insensitive title keys and the parent title ``Berlin`` was
reported "ambiguous" (a redirect page ``BERLIN`` shares its key). Wikivoyage titles are case-sensitive and a district page
``X/Y`` is by naming convention a subpage of the article ``X``.

Rule (general, not per city). A district page D is admitted to settlement S only when ALL hold:
  1. D has scope ``district``, no accepted parent, no parent candidates, no country conflict, and a title prefix P;
  2. exactly one namespace-0 page has the exact (case-sensitive) title P, and it is a non-redirect settlement page with an
     accepted direct GeoNames id and no country conflict (that page is S);
  3. D's point-derived countries are non-empty and all equal S's corroborated country (so a same-named page in another
     country cannot be the parent), and D's own country context, when present, equals that country.
Anything else stays unadmitted. The overlay is a separate file; deleting it or setting
``TRAVELMIND_KNOWLEDGE_DISTRICT_OVERLAY=0`` restores the historical admission exactly.

Usage:  python -m evaluation.stage_6_23.build_district_overlay <inventory source.sqlite> [output.json]
"""

import json
import sqlite3
import sys
from collections import Counter
from pathlib import Path

DEFAULT_OUTPUT = Path(__file__).resolve().parents[2] / "backend" / "knowledge" / "data" / "district_parent_overlay_v1.json"
VERSION = "travelmind.district-parent-overlay/1"


def corroborated_country(payload):
    if payload.get("country_context_disposition") == "corroborated_claim" or (
            payload.get("scope") == "settlement" and payload.get("direct_geonameid")
            and payload.get("country_context_disposition") == "claim_only"):
        return payload.get("country_context_code")
    return None


def build(inventory: Path):
    db = sqlite3.connect(inventory.resolve().as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    pages = {}
    by_title = {}
    for row in db.execute("select p.id, p.title, p.revision, c.payload from pages p join context c using(id) "
                          "where p.namespace='0'"):
        payload = json.loads(row["payload"])
        pages[row["id"]] = (row["title"], row["revision"], payload)
        by_title.setdefault(row["title"], []).append(row["id"])
    entries, rejected = [], Counter()
    for page_id, (title, revision, payload) in sorted(pages.items(), key=lambda item: int(item[0])):
        if payload.get("scope") != "district" or payload.get("district_parent_settlement"):
            continue
        prefix = payload.get("district_title_prefix")
        if not prefix:
            rejected["no_title_prefix"] += 1
            continue
        if payload.get("country_conflict") or payload.get("district_parent_settlement_candidates"):
            rejected["conflict_or_candidates"] += 1
            continue
        parents = [pid for pid in by_title.get(prefix, ())
                   if pages[pid][2].get("scope") == "settlement" and pages[pid][2].get("direct_disposition") == "accepted"
                   and pages[pid][2].get("direct_geonameid") and not pages[pid][2].get("country_conflict")]
        if len(parents) != 1:
            rejected["parent_not_unique_settlement"] += 1
            continue
        parent_id = parents[0]
        parent_title, _, parent_payload = pages[parent_id]
        country = corroborated_country(parent_payload)
        points = sorted(set(payload.get("point_country_codes") or ()))
        own = payload.get("country_context_code")
        if not country or points != [country] or own not in (None, country):
            rejected["country_evidence_insufficient"] += 1
            continue
        entries.append(dict(district_page_id=page_id, district_title=title, district_revision=revision,
                            parent_page_id=parent_id, parent_title=parent_title,
                            parent_geonames_id=parent_payload["direct_geonameid"], parent_country=country,
                            point_country_codes=points,
                            basis="exact_case_title_prefix_unique_accepted_settlement_with_point_country_agreement"))
    return dict(version=VERSION, rule=__doc__.split("Rule", 1)[1].split("Usage:")[0].strip().replace("\n", " "),
                inventory_bytes=inventory.stat().st_size, districts=entries), rejected


def main(argv):
    inventory = Path(argv[1])
    output = Path(argv[2]) if len(argv) > 2 else DEFAULT_OUTPUT
    document, rejected = build(inventory)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(document, indent=1, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8")
    print(f"admitted {len(document['districts'])} district pages; rejected {dict(rejected)}; wrote {output}")


if __name__ == "__main__":
    main(sys.argv)
