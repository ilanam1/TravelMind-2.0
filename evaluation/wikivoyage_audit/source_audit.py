"""Stream a MediaWiki export and verify its derivatives without writing source data."""

import bz2
from collections import Counter, defaultdict
from hashlib import sha256
import re
import xml.etree.ElementTree as ET

import pyarrow.parquet as pq


HEADING = re.compile(r"(?m)^(={2,6})[ \t]*(.*?)[ \t]*\1[ \t]*$")
PAGE_MARKERS = {
    "geo": r"\{\{\s*geo\s*\|",
    "parent": r"\{\{\s*ispartof\s*\|",
    "disambiguation": r"\{\{\s*(?:disamb|disambig|disambiguation)\s*[|}]",
    "phrasebook": r"\{\{\s*(?:outline|usable|guide|star)?phrasebook\s*[|}]",
    "region": r"\{\{\s*(?:outline|usable|guide|star)region\s*[|}]",
    "country": r"\{\{\s*(?:outline|usable|guide|star)country\s*[|}]",
    "city": r"\{\{\s*(?:outline|usable|guide|star)(?:city|hugecity|bigcity|smallcity)\s*[|}]",
    "maintenance": r"\{\{\s*(?:cleanup|merge|move|style|stub|delete|vfd)\s*[|}]",
}
PAGE_MARKERS = {k: re.compile(v, re.I) for k, v in PAGE_MARKERS.items()}


def sections(text):
    headings = list(HEADING.finditer(text))
    intro = text[:headings[0].start() if headings else len(text)].strip()
    if intro:
        yield "Introduction", 1, "Introduction", intro
    stack = []
    for i, heading in enumerate(headings):
        level, title = len(heading[1]), heading[2].strip()
        stack = [(depth, name) for depth, name in stack if depth < level]
        stack.append((level, title))
        end = headings[i+1].start() if i+1 < len(headings) else len(text)
        yield title, level, " > ".join(name for _, name in stack), text[heading.end():end].strip()


def add_record(digest, fields):
    for value in fields:
        encoded = str(value).encode("utf-8")
        digest.update(len(encoded).to_bytes(8, "big"))
        digest.update(encoded)


def records(path, columns):
    for batch in pq.ParquetFile(path).iter_batches(batch_size=512, columns=columns):
        yield from zip(*(column.to_pylist() for column in batch.columns), strict=True)


def source_audit(dump, articles, section_file, listing_file):
    articles_by_id = {key: (title, sha256(body.encode()).digest())
                      for key, title, body in records(articles, ["article_id", "article_title", "text_raw"])}
    section_hashes = defaultdict(sha256)
    for key, title, level, path, body in records(
        section_file, ["article_id", "section_title", "heading_level", "section_path", "text_raw"]
    ):
        add_record(section_hashes[key], (title, level, path, body))
    sample = defaultdict(list)
    for page, listing, body in records(listing_file, ["article_id", "listing_id", "description_raw"]):
        if body and int(listing[3:]) % 101 == 0:
            sample[page].append(body)
    counts, namespaces, markers, missing = Counter(), Counter(), Counter(), Counter()
    page_ids, revision_ids, visited = set(), set(), set()
    earliest, latest = None, None
    examples = {}
    with bz2.open(dump, "rb") as stream:
        events = ET.iterparse(stream, events=("start", "end"))
        _, root = next(events)
        for event, node in events:
            if event != "end":
                continue
            if node.tag.endswith("}siteinfo"):
                site = {field: node.findtext("{*}" + field) for field in ("dbname", "sitename", "base", "generator")}
                site["language"] = root.attrib.get("{http://www.w3.org/XML/1998/namespace}lang")
                site["export_version"] = root.get("version")
            if not node.tag.endswith("}page"):
                continue
            ns, key, title = (node.findtext("{*}" + f) for f in ("ns", "id", "title"))
            rev = node.find("{*}revision")
            body = rev.findtext("{*}text") or ""
            rid, timestamp = (rev.findtext("{*}" + f) for f in ("id", "timestamp"))
            for name in ("parentid", "timestamp", "sha1", "model", "format", "contributor", "text", "id"):
                missing["revision." + name] += rev.find("{*}" + name) is None
            for name in ("id", "ns", "title", "redirect"):
                missing["page." + name] += node.find("{*}" + name) is None
            counts["pages"] += 1
            namespaces[ns] += 1
            counts["duplicate_page_id"] += key in page_ids
            counts["duplicate_revision_id"] += rid in revision_ids
            page_ids.add(key)
            revision_ids.add(rid)
            counts["missing_page_key_or_title"] += not (key and title)
            counts["missing_revision_id_or_timestamp"] += not (rid and timestamp)
            counts["multiple_revisions"] += len(node.findall("{*}revision")) > 1
            redirect = node.find("{*}redirect") is not None or body.lstrip().lower().startswith("#redirect")
            counts["redirect_pages"] += redirect
            if ns == "0":
                counts["main_redirects"] += redirect
                counts["main_nonredirect_empty"] += not redirect and not body.strip()
            if ns == "0" and not redirect and body.strip():
                visited.add(key)
                earliest = min(earliest or timestamp, timestamp)
                latest = max(latest or timestamp, timestamp)
                counts["articles"] += 1
                counts["article_key_title_body_mismatch"] += (
                    articles_by_id.get(key) != (title, sha256(body.encode()).digest())
                )
                digest = sha256()
                for section in sections(body):
                    add_record(digest, section)
                    counts["sections_from_xml"] += 1
                counts["section_sequence_mismatch_articles"] += (
                    key not in section_hashes or digest.digest() != section_hashes[key].digest()
                )
                for name, pattern in PAGE_MARKERS.items():
                    markers[name] += bool(pattern.search(body))
                for description in sample.get(key, []):
                    counts["sample_nonblank_listing_descriptions"] += 1
                    counts["sample_literal_present_in_xml_page"] += description in body
                if key in {"10", "5463", "14932", "14937", "37832"}:
                    examples[key] = {"title": title, "revision_id": rid, "timestamp": timestamp}
            root.clear()
    counts["article_keys_absent_from_eligible_xml"] = len(articles_by_id.keys() - visited)
    counts["section_parent_keys_absent_from_eligible_xml"] = len(section_hashes.keys() - visited)
    return {"site": site, "counts": counts, "namespaces": namespaces, "article_template_proxies": markers,
            "missing_xml_elements": {k: {"n": v, "pct": round(100*v/counts["pages"],4)} for k,v in missing.items()},
            "eligible_revision_range": [earliest, latest], "example_revisions": examples}
