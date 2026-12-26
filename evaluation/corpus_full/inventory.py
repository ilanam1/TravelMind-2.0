"""Stream revision bodies into a pinned, disk-backed inventory."""
import bz2
from hashlib import sha256
import json
import re
from urllib.parse import urlencode
from xml.etree import ElementTree as ET

from evaluation.corpus_pilot.geographic_context import build_context, parent_edges, source_parents, title_key
from evaluation.corpus_pilot.geography import geography

SCHEMA = """
CREATE TABLE pages (
    id TEXT PRIMARY KEY, bucket INTEGER NOT NULL, title TEXT NOT NULL, title_key TEXT NOT NULL,
    namespace TEXT NOT NULL, revision TEXT NOT NULL, payload TEXT NOT NULL
);
CREATE INDEX pages_bucket ON pages(bucket,id);
CREATE INDEX pages_title ON pages(namespace,title_key);
CREATE TABLE context (id TEXT PRIMARY KEY REFERENCES pages(id), payload TEXT NOT NULL);
CREATE TABLE relationships (id TEXT PRIMARY KEY REFERENCES pages(id), payload TEXT NOT NULL);
CREATE TABLE listing_matches (page_id TEXT NOT NULL, signature TEXT NOT NULL, hit TEXT NOT NULL);
CREATE INDEX listing_page ON listing_matches(page_id);
"""


def partition(page_id, partitions):
    if not page_id.isascii() or not page_id.isdecimal():
        raise ValueError("Expected a MediaWiki numeric page ID")
    return int(page_id)%partitions


def xml_pages(path, snapshot, limit=None):
    """The bounded mode never iterates past its selected page limit."""
    opener = bz2.open if path.suffix==".bz2" else open
    with opener(path,"rb") as stream:
        events = ET.iterparse(stream, events=("start","end"))
        _, root = next(events)
        language = root.attrib.get("{http://www.w3.org/XML/1998/namespace}lang")
        site = base = None
        count = 0
        for event,node in events:
            if event!="end":
                continue
            if node.tag.endswith("}siteinfo"):
                site = node.findtext("{*}dbname")
                base = node.findtext("{*}base")
            if not node.tag.endswith("}page"):
                continue
            revisions = node.findall("{*}revision")
            if len(revisions)!=1 or not (site and base and language):
                raise ValueError("Expected site metadata and a current-revision export")
            rev = revisions[0]
            body = rev.findtext("{*}text") or ""
            rid = rev.findtext("{*}id")
            redirect = node.find("{*}redirect")
            redirect_title = redirect.get("title") if redirect is not None else None
            if redirect_title is None:
                hit = re.match(r"\s*#redirect\s*\[\[([^\]]+)\]\]",body,re.I)
                redirect_title = hit[1].split("|",1)[0].strip() if hit else None
            yield dict(page_id=node.findtext("{*}id"),title=node.findtext("{*}title"),
                       namespace=node.findtext("{*}ns"),revision=rid,timestamp=rev.findtext("{*}timestamp"),
                       site=site,language=language,snapshot=snapshot,body=body,
                       body_sha256=sha256(body.encode()).hexdigest(),xml_sha1=rev.findtext("{*}sha1"),
                       url=base.split("/wiki/",1)[0]+"/w/index.php?"+urlencode({"oldid":rid}),
                       redirect=redirect_title,license="CC BY-SA 4.0",attribution="Wikivoyage contributors")
            node.clear()
            root.remove(node)
            count += 1
            if limit is not None and count>=limit:
                break


def populate(db,pages,partitions,index,features,holdout,expected_snapshot):
    # Only lightweight page headers and geographic facts remain resident after each body is staged.
    headers, facts, references, redirects, title_inventory = {},{},{},{},{}
    for page in pages:
        if any(not page.get(k) for k in ("page_id","title","namespace","revision","timestamp","site","language","url")):
            raise ValueError("Incomplete XML revision metadata")
        if page["snapshot"]!=expected_snapshot or page["site"]!="enwikivoyage" or page["language"]!="en":
            raise ValueError("Incorrect source snapshot, site or language")
        key = page["page_id"]
        if sha256(page["body"].encode()).hexdigest()!=page["body_sha256"]:
            raise ValueError(f"Body digest differs: {key}")
        db.execute("insert into pages values (?,?,?,?,?,?,?)",(key,partition(key,partitions),page["title"],
                   title_key(page["title"]),page["namespace"],page["revision"],json.dumps(page,ensure_ascii=False)))
        title_inventory[key] = {"title":page["title"]}
        if page["redirect"]:
            destination,_,_anchor = page["redirect"].partition("#")
            redirects[key]=[(page["redirect"],destination.strip() or None)]
        if page["namespace"]=="0":
            headers[key] = {"title":page["title"]}
            facts[key] = geography(page,index)
            references[key] = source_parents(page["body"]) if not page["redirect"] else []
    context = build_context(headers,facts,references,features,holdout)
    # Redirect edges are audited separately. They never become asserted tourism parent links.
    redirect_edges=parent_edges(title_inventory,{k:redirects.get(k,[]) for k in title_inventory},
                               dict.fromkeys(title_inventory,"title"))
    for key in title_inventory:
        value=context.get(key)
        if value is not None:
            db.execute("insert into context values (?,?)",(key,json.dumps(value,ensure_ascii=False)))
        db.execute("insert into relationships values (?,?)",(key,json.dumps(
            {"tourism_parents":value["parent_page_relationships"] if value else [],
             "redirects":redirect_edges[key]},ensure_ascii=False)))

