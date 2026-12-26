"""Freeze the authored multilingual prompts and shared local evidence pool."""
from collections import Counter, defaultdict
from contextlib import closing
import sqlite3

import duckdb

from evaluation.chunking_pilot import core, run, sample
from evaluation.corpus_full.closeout import isolation
from evaluation.corpus_full.pipeline import verify_files
from evaluation.corpus_pilot.source import digest, save_json
from .compatibility import HERE, OUT, REVIEW_FRAGMENTS, partition_receipt, pilot_receipts

SEEDS = HERE / "intent_sources.txt"
PREFIX = "wvprep1/enwikivoyage/"
DISTRACTORS = {"B01": (47, PREFIX + "26799/5392107/38/listing/0")}
BACKGROUND = (
    "Pisa", "York", "Bern", "Cologne", "Oslo", "Tallinn", "Riga", "Bratislava",
    "Berlin", "Istanbul", "Agra", "Barcelona", "Reykjavík", "George Town (Malaysia)",
    "Muscat", "Kigali", "Edinburgh", "Bergen", "Cape Town", "Siem Reap", "Prague",
    "Porto", "Seville", "Kraków", "Honolulu", "Bangkok", "Rome", "Lisbon", "Athens",
    "Kyoto", "Calgary", "Victoria (British Columbia)", "Austin", "Montpellier",
    "Cambridge (England)", "Lyon", "Brussels", "Auckland", "Busan", "Kaunas",
    "Santiago de Chile", "Sagrada Família", "Helsinki", "Budapest", "Geneva",
)
ABSENCE_TERMS = {
    "D11": ("casting mould", "casting mold", "accession number", "casting form"),
    "D12": ("cubic metres of concrete", "cubic meters of concrete", "concrete volume"),
    "B21": ("accession number", "inventory number", "first catalogued", "first cataloged"),
    "B22": ("conservation survey", "survey crew", "restoration crew"),
    "B23": ("mould size", "mold size", "keychain mould", "keychain mold"),
    "B24": ("stall lease", "tenant ledger", "first lease", "original lease"),
}


def read_intents():
    records = []
    for line in SEEDS.read_text(encoding="utf-8").splitlines():
        if line and not line.startswith("#"):
            key, split, status, part, occurrence, term, answer, en, he, ru = line.split("|")
            records.append(dict(id=key, split=split, expected=status, part=int(part),
                                occurrence=PREFIX + occurrence, term=term, rationale=answer,
                                queries=dict(en=en, he=he, ru=ru)))
    sample.require(len(records) == len({r["id"] for r in records}) == 36, "Intent count differs")
    sample.require(Counter((r["split"], r["expected"]) for r in records) == {
        ("development", "local"): 8, ("blind", "local"): 16,
        ("development", "current"): 2, ("blind", "current"): 4,
        ("development", "absent"): 2, ("blind", "absent"): 4}, "Intent distribution differs")
    return records


def freeze(path, data):
    if path.exists():
        sample.require(sample.read(path) == data, f"Frozen artifact changed: {path}")
    else:
        save_json(path, data)


def build():
    OUT.mkdir(exist_ok=True)
    old, _ = pilot_receipts()
    manifest = sample.read(run.SOURCE / "validated_manifest.json")
    verify_files(run.SOURCE, old["source"])
    sample.require(manifest["inventory_sha256"] == old["inventory"], "Source inventory differs")
    verify_files(run.SOURCE / "inventory", {"source.sqlite": old["inventory"]})
    intents = read_intents()
    old_pages = {r["page_id"] for r in sample.read(run.OUT / "sample.json")["records"]}
    parts = {}
    pages = {}
    members = {}
    groups = {}
    internal = []
    roles = defaultdict(set)

    with closing(duckdb.connect(config={"threads": 1, "memory_limit": "384MB"})) as db, closing(
        sqlite3.connect((run.SOURCE / "inventory/source.sqlite").as_uri() + "?mode=ro&immutable=1", uri=True)
    ) as inventory:
        def page_rows(part, page):
            if (part, page) not in pages:
                folder = run.SOURCE / f"partition-{part:04d}"
                if part not in parts:
                    parts[part] = partition_receipt(part, manifest, old["source"]["run.json"])
                paths = [str(folder / name) for name in ("documents.parquet", "decisions.parquet")]
                result = db.execute("""
                    select d.id,d.page_id,d.title,d.family,d.text,d.exact_group,d.catalog_id,
                           d.geo_disposition,d.source_url,d.revision,d.section_path
                    from read_parquet(?) d join read_parquet(?) e using(id)
                    where d.page_id=? and e.eligibility='index_eligible'
                      and d.status='ready' and d.id not in (?, ?, ?)
                    order by d.id limit 2001
                """, [*paths, page, *sorted(REVIEW_FRAGMENTS)])
                headers = [column[0] for column in result.description]
                rows = [dict(zip(headers, row, strict=True)) | {"part": part} for row in result.fetchall()]
                sample.require(len(rows) <= 2000, f"Page exceeds discovery cap: {page}")
                pages[part, page] = rows
            return pages[part, page]

        def add(row, role):
            members[row["id"]] = row
            roles[row["id"]].add(role)

        def keep(rows, tag, count):
            return sorted(rows, key=lambda row: core.hash_text("retrieval-r2-v1/" + tag + "/" + row["id"]))[:count]

        def claim(row, split):
            for key in ("page_id", "exact_group"):
                identity = key, row[key]
                sample.require(groups.get(identity, split) == split, f"Cross-split evidence group: {identity}")
                groups[identity] = split

        for intent in intents:
            page = intent["occurrence"].split("/")[2]
            rows = page_rows(intent["part"], page)
            [anchor] = [row for row in rows if row["id"] == intent["occurrence"]]
            sample.require(intent["term"].casefold() in anchor["text"].casefold(), "Anchor term differs")
            claim(anchor, intent["split"])
            add(anchor, "source_anchor")
            entry = dict(id=intent["id"], expected=intent["expected"], rationale=intent["rationale"],
                         anchor=anchor["id"], discovery_term=intent["term"], pinned_source_url=anchor["source_url"],
                         section=anchor["section_path"], revision=anchor["revision"],
                         from_prior_pilot=page in old_pages, excerpt=anchor["text"][:600])
            if intent["id"] in ABSENCE_TERMS:
                terms = list(ABSENCE_TERMS[intent["id"]])
                matches = [row["id"] for row in rows if any(term in row["text"].casefold() for term in terms)]
                sample.require(not matches, f"Expected absence needs reevaluation: {matches}")
                entry["absence_search"] = dict(scope="eligible prepared rows in pinned topic article",
                                               searched_rows=len(rows), phrases=terms, hits=matches)
            alternatives = [r for r in rows if r["id"] != anchor["id"]]
            lexical = [r for r in alternatives if intent["term"].casefold() in r["text"].casefold()]
            neighbors = [r for r in alternatives if r["section_path"].split(" > ")[0] ==
                         anchor["section_path"].split(" > ")[0]]
            added = keep(lexical, intent["id"], 3)
            nearby = keep([r for r in neighbors if r not in added], intent["id"], 4)
            extra = keep([r for r in alternatives if r not in added + nearby], page, 5)
            for rows_to_add, role in ((added, "lexical_candidate"), (nearby, "same_article_topic"),
                                      (extra, "same_article_background")):
                for row in rows_to_add:
                    add(row, role)
            entry["discovery_candidates"] = [r["id"] for r in added + nearby]
            if intent["id"] in DISTRACTORS:
                wrong_part, wrong_id = DISTRACTORS[intent["id"]]
                [wrong] = [r for r in page_rows(wrong_part, wrong_id.split("/")[2]) if r["id"] == wrong_id]
                claim(wrong, intent["split"])
                add(wrong, "same_name_wrong_location")
                entry["wrong_location_candidate"] = wrong["id"]
            internal.append(entry)

        # Other destinations supply topical distractors and realistic guide text.
        for title in BACKGROUND:
            found = inventory.execute(
                "select id,bucket from pages where title=? and namespace='0' order by id", (title,)
            ).fetchall()
            for page, part in found:
                rows = page_rows(part, page)
                labels = (("landmark", ("museum", "fortress", "historic", "tower", "market")),
                          ("transport", ("airport", "ferry", "train", "station")))
                for kind, words in labels:
                    similar = [r for r in rows if any(word in r["text"].casefold() for word in words)]
                    for row in keep(similar, kind, 2):
                        add(row, "cross_destination_" + kind)
                for family in ("narrative", "listing"):
                    for row in keep([r for r in rows if r["family"] == family], title, 3):
                        add(row, "background_destination")

    # Same article/duplicate keys cannot connect intended evidence across the two folds.
    # Remove auxiliary rows that touch both bands through one article or duplicate group.
    for row in list(members.values()):
        splits = {groups.get(("page_id", row["page_id"])), groups.get(("exact_group", row["exact_group"]))}
        if {"blind", "development"} <= splits:
            del members[row["id"]]
    for entry in internal:
        entry["discovery_candidates"] = [key for key in entry["discovery_candidates"] if key in members]
        if entry["expected"] == "absent":
            terms = entry["absence_search"]["phrases"]
            matches = [r["id"] for r in members.values() if any(term in r["text"].casefold() for term in terms)]
            entry["absence_search"]["pool_rows"] = len(members)
            entry["absence_search"]["pool_phrase_hits"] = matches

    # Validate the same document/decision/page join used by the existing chunking pilot.
    selected = defaultdict(list)
    for row in members.values():
        selected[row["part"]].append(row)
    for part, rows in sorted(selected.items()):
        sample.load_partition(run.SOURCE, part, [
            row | {"characters": len(row["text"]), "eligibility": "index_eligible"} for row in rows])
    frozen = []
    for key, row in sorted(members.items()):
        frozen.append({field: row[field] for field in ("id", "part", "page_id", "title", "family",
                      "exact_group", "catalog_id", "geo_disposition", "revision", "source_url")} |
                      dict(characters=len(row["text"]), utf8_bytes=len(row["text"].encode()),
                           document_sha256=parts[row["part"]]["outputs"]["documents.parquet"],
                           selection_roles=sorted(roles[key])))

    review = OUT / "reviewer"
    private = OUT / "internal"
    review.mkdir(exist_ok=True)
    private.mkdir(exist_ok=True)
    for split in ("development", "blind"):
        freeze(review / f"{split}_queries.json", [dict(id=r["id"], queries=r["queries"])
                                                 for r in intents if r["split"] == split])
    freeze(private / "evidence_key.json", dict(schema="travelmind.retrieval-evidence/1",
           snapshot=sample.SNAPSHOT, status="authored_candidates_pending_human_review",
           intents=internal))
    freeze(private / "candidate_pool.json", dict(schema="travelmind.retrieval-pool/1", snapshot=sample.SNAPSHOT,
           source=old["source"], seed_sha256=digest(SEEDS), members=frozen))
    fragment_source = HERE / "fragment_review.json"
    fragments = sample.read(fragment_source)
    sample.require(fragments["snapshot_sha256"] == sample.SNAPSHOT and
                   {case["occurrence_id"] for case in fragments["cases"]} == REVIEW_FRAGMENTS,
                   "Fragment evidence or snapshot differs")
    freeze(OUT / "fragment_disposition_v1.json", dict(
        schema="travelmind.fragment-disposition/1", snapshot=sample.SNAPSHOT, approval="pending",
        effective=False, evidence_sha256=digest(fragment_source), upstream_eligibility_changed=False,
        occurrences=[x | dict(proposed_action="hold_only_this_occurrence_from_future_embeddings",
                              preserve_source=True, preserve_independent_listings=True)
                     for x in fragments["cases"]]))
    freeze(OUT / "retrieval_stats.json", dict(
        intents=len(intents), query_variants=3 * len(intents), partitions_read=len(parts),
        articles_read=len(pages), parents=len(frozen), distinct_pages=len({r["page_id"] for r in frozen}),
        byte_volume=sum(r["utf8_bytes"] for r in frozen),
        families=Counter(r["family"] for r in frozen),
        selection_roles=Counter(role for r in frozen for role in r["selection_roles"]),
        unlinked_listings=sum(r["family"] == "listing" and r["catalog_id"] is None for r in frozen),
        fresh_anchor_pages=len({r["page_id"] for r in members.values()
                                if "source_anchor" in roles[r["id"]] and r["page_id"] not in old_pages}),
        nonfresh_anchor_pages=len({r["page_id"] for r in members.values()
                                   if "source_anchor" in roles[r["id"]] and r["page_id"] in old_pages}),
        anchor_status=Counter(x["expected"] for x in internal),
        reviewed="pending", protected=isolation()))
    print(OUT / "retrieval_stats.json")


if __name__ == "__main__":
    build()
