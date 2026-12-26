import hashlib
import math
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from threading import Lock

from .accommodation import external_is_accommodation, is_accommodation
from .db import DatasetUnavailable, DuckDBQueryService
from .discovery_store import DiscoveryOverlay

OSM_PATTERN = r"([^:]+):(node|way|relation):([0-9]+)"


class SelectionError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


@dataclass(frozen=True)
class ProviderKey:
    namespace: str
    record_id: str


@dataclass(frozen=True)
class AcceptedCatalogPOI:
    catalog_id: str
    name: str
    latitude: float
    longitude: float
    key: ProviderKey
    snapshot_sha256: str
    provenance: dict[str, str | None]


def _unreliable() -> SelectionError:
    return SelectionError(422, "unreliable_poi_identity", "This catalog POI lacks an accepted source identity or coordinates.")


def _key_conflict() -> SelectionError:
    return SelectionError(409, "poi_source_conflict", "The provider identity requires reconciliation.")


class TrustedPOICatalog:
    def __init__(self, db: DuckDBQueryService, path: Path, overlay: DiscoveryOverlay | None = None) -> None:
        self._db = db
        self._path = path
        self.overlay = overlay
        self._digest_lock = Lock()
        self._cached_digest: tuple[tuple[int, ...], str] | None = None

    def _stamp(self) -> tuple[int, ...]:
        info = self._path.stat()
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns

    def _digest(self, stamp: tuple[int, ...]) -> str:
        with self._digest_lock:
            if self._cached_digest is None or self._cached_digest[0] != stamp:
                with self._path.open("rb") as source:
                    digest = hashlib.file_digest(source, "sha256").hexdigest()
                if self._stamp() != stamp:
                    raise DatasetUnavailable
                self._cached_digest = stamp, digest
            return self._cached_digest[1]

    def listed_website(self, catalog_id: str) -> str | None:
        """The public HTTPS website the catalog's own listing names for this record, if any. It is a pointer for the traveller and
        is never treated as verified visitor information."""
        if catalog_id.startswith("ext:") or not catalog_id.strip():
            return None
        try:
            from .discovery_store import public_https_url
            from .pois import _identity_columns
            info = self._path.stat()
            if "url" not in _identity_columns(self._path, info.st_mtime_ns, info.st_size):
                return None
            rows = self._db.query(self._path, "SELECT trim(url) AS url FROM read_parquet(?) WHERE poi_id = ? AND coalesce(trim(url), '') <> '' LIMIT 3",
                                  catalog_id)
            sites = set()
            for row in rows:
                address = row["url"]
                if re.match(r"https?://", address):
                    public_https_url("https://" + address.split("://", 1)[1])  # same public-host rules; shown only as a link
                    sites.add(address)
        except (OSError, DatasetUnavailable, ValueError):
            return None
        return next(iter(sites)) if len(sites) == 1 else None

    def _unique_osm_key(self, kind: str, identifier: str) -> None:
        pattern = "^" + OSM_PATTERN + "$"
        matches = self._db.query(self._path, """
            SELECT poi_id FROM read_parquet(?)
            WHERE regexp_extract(osm_source_id, ?, 2) = ?
              AND ltrim(regexp_extract(osm_source_id, ?, 3), '0') = ?
            LIMIT 2
        """, pattern, kind, pattern, identifier)
        if len(matches) != 1:
            raise _key_conflict()

    def _provider(self, record: dict, catalog_id: str, digest: str) -> ProviderKey:
        osm_id, wv_id = record["osm_source_id"], record["wv_source_id"]
        source_type = record["source_type"]
        if source_type in {"osm_only", "matched"} and osm_id and catalog_id == f"osm:{osm_id}":
            parsed = re.fullmatch(OSM_PATTERN, osm_id)
            if parsed is None:
                raise _unreliable()
            kind, raw_number = parsed.group(2, 3)
            identifier = raw_number.lstrip("0")
            if not identifier or len(identifier) > 19 or (len(identifier) == 19 and identifier > "9223372036854775807"):
                raise _unreliable()
            self._unique_osm_key(kind, identifier)
            return ProviderKey(f"tm:osm:{kind}", identifier)

        if (source_type == "wikivoyage_only" and not osm_id and wv_id and catalog_id == f"wv:{wv_id}"
            and re.fullmatch(r"wv_[0-9]{1,32}", wv_id)
            and re.fullmatch(r"[1-9][0-9]{0,31}", record["article_id"] or "")):
            matches = self._db.query(self._path, "SELECT poi_id FROM read_parquet(?) WHERE wv_source_id = ? LIMIT 2", wv_id)
            if len(matches) != 1:
                raise _key_conflict()
            # Extracted listing IDs can be recycled in a different snapshot.
            return ProviderKey(f"tm:wikivoyage:en:listing:{digest}", wv_id)
        raise _unreliable()

    def is_accommodation(self, catalog_id: str, destination_id: str | None = None) -> bool:
        """Whether a catalog record is lodging by the shared rule. Used to refuse *new* selections; saved visits are untouched."""
        if catalog_id.startswith("ext:"):
            place = self.overlay.place(catalog_id, destination_id) if self.overlay else None
            return place is not None and external_is_accommodation(place.name, place.category)
        rows = self._db.query(self._path, "SELECT * FROM read_parquet(?) WHERE poi_id = ? LIMIT 2", catalog_id)
        return len(rows) == 1 and is_accommodation({key: (None if value != value else value) for key, value in rows[0].items()})

    def lookup(self, catalog_id: str, *, destination_id: str | None = None) -> AcceptedCatalogPOI:
        if catalog_id.startswith("ext:"):
            try:
                place = self.overlay.place(catalog_id, destination_id) if self.overlay else None
                if place is None or place.catalog_id != catalog_id:
                    raise SelectionError(404, "catalog_poi_not_found", "No verified external attraction for this destination.")
                return AcceptedCatalogPOI(
                    catalog_id, place.name, place.latitude, place.longitude,
                    ProviderKey("tm:external:wikidata", place.wikidata_id), self._digest(self._stamp()), {
                        "source_type": "verified_external", "category": place.category, "country_code": place.country_code,
                        "verified_url": "https://www.wikidata.org/wiki/" + place.wikidata_id,
                    },
                )
            except (OSError, sqlite3.Error, ValueError):
                raise DatasetUnavailable from None
        try:
            stamp = self._stamp()
            rows = self._db.query(self._path, """
                SELECT name, latitude, longitude, source_type, osm_source_id, wv_source_id,
                       article_id, article_title, matching_method, resolution_status
                FROM read_parquet(?) WHERE poi_id = ? LIMIT 2
            """, catalog_id)
            if not rows:
                raise SelectionError(404, "catalog_poi_not_found", "POI not found in the local catalog.")
            if len(rows) != 1:
                raise _key_conflict()
            record = rows[0]
            name = (record["name"] or "").strip()
            latitude, longitude = record["latitude"], record["longitude"]
            if (not name or len(name.encode("utf-8")) > 1024 or latitude is None or longitude is None
                or not math.isfinite(latitude) or not math.isfinite(longitude)
                or not -90 <= latitude <= 90 or not -180 <= longitude <= 180 or (latitude, longitude) == (0, 0)):
                raise _unreliable()
            digest = self._digest(stamp)
            key = self._provider(record, catalog_id, digest)
            if self._stamp() != stamp:
                raise DatasetUnavailable
        except OSError:
            raise DatasetUnavailable from None

        provenance = {field: record[field] for field in (
            "source_type", "osm_source_id", "article_id", "article_title", "matching_method", "resolution_status",
        )}
        if record["source_type"] == "matched":
            provenance["unaccepted_wikivoyage_hint"] = record["wv_source_id"]
        else:
            provenance["wv_source_id"] = record["wv_source_id"]
        return AcceptedCatalogPOI(catalog_id, name, latitude, longitude, key, digest, provenance)
