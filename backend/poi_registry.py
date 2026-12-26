import json
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from uuid import UUID, uuid5

import duckdb

from .catalog_identity import AcceptedCatalogPOI, ProviderKey, SelectionError

# A stable TravelMind-owned namespace. Changing it would fork assigned identities.
REGISTRY_UUID_NAMESPACE = UUID("0cf342a7-2e09-4f08-a424-d75a406b8147")

def canonical_anchor(key: ProviderKey) -> UUID:
    """Compute the reserved identity without opening or writing the registry."""
    return uuid5(REGISTRY_UUID_NAMESPACE, f"{key.namespace}\x00{key.record_id}")


REGISTRY_SCHEMA = """
    CREATE TABLE IF NOT EXISTS accepted_poi_identity_v1 (
        source_name VARCHAR NOT NULL,
        source_record_id VARCHAR NOT NULL,
        canonical_poi_id UUID UNIQUE NOT NULL,
        first_catalog_id VARCHAR NOT NULL,
        first_snapshot_sha256 VARCHAR NOT NULL,
        first_provenance JSON NOT NULL,
        last_effective_poi_id UUID,
        accepted_at TIMESTAMPTZ NOT NULL DEFAULT current_timestamp,
        last_promoted_at TIMESTAMPTZ,
        PRIMARY KEY (source_name, source_record_id)
    )
"""


@dataclass(frozen=True)
class RegistryIdentity:
    canonical_id: UUID
    last_effective_id: UUID | None


class POIIdentityRegistry:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = Lock()

    def catalog_ids(self, effective_ids: set[UUID]) -> dict[UUID, str]:
        """Map saved item identities to unambiguous public catalog references."""
        if not effective_ids or not self.path.is_file():
            return {}
        try:
            with self._lock, duckdb.connect(str(self.path), read_only=True, config={
                "autoload_known_extensions": "false", "autoinstall_known_extensions": "false",
            }) as db:
                return dict(db.execute("""
                    SELECT last_effective_poi_id, min(first_catalog_id)
                    FROM accepted_poi_identity_v1
                    WHERE list_contains(?::UUID[], last_effective_poi_id)
                    GROUP BY last_effective_poi_id
                    HAVING count(DISTINCT first_catalog_id) = 1
                """, [list(effective_ids)]).fetchall())
        except (OSError, duckdb.Error):
            return {}

    def effective_id(self, anchor: UUID) -> UUID | None:
        if not self.path.is_file():
            return None
        try:
            with self._lock, duckdb.connect(str(self.path), read_only=True, config={
                "autoload_known_extensions": "false", "autoinstall_known_extensions": "false",
            }) as db:
                row = db.execute("""SELECT last_effective_poi_id FROM accepted_poi_identity_v1
                                 WHERE canonical_poi_id = ?""", [anchor]).fetchone()
                return row[0] if row else None
        except (OSError, duckdb.Error):
            return None

    @contextmanager
    def _connection(self) -> Iterator[duckdb.DuckDBPyConnection]:
        if self.path.suffix.lower() != ".duckdb":
            raise SelectionError(503, "poi_registry_unavailable", "The POI registry requires a local .duckdb file.")
        try:
            # DuckDB keeps another writer process out. Serialize concurrent requests in this process.
            with self._lock:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with duckdb.connect(str(self.path), config={
                    "threads": "1", "autoload_known_extensions": "false", "autoinstall_known_extensions": "false",
                }) as connection:
                    connection.execute(REGISTRY_SCHEMA)
                    yield connection
        except duckdb.ConstraintException:
            raise SelectionError(409, "poi_source_conflict", "The provider identity requires reconciliation.") from None
        except (OSError, duckdb.Error):
            raise SelectionError(503, "poi_registry_unavailable", "The local POI identity registry is unavailable.") from None

    def reserve(self, poi: AcceptedCatalogPOI) -> RegistryIdentity:
        key = (poi.key.namespace, poi.key.record_id)
        with self._connection() as db:
            db.begin()
            entry = db.execute("""
                SELECT canonical_poi_id, last_effective_poi_id, first_catalog_id, first_snapshot_sha256
                FROM accepted_poi_identity_v1 WHERE source_name = ? AND source_record_id = ?
            """, key).fetchone()
            if entry is not None:
                canonical_id, last_effective_id, first_catalog_id, first_snapshot = entry
                if first_snapshot == poi.snapshot_sha256 and first_catalog_id != poi.catalog_id:
                    raise SelectionError(409, "poi_source_conflict", "The provider identity requires reconciliation.")
                db.commit()
                return RegistryIdentity(canonical_id, last_effective_id)

            canonical_id = canonical_anchor(poi.key)
            db.execute("""
                INSERT INTO accepted_poi_identity_v1 (
                    source_name, source_record_id, canonical_poi_id, first_catalog_id, first_snapshot_sha256, first_provenance
                ) VALUES (?, ?, ?, ?, ?, ?)
            """, (*key, canonical_id, poi.catalog_id, poi.snapshot_sha256, json.dumps(poi.provenance)))
            db.commit()
            return RegistryIdentity(canonical_id, None)

    def record_promotion(self, key: ProviderKey, canonical_id: UUID, effective_id: UUID, *, replay: bool = False) -> None:
        with self._connection() as db:
            if replay:
                entry = db.execute("""
                    SELECT last_effective_poi_id FROM accepted_poi_identity_v1
                    WHERE source_name = ? AND source_record_id = ? AND canonical_poi_id = ?
                """, (key.namespace, key.record_id, canonical_id)).fetchone()
                if entry and entry[0] is not None:
                    return
            updated = db.execute("""
                UPDATE accepted_poi_identity_v1
                SET last_effective_poi_id = ?, last_promoted_at = current_timestamp
                WHERE source_name = ? AND source_record_id = ? AND canonical_poi_id = ?
                RETURNING canonical_poi_id
            """, (effective_id, key.namespace, key.record_id, canonical_id)).fetchone()
            if updated is None:
                raise SelectionError(503, "poi_registry_unavailable", "The POI identity reservation is missing.")
