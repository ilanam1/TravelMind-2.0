"""Destination-scoped geographic admission.

The caller supplies a *trusted* GeoNames identity (never a model-generated string). A passage is admitted only when its
Wikivoyage page has accepted geographic evidence for exactly that settlement:

* ``direct_settlement``        the page is the settlement article (``direct_disposition == accepted``, same GeoNames id);
* ``district_parent``          a district page whose accepted parent settlement has that id (accepted corpus evidence);
* ``district_parent_overlay``  a district page admitted by the separate, reversible, evidence-backed overlay
                               (``data/district_parent_overlay_v1.json``, see ``evaluation/stage_6_23``).

Never admitted: country- or region-wide expansion, name-similarity matches, pages with a country conflict, pages whose
accepted country differs from the destination's, and any page of a same-named settlement with another GeoNames id.

Adapted from ``evaluation/geographic_hybrid/geography.py`` (``Geography._pages`` settlement/district branches and its
country rules). The research harness's broader scopes (region, country, multi-target, global, oracle) are deliberately
not carried over.
"""

import json
import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path

from .config import KnowledgeSettings
from .contracts import DestinationIdentity
from .store import ArtifactError, KnowledgeStore

OVERLAY_VERSION = "travelmind.district-parent-overlay/1"


@dataclass(frozen=True)
class AdmittedPage:
    page_id: str
    title: str
    revision: str
    reason: str          # direct_settlement | district_parent | district_parent_overlay


@dataclass(frozen=True)
class ScopeResolution:
    status: str          # ok | unresolved | ambiguous | country_mismatch
    geonames_id: str
    country_code: str | None = None
    pages: tuple[AdmittedPage, ...] = ()
    detail: str = ""

    @property
    def ok(self) -> bool:
        return self.status == "ok"


_SQL = """
select p.id, p.title, p.revision,
       json_extract(c.payload,'$.scope') scope,
       json_extract(c.payload,'$.direct_disposition') disposition,
       json_extract(c.payload,'$.direct_geonameid') direct,
       json_extract(c.payload,'$.district_parent_settlement.geonameid') parent,
       json_extract(c.payload,'$.country_context_code') country,
       json_extract(c.payload,'$.country_context_disposition') country_kind,
       json_extract(c.payload,'$.country_conflict') conflict
  from context c join pages p using(id)
 where p.namespace='0' and (json_extract(c.payload,'$.direct_geonameid')=?1
                         or json_extract(c.payload,'$.district_parent_settlement.geonameid')=?1)
 order by p.id
"""


def accepted_country(row) -> str | None:
    """Country only where the corpus corroborates it (mirrors the historical ``Geography._country``)."""
    if row["country_kind"] == "corroborated_claim" or (
            row["scope"] == "settlement" and row["direct"] and row["country_kind"] == "claim_only"):
        return row["country"]
    return None


@dataclass
class Overlay:
    entries: dict[str, list[dict]] = field(default_factory=dict)   # parent GeoNames id -> district entries
    version: str | None = None
    count: int = 0


def load_overlay(path: Path) -> Overlay:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("version") != OVERLAY_VERSION:
            return Overlay()
    except (OSError, ValueError):
        return Overlay()
    entries: dict[str, list[dict]] = {}
    for item in data.get("districts", []):
        entries.setdefault(str(item["parent_geonames_id"]), []).append(item)
    return Overlay(entries, data["version"], sum(len(v) for v in entries.values()))


class GeoResolver:
    def __init__(self, store: KnowledgeStore, settings: KnowledgeSettings) -> None:
        self.store = store
        self.settings = settings
        self._cache: OrderedDict[tuple[str, str | None], ScopeResolution] = OrderedDict()
        self._lock = threading.Lock()
        self.overlay = load_overlay(settings.overlay_path) if settings.district_overlay else Overlay()

    def resolve(self, identity: DestinationIdentity) -> ScopeResolution:
        key = (identity.geonames_id, identity.country_code)
        with self._lock:
            if key in self._cache:
                self._cache.move_to_end(key)
                return self._cache[key]
        resolution = self._resolve(identity)
        with self._lock:
            self._cache[key] = resolution
            while len(self._cache) > 256:
                self._cache.popitem(last=False)
        return resolution

    def _resolve(self, identity: DestinationIdentity) -> ScopeResolution:
        gid = identity.geonames_id
        db = self.store.inventory()
        try:
            rows = db.execute(_SQL, [gid]).fetchall()
            direct = [r for r in rows if r["scope"] == "settlement" and r["disposition"] == "accepted"
                      and r["direct"] == gid and not r["conflict"]]
            if not direct:
                return ScopeResolution("unresolved", gid, detail="No accepted Wikivoyage settlement page for this id")
            if len(direct) > 1:
                return ScopeResolution("ambiguous", gid, detail="Several accepted settlement pages claim this id")
            page = direct[0]
            country = accepted_country(page)
            if identity.country_code and country and identity.country_code != country:
                return ScopeResolution("country_mismatch", gid, country,
                                       detail="The accepted page country differs from the destination country")
            pages = [AdmittedPage(page["id"], page["title"], page["revision"], "direct_settlement")]
            admitted = {page["id"]}
            for row in rows:
                if row["scope"] != "district" or row["parent"] != gid or row["conflict"] or row["id"] in admitted:
                    continue
                if country and accepted_country(row) not in (None, country):
                    continue
                pages.append(AdmittedPage(row["id"], row["title"], row["revision"], "district_parent"))
                admitted.add(row["id"])
            pages.extend(self._overlay_pages(db, page, country, admitted))
            return ScopeResolution("ok", gid, country, tuple(pages))
        except ArtifactError:
            raise
        finally:
            db.close()

    def _overlay_pages(self, db, parent, country, admitted) -> list[AdmittedPage]:
        """Overlay districts are re-checked against the live inventory: id, title, revision, scope and no conflict."""
        out: list[AdmittedPage] = []
        for item in self.overlay.entries.get(str(parent["direct"]), ()):
            if item["parent_page_id"] != parent["id"] or item["district_page_id"] in admitted:
                continue
            row = db.execute(
                """select p.id, p.title, p.revision, json_extract(c.payload,'$.scope') scope,
                          json_extract(c.payload,'$.country_conflict') conflict,
                          json_extract(c.payload,'$.district_parent_settlement.geonameid') parent
                     from pages p join context c using(id) where p.id=? and p.namespace='0'""",
                [item["district_page_id"]]).fetchone()
            if (row is None or row["scope"] != "district" or row["conflict"] or row["parent"] is not None
                    or row["title"] != item["district_title"] or row["revision"] != item["district_revision"]):
                continue          # stale or inconsistent entry: ignored, never trusted
            out.append(AdmittedPage(row["id"], row["title"], row["revision"], "district_parent_overlay"))
            admitted.add(row["id"])
        return out
