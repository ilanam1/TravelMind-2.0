"""Stage 6.23B closeout: per-entry audit of the district-parent overlay (read-only).

Usage: python -m evaluation.stage_6_23.review_overlay <inventory source.sqlite> <geonames_clean.parquet> [output.json]

Evidence used is the accepted corpus inventory and the project's local GeoNames extract only. This is an internal
consistency review, NOT independent external geographic verification.
"""

import hashlib
import json
import sqlite3
import sys
from collections import Counter
from pathlib import Path

import duckdb

from backend.knowledge.scope import OVERLAY_VERSION

OVERLAY = Path(__file__).resolve().parents[2] / "backend" / "knowledge" / "data" / "district_parent_overlay_v1.json"


def audit(inventory: Path, geonames: Path):
    document = json.loads(OVERLAY.read_text(encoding="utf-8"))
    db = sqlite3.connect(inventory.resolve().as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    pages = {r["id"]: dict(r, payload=json.loads(r["payload"])) for r in db.execute(
        "select p.id, p.title, p.title_key, p.namespace, p.revision, c.payload from pages p join context c using(id)")}
    by_title, by_key, by_gid = {}, {}, {}
    for pid, page in pages.items():
        by_title.setdefault(page["title"], []).append(pid)
        by_key.setdefault(page["title_key"], []).append(pid)
        if page["payload"].get("scope") == "settlement" and page["payload"].get("direct_geonameid"):
            by_gid.setdefault(page["payload"]["direct_geonameid"], []).append(pid)
    chunks = {}
    gdb = duckdb.connect(":memory:")
    gids = sorted({e["parent_geonames_id"] for e in document["districts"]})
    geo = {r[0]: r for r in gdb.execute(
        "select geonameid, name, country_code, feature_class, feature_code, population from read_parquet(?) "
        f"where geonameid in ({','.join(repr(g) for g in gids)})", [str(geonames)]).fetchall()}
    entries, problems = [], Counter()
    for entry in document["districts"]:
        d, p = pages.get(entry["district_page_id"]), pages.get(entry["parent_page_id"])
        checks = {}
        dp = d["payload"] if d else {}
        pp = p["payload"] if p else {}
        checks["district_exists_ns0"] = bool(d) and d["namespace"] == "0"
        checks["district_identity_matches"] = bool(d) and d["title"] == entry["district_title"] and d["revision"] == entry["district_revision"]
        checks["district_scope"] = dp.get("scope") == "district"
        checks["no_existing_accepted_parent"] = not dp.get("district_parent_settlement") and not dp.get("district_parent_settlement_candidates")
        checks["no_district_conflict"] = not dp.get("country_conflict")
        checks["title_is_subpage_of_parent"] = bool(d and p) and d["title"].startswith(p["title"] + "/") and dp.get("district_title_prefix") == p["title"]
        checks["parent_exists_ns0_settlement"] = bool(p) and p["namespace"] == "0" and pp.get("scope") == "settlement"
        checks["parent_accepted_direct"] = pp.get("direct_disposition") == "accepted" and pp.get("direct_geonameid") == entry["parent_geonames_id"]
        checks["parent_no_conflict"] = not pp.get("country_conflict")
        checks["parent_title_unique_exact"] = bool(p) and by_title.get(p["title"]) == [entry["parent_page_id"]]
        others = [pages[o] for o in by_key.get(p["title_key"], []) if o != entry["parent_page_id"]] if p else []
        redirect_only = all(o["payload"].get("scope") == "redirect" for o in others)
        checks["same_key_pages_are_only_redirects"] = redirect_only
        checks["one_settlement_page_per_geonames_id"] = by_gid.get(entry["parent_geonames_id"]) == [entry["parent_page_id"]]
        country = pp.get("country_context_code")
        checks["parent_country_corroborated"] = pp.get("country_context_disposition") in ("corroborated_claim", "claim_only") and country == entry["parent_country"]
        checks["point_countries_equal_parent_country"] = sorted(set(dp.get("point_country_codes") or ())) == [entry["parent_country"]]
        checks["district_own_country_consistent"] = dp.get("country_context_code") in (None, entry["parent_country"])
        g = geo.get(entry["parent_geonames_id"])
        checks["geonames_record_exists"] = g is not None
        checks["geonames_country_matches"] = bool(g) and g[2] == entry["parent_country"]
        checks["geonames_populated_place"] = bool(g) and g[3] == "P"
        failed = [k for k, v in checks.items() if not v]
        problems.update(failed)
        entries.append(dict(district=entry["district_title"], district_page_id=entry["district_page_id"],
                            parent=entry["parent_title"], parent_geonames_id=entry["parent_geonames_id"],
                            country=entry["parent_country"],
                            geonames=dict(name=g[1], feature_code=g[4], population=g[5]) if g else None,
                            redirect_same_key_titles=[o["title"] for o in others], failed_checks=failed, verdict="consistent" if not failed else "REVIEW"))
    return document, entries, dict(problems)


def main(argv):
    inventory, geonames = Path(argv[1]), Path(argv[2])
    out = Path(argv[3]) if len(argv) > 3 else Path(__file__).with_name("overlay_review_v1.json")
    document, entries, problems = audit(inventory, geonames)
    digest = hashlib.sha256(OVERLAY.read_bytes()).hexdigest()
    summary = Counter(e["verdict"] for e in entries)
    parents = Counter((e["parent"], e["country"]) for e in entries)
    report = dict(schema="travelmind.stage-6-23.overlay-review/1", overlay_version=document["version"], overlay_sha256=digest,
                  entries=len(entries), verdicts=dict(summary), failed_check_counts=problems,
                  scope_note="internal consistency review against the accepted inventory and local GeoNames extract; not independent external verification",
                  parents=[dict(parent=k[0], country=k[1], districts=v) for k, v in parents.most_common()], per_entry=entries)
    out.write_text(json.dumps(report, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps({k: report[k] for k in ("overlay_sha256", "entries", "verdicts", "failed_check_counts")}))
    for e in entries:
        if e["verdict"] != "consistent":
            print("REVIEW", e["district"], e["failed_checks"])
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
