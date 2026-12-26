"""Add page-level context to the frozen pilot's direct geographic decisions."""
from collections import defaultdict
import re
import unicodedata

import mwparserfromhell as mw
from mwparserfromhell.nodes import Wikilink

from .checks.verify import country_hits


def title_key(title):
    return " ".join(unicodedata.normalize("NFKC", title).replace("_", " ").casefold().split())


def source_parents(body):
    parents = []
    for template in mw.parse(body, skip_style_tags=True).filter_templates(recursive=False):
        if title_key(str(template.name)) != "ispartof":
            continue
        for param in template.params:
            if str(param.name).strip() != "1":
                continue
            raw = str(param.value).strip()
            nodes = mw.parse(raw).nodes
            title = str(nodes[0].title).strip() if len(nodes)==1 and isinstance(nodes[0], Wikilink) else raw
            parents.append((raw, title if title and not re.search(r"[{}\[\]#<>|:]", title) else None))
    return parents


def parent_edges(pages, references, scopes):
    index = defaultdict(list)
    for key,page in sorted(pages.items()):
        index[title_key(page["title"])].append(key)
    graph = {}
    for key,parents in sorted(references.items()):
        edges = []
        for raw,title in parents:
            matches = index.get(title_key(title),[]) if title else []
            target = matches[0] if len(matches)==1 else None
            if not title:
                status = "unparsed"
            elif len(matches)>1:
                status = "ambiguous"
            elif target is None:
                status = "missing_from_cache"
            elif scopes[target] in {"redirect","disambiguation"}:
                status = "non_destination_target"
            else:
                status = "resolved"
            edges.append(dict(source=raw,title=title,disposition=status,candidate_page_ids=matches,
                              page_id=target if status=="resolved" else None))
        graph[key] = edges

    def reaches(start,goal):
        pending = [start]
        seen = set()
        while pending:
            key = pending.pop()
            if key==goal:
                return True
            if key not in seen:
                seen.add(key)
                pending.extend(edge["page_id"] for edge in graph[key] if edge["page_id"] is not None)
        return False

    for key,target in [(key,edge) for key,edges in graph.items() for edge in edges
                       if edge["page_id"] is not None and reaches(edge["page_id"],key)]:
        target.update(disposition="cycle",page_id=None)
    return graph


def country_names(features):
    names = defaultdict(set)
    for feature in features:
        props = feature["properties"]
        code = props.get("ISO_A2")
        if code=="-99":
            code = props.get("ISO_A2_EH")
        if code and re.fullmatch(r"[A-Z]{2}",code):
            for field in ("ADMIN","NAME","NAME_LONG","FORMAL_EN"):
                if props.get(field):
                    names[title_key(props[field])].add(code)
    return names


def settlement_diagnosis(record):
    if record["scope"]!="settlement":
        return None
    if record["geonameid"]:
        return "accepted"
    candidates = record["candidates"]
    if not candidates:
        return "no_name_or_alias_candidate"
    if not record["source_coordinates"]:
        return "missing_usable_source_coordinates"
    distances = [c["km"] for c in candidates if c["km"] is not None]
    if not distances:
        return "candidate_coordinates_unavailable"
    if sum(km<=25 for km in distances)>1:
        return "multiple_plausible_candidates"
    return "no_candidate_within_acceptance_radius"


def build_context(pages, geography, references, features, holdout):
    scopes = {key:r["scope"] for key,r in geography.items()}
    edges = parent_edges(pages,references,scopes)
    names = country_names(features)
    result = {}
    for key,record in sorted(geography.items()):
        page = pages[key]
        scope = record["scope"]
        direct = record["geonameid"]
        point = record["source_coordinates"]
        point_codes = sorted({code for code in country_hits(*point,features) if code and
                              re.fullmatch(r"[A-Z]{2}",code)}) if point else []
        claims = []
        strong = set()
        weak = set()

        def claim(kind,title,codes,confidence):
            if codes:
                claims.append(dict(kind=kind,title=title,country_codes=sorted(codes)))
                (strong if confidence else weak).update(codes)

        if direct:
            selected, = [c for c in record["candidates"] if c["id"]==direct]
            if selected["country"]:
                claim("accepted_settlement_country",page["title"],{selected["country"]},True)
        if scope=="country":
            claim("country_article_title",page["title"],names[title_key(page["title"])],True)
        parent_settlements = []
        for edge in edges[key]:
            target = edge["page_id"]
            if target is not None:
                parent = geography[target]
                if parent["scope"]=="country":
                    claim("resolved_country_parent",edge["title"],names[title_key(pages[target]["title"])],True)
                if scope=="district" and parent["scope"]=="settlement" and parent["geonameid"]:
                    candidate, = [c for c in parent["candidates"] if c["id"]==parent["geonameid"]]
                    if candidate["country"]:
                        claim("district_parent_settlement_country",edge["title"],{candidate["country"]},True)
                    parent_settlements.append(dict(page_id=target,geonameid=parent["geonameid"]))
            elif edge["disposition"]=="missing_from_cache" and edge["title"]:
                claim("unresolved_parent_country_name_candidate",edge["title"],
                      names[title_key(edge["title"])],False)
        all_claims = strong | weak
        conflict = len(strong)>1 or bool(point_codes and all_claims and not all_claims.intersection(point_codes))
        conflict = conflict or bool(strong and weak and not weak.intersection(strong))
        context_code = None
        if conflict:
            state = "conflicting"
        elif scope in {"topic","phrasebook","itinerary","redirect","disambiguation","unknown"}:
            state = "scope_abstention"
        elif len(point_codes)>1 or len(all_claims)>1:
            state = "ambiguous"
        elif len(strong)==1:
            context_code, = strong
            state = "corroborated_claim" if point_codes else "claim_only"
        elif len(weak)==1 and point_codes==sorted(weak):
            context_code, = weak
            state = "corroborated_parent_name_candidate"
        elif point_codes:
            state = "point_only"
        elif weak:
            state = "parent_name_candidate_only"
        else:
            state = "no_evidence"
        district_parent = sorted({(p["page_id"],p["geonameid"]) for p in parent_settlements})
        result[key] = dict(
            title=page["title"], holdout=key in holdout, scope=scope,
            direct_geonameid=direct, direct_disposition=record["disposition"],
            direct_diagnosis=settlement_diagnosis(record), direct_candidates=record["candidates"],
            source_coordinates=point, point_country_codes=point_codes, country_claims=claims,
            country_context_code=context_code, country_context_disposition=state, country_conflict=conflict,
            parent_page_relationships=edges[key], district_title_prefix=page["title"].split("/",1)[0]
            if scope=="district" and "/" in page["title"] else None,
            district_parent_settlement_candidates=[dict(page_id=p,geonameid=g) for p,g in district_parent],
            district_parent_settlement=parent_settlements[0] if len(district_parent)==1 and not conflict else None,
        )
    return result
