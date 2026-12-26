"""Deterministic attraction thumbnails: verified Wikidata identity -> P18 -> Wikimedia Commons file metadata.

No search by name, no model calls and no image bytes are stored. An image is attached only when the attraction
has exactly one verified Wikidata identity. Everything else resolves to a placeholder status.
"""

import asyncio
import json
import logging
import os
import re
import sqlite3
import time
from html import unescape
from typing import Literal
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, Field

from .db import DatasetUnavailable, DuckDBQueryService
from .discovery_provider import bounded_bytes, wikimedia_user_agent
from .discovery_store import DiscoveryOverlay
from .pois import identity_labels

log = logging.getLogger(__name__)
QID = re.compile(r"Q[1-9][0-9]{0,15}")
MAX_IDS = 24
THUMBNAIL_WIDTH = 320
FRESH_SECONDS = 30 * 86_400
MISSING_SECONDS = 7 * 86_400
FAILURE_SECONDS = 600
# Commons currently serves thumbnails from thumb.wikimedia.org (observed live); upload.wikimedia.org is the classic host.
THUMBNAIL_HOSTS = frozenset({"upload.wikimedia.org", "thumb.wikimedia.org"})
ImageStatus = Literal["resolved", "none", "ambiguous", "unavailable", "disabled"]


class AttractionImage(BaseModel):
    status: ImageStatus
    thumbnail_url: str | None = None
    page_url: str | None = None
    provider: str | None = None
    author: str | None = None
    license: str | None = None
    license_url: str | None = None
    retrieved_at: int | None = Field(default=None, description="Unix seconds of the provider lookup.")


def plain_text(value: str | None) -> str | None:
    text = " ".join(unescape(re.sub(r"<[^>]*>", " ", value or "")).split())
    return text[:200] or None


def https_host(url: object, hosts: frozenset[str]) -> bool:
    return isinstance(url, str) and (parts := urlsplit(url)).scheme == "https" and parts.hostname in hosts


def qids_for(poi_ids: list[str], metadata: dict[str, dict], offers: dict[str, set[str]]) -> dict[str, str | None]:
    """One verified Wikidata id per catalog id; None when absent, and the string 'ambiguous' on conflict."""
    result: dict[str, str | None] = {}
    for poi_id in poi_ids:
        if poi_id.startswith("ext:wd:") and QID.fullmatch(poi_id[7:]):
            result[poi_id] = poi_id[7:]
            continue
        row = metadata.get(poi_id, {})
        found = {value for key in ("wikidata", "wikidata_osm", "wikidata_wv")
                 if isinstance(value := row.get(key), str) and QID.fullmatch(value)}
        found |= offers.get(poi_id, set())
        result[poi_id] = next(iter(found)) if len(found) == 1 else ("ambiguous" if found else None)
    return result


class AttractionImageResolver:
    def __init__(self, overlay: DiscoveryOverlay, db: DuckDBQueryService, catalog_path, *,
                 transport: httpx.AsyncBaseTransport | None = None):
        self.overlay, self.db, self.catalog_path, self.transport = overlay, db, catalog_path, transport
        self._lock = asyncio.Lock()  # one network resolution at a time; concurrent callers reuse its cache writes

    @staticmethod
    def enabled() -> bool:
        return os.environ.get("TRAVELMIND_IMAGES_ALLOW_LIVE", "1") != "0"

    def _identities(self, poi_ids: list[str]) -> dict[str, str | None]:
        try:
            metadata = identity_labels(self.db, self.catalog_path, [item for item in poi_ids if not item.startswith("ext:")])
        except (DatasetUnavailable, OSError):
            metadata = {}
        try:
            offers = self.overlay.offer_wikidata(tuple(poi_ids))
        except (OSError, sqlite3.Error):
            offers = {}
        return qids_for(poi_ids, metadata, offers)

    def _cached(self, qids: tuple[str, ...]) -> dict[str, AttractionImage]:
        try:
            rows = self.overlay.images(qids, int(time.time()))
        except (OSError, sqlite3.Error):
            return {}
        found = {}
        for key, record in rows.items():
            try:
                found[key] = AttractionImage.model_validate_json(record)
            except ValueError:
                continue
        return found

    async def resolve(self, poi_ids: list[str]) -> dict[str, AttractionImage]:
        """Never raises: every requested id gets a status, and failures degrade to placeholders."""
        ids = list(dict.fromkeys(poi_ids))[:MAX_IDS]
        try:
            identities = await asyncio.to_thread(self._identities, ids)
            wanted = tuple(dict.fromkeys(q for q in identities.values() if q and q != "ambiguous"))
            cached = await asyncio.to_thread(self._cached, wanted)
            missing = [q for q in wanted if q not in cached]
            if missing and self.enabled():
                async with self._lock:
                    cached = await asyncio.to_thread(self._cached, wanted)  # a concurrent caller may have filled it
                    missing = [q for q in wanted if q not in cached]
                    if missing:
                        cached.update(await self._fetch(missing))
        except Exception:  # noqa: BLE001 - image problems must never affect recommendations or planning
            log.warning("attraction_images_unavailable")
            identities, cached = {item: None for item in ids}, {}
        out = {}
        for poi_id in ids:
            qid = identities.get(poi_id)
            if qid == "ambiguous":
                out[poi_id] = AttractionImage(status="ambiguous")
            elif qid is None:
                out[poi_id] = AttractionImage(status="none")
            else:
                out[poi_id] = cached.get(qid) or AttractionImage(status="disabled" if not self.enabled() else "unavailable")
        return out

    async def _fetch(self, qids: list[str]) -> dict[str, AttractionImage]:
        now = int(time.time())
        results: dict[str, AttractionImage] = {}
        rows: list[tuple[str, int, str]] = []
        headers = {"User-Agent": wikimedia_user_agent()}
        try:
            async with httpx.AsyncClient(transport=self.transport, timeout=httpx.Timeout(8, connect=3),
                                         follow_redirects=False, trust_env=False) as client:
                entities = json.loads(await bounded_bytes(client, "GET", "https://www.wikidata.org/w/api.php", 4_000_000, params={
                    "action": "wbgetentities", "ids": "|".join(qids), "props": "claims", "format": "json"},
                    headers=headers))["entities"]
                files = {}
                for qid in qids:
                    claims = (entities.get(qid) or {}).get("claims", {}).get("P18", [])
                    usable = [c for c in claims if c.get("rank") != "deprecated" and isinstance((c.get("mainsnak") or {}).get("datavalue", {}).get("value"), str)]
                    preferred = [c for c in usable if c.get("rank") == "preferred"]
                    chosen = (preferred or usable)[:1]
                    files[qid] = chosen[0]["mainsnak"]["datavalue"]["value"] if chosen else None
                titles = sorted({name for name in files.values() if name})
                pages = {}
                if titles:
                    data = json.loads(await bounded_bytes(client, "GET", "https://commons.wikimedia.org/w/api.php", 2_000_000, params={
                        "action": "query", "prop": "imageinfo", "iiprop": "url|extmetadata", "iiurlwidth": THUMBNAIL_WIDTH,
                        "titles": "|".join("File:" + name for name in titles), "format": "json", "redirects": 1},
                        headers=headers))
                    for page in (data.get("query", {}).get("pages") or {}).values():
                        info = (page.get("imageinfo") or [{}])[0]
                        pages[str(page.get("title", "")).removeprefix("File:").replace("_", " ")] = info
        except (httpx.HTTPError, DatasetUnavailable, ValueError, KeyError, TypeError, AttributeError, OSError):
            log.warning("attraction_images_provider_unavailable")
            failure = AttractionImage(status="unavailable", retrieved_at=now)
            for qid in qids:  # short negative cache stops repeated requests while the provider is down
                rows.append((qid, now + FAILURE_SECONDS, failure.model_dump_json()))
                results[qid] = failure
            await asyncio.to_thread(self._store, rows)
            return results
        for qid in qids:
            name = files.get(qid)
            info = pages.get(name.replace("_", " ")) if name else None
            meta = (info or {}).get("extmetadata") or {}
            license_name = plain_text((meta.get("LicenseShortName") or {}).get("value"))
            thumb, page_url = (info or {}).get("thumburl"), (info or {}).get("descriptionurl")
            if info and license_name and https_host(thumb, THUMBNAIL_HOSTS) \
                    and https_host(page_url, frozenset({"commons.wikimedia.org"})):
                license_url = (meta.get("LicenseUrl") or {}).get("value")
                image = AttractionImage(
                    status="resolved", thumbnail_url=thumb, page_url=page_url, provider="Wikimedia Commons",
                    author=plain_text((meta.get("Artist") or {}).get("value")) or plain_text((meta.get("Credit") or {}).get("value")),
                    license=license_name, license_url=license_url if https_host(license_url, frozenset({"creativecommons.org"})) else None,
                    retrieved_at=now)
                rows.append((qid, now + FRESH_SECONDS, image.model_dump_json()))
            else:
                image = AttractionImage(status="none", retrieved_at=now)
                rows.append((qid, now + MISSING_SECONDS, image.model_dump_json()))
            results[qid] = image
        await asyncio.to_thread(self._store, rows)
        return results

    def _store(self, rows: list[tuple[str, int, str]]) -> None:
        try:
            self.overlay.store_images(rows)
        except (OSError, sqlite3.Error):
            log.warning("attraction_images_cache_unavailable")
