"""Typed oracle context and geographic routing for the bounded blind successor."""

from collections import defaultdict

from . import blind_evaluation as base

SCHEMA = "travelmind.blind-geographic-context/2"
AREAS = {"region", "island", "geographic_area"}
FIELDS = {"scope", "identifier", "resolution_status", "provenance", "uncertainty"}


def reliable_country(geo):
    if not geo["country_conflict"] and (base.fix.identity(geo) or
                                         geo["country_context_disposition"] == "corroborated_claim"):
        return geo["country_context_code"]
    return None


def parent_ids(geo):
    return [edge["page_id"] for edge in geo["parent_page_relationships"]
            if edge["disposition"] == "resolved" and edge["page_id"]]


def admit(data, chunks, lookup, intents):
    """Validate supplied context against frozen chunk metadata and indexed inventory rows."""
    require = base.require
    require(isinstance(data, dict) and set(data) == {"schema", "contexts"} and data["schema"] == SCHEMA
            and isinstance(data["contexts"], dict) and set(data["contexts"]) == intents,
            "Every blind intent requires one versioned context record")
    settlements = defaultdict(dict)
    for chunk in chunks:
        geo = chunk["geography"]
        if identifier := base.fix.identity(geo):
            settlements[identifier][geo["country_context_code"]] = geo
    targets = {}
    for intent, row in data["contexts"].items():
        require(isinstance(row, dict) and set(row) == FIELDS, "Invalid context record")
        scope, identifier, status, source, uncertainty = (
            row[k] for k in ("scope", "identifier", "resolution_status", "provenance", "uncertainty"))
        require(isinstance(source, dict) and set(source) == {"kind", "source_page_id"} and
                isinstance(uncertainty, str) and
                (source["source_page_id"] is None or (isinstance(source["source_page_id"], str)
                                                      and source["source_page_id"].isascii()
                                                      and source["source_page_id"].isdigit())),
                "Invalid context provenance or uncertainty")
        page = source["source_page_id"]
        if scope == "settlement":
            require(status == "accepted" and source == {"kind": "frozen_settlement", "source_page_id": None}
                    and isinstance(identifier, str) and len(settlements.get(identifier, {})) == 1,
                    "Settlement ID is missing, unaccepted or conflicting")
            target = next(iter(settlements[identifier].values()))
        elif scope == "region":
            require(status == "accepted" and page is not None and isinstance(identifier, str)
                    and source["kind"] in ("resolved_tourism_parent", "inventory_area"),
                    "Region requires pinned area or resolved tourism parent evidence")
            origin = lookup(page)
            target = lookup(identifier)
            require(origin and target and not origin["country_conflict"] and not target["country_conflict"]
                    and target["scope"] in AREAS and (
                        (source["kind"] == "inventory_area" and page == identifier) or
                        (source["kind"] == "resolved_tourism_parent" and identifier in parent_ids(origin)))
                    and (not reliable_country(origin) or not reliable_country(target) or
                         reliable_country(origin) == reliable_country(target)),
                    "Regional evidence is unavailable, unaccepted or conflicting")
        elif scope == "country":
            require(status == "accepted" and page is not None and source["kind"] == "inventory_country"
                    and isinstance(identifier, str), "Country requires pinned country evidence")
            target = lookup(page)
            require(target and target["scope"] == "country" and reliable_country(target) == identifier,
                    "Country code is unavailable, uncorroborated or conflicting")
        else:
            require(scope == "unresolved" and identifier is None and status in ("unresolved", "conflicting")
                    and source["kind"] == "oracle_abstention" and uncertainty.strip()
                    and (page is None or lookup(page)), "Unresolved context cannot claim a verified identifier")
            target = None
        targets[intent] = row | {"target": target}
    return targets


def belongs_to(page, area, lookup):
    """Reach an area through conflict-free resolved tourism links only."""
    pending = [page]
    seen = set()
    while pending:
        current = pending.pop()
        if current in seen:
            continue
        seen.add(current)
        node = lookup(current)
        if not node or node["country_conflict"]:
            continue
        if current == area:
            return True
        pending.extend(parent_ids(node))
    return False


def broad_signal(context, chunk, lookup):
    scope = context["scope"]
    if scope == "unresolved":
        return "unresolved_context"
    hit = chunk["geography"]
    if hit["country_conflict"]:
        return "conflict"
    home, other = reliable_country(context["target"]), reliable_country(hit)
    if home and other and home != other:
        return "different_country"
    if scope == "region" and belongs_to(str(chunk["article"]["page_id"]), context["identifier"], lookup):
        return "tourism_area"
    if home and home == other:
        return "country_context"
    return "unknown"


def tracks(context, tags):
    allowed = {key for key, value in tags.items() if value != "different_country"}
    if context["scope"] == "region":
        primary = {key for key, value in tags.items() if value == "tourism_area"}
        return primary, allowed - primary
    return allowed, set()


def rank_one(query, vector, context, chunks, docs, locations, lexical, lookup):
    if context["scope"] == "settlement":
        return base.rank_one(query, vector, context["target"], chunks, docs, locations, lexical)
    tags = {chunk["chunk_id"]: broad_signal(context, chunk, lookup) for chunk in chunks}
    primary, fallback = tracks(context, tags)

    def hybrid(scope):
        return base.ranking.fusion(lexical.rank(query, scope, base.DEPTH),
            base.ranking.exact(docs, vector, locations, scope, base.DEPTH), base.DEPTH) if scope else []

    first = hybrid(primary)
    rest = hybrid(fallback) if len(primary) < base.K else []
    return base.fix.concatenate((cid for cid, _ in first), (cid for cid, _ in rest), base.K), tags
