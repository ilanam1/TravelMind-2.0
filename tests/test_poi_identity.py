import asyncio
import json
from dataclasses import replace
from uuid import UUID

import duckdb
import httpx
import pytest
from pydantic import SecretStr

from backend.catalog_identity import SelectionError, TrustedPOICatalog
from backend.config import Settings
from backend.db import DuckDBQueryService
from backend.poi_promotion import DraftItineraryWriter, PreparedSelection
from backend.poi_registry import POIIdentityRegistry

CATALOG_ID = "osm:Italy:node:7000"
SERVER_KEY = "sb_secret_unit_placeholder"
FIXTURE_ID = UUID("12345678-1234-4234-8234-123456789abc")
SURVIVOR = UUID("88888888-8888-4888-8888-888888888888")


def from_path(path):
    return TrustedPOICatalog(DuckDBQueryService(), path)


@pytest.mark.parametrize("kind", ["node", "way", "relation"])
def test_osm_keys_are_element_scoped_and_normalized(identity_parquet, kind):
    raw = f"Italy:{kind}:0007000"
    poi = from_path(identity_parquet("osm.parquet", [{"poi_id": f"osm:{raw}", "osm_source_id": raw}])).lookup(f"osm:{raw}")
    assert poi.key.namespace == f"tm:osm:{kind}"
    assert poi.key.record_id == "7000"
    assert poi.provenance["osm_source_id"] == raw


def test_provisional_wikivoyage_hint_is_not_accepted_as_osm_alias(identity_parquet):
    catalog = from_path(identity_parquet("matched.parquet", [{
        "source_type": "matched", "wv_source_id": "wv_00001", "article_id": "10",
        "resolution_status": "provisional_high_confidence",
    }]))
    poi = catalog.lookup(CATALOG_ID)
    assert poi.key.namespace == "tm:osm:node"
    assert poi.provenance["unaccepted_wikivoyage_hint"] == "wv_00001"


def test_wikivoyage_listing_keys_are_snapshot_scoped(identity_parquet):
    catalog_id = "wv:wv_0042010"
    record = {"poi_id": catalog_id, "source_type": "wikivoyage_only", "osm_source_id": None,
              "wv_source_id": "wv_0042010", "article_id": "52"}
    first = from_path(identity_parquet("first.parquet", [record])).lookup(catalog_id)
    second = from_path(identity_parquet("second.parquet", [{**record, "article_id": "53"}])).lookup(catalog_id)
    assert first.key.record_id == second.key.record_id == "wv_0042010"
    assert first.key.namespace == f"tm:wikivoyage:en:listing:{first.snapshot_sha256}"
    assert first.key.namespace != second.key.namespace


@pytest.mark.parametrize("rows", [
    [{}, {"poi_id": "osm:France:node:07000", "osm_source_id": "France:node:07000"}],
    [{}, {}],
])
def test_catalog_conflicts_fail_closed(identity_parquet, rows):
    with pytest.raises(SelectionError) as caught:
        from_path(identity_parquet("duplicates.parquet", rows)).lookup(CATALOG_ID)
    assert caught.value.code == "poi_source_conflict"


@pytest.mark.parametrize("row", [
    {"osm_source_id": None}, {"source_type": "unknown"}, {"latitude": None}, {"longitude": float("inf")},
    {"latitude": 0.0, "longitude": 0.0}, {"name": "  "},
])
def test_catalog_rejects_unreliable_rows(identity_parquet, row):
    with pytest.raises(SelectionError) as caught:
        from_path(identity_parquet("unreliable.parquet", [row])).lookup(CATALOG_ID)
    assert caught.value.code == "unreliable_poi_identity"


def test_registry_persists_anchor_provenance_and_redirect_across_reopens(identity_parquet, tmp_path):
    poi = from_path(identity_parquet("known.parquet", [{}])).lookup(CATALOG_ID)
    path = tmp_path / "registry.duckdb"
    registry = POIIdentityRegistry(path)
    original = registry.reserve(poi)
    registry.record_promotion(poi.key, original.canonical_id, SURVIVOR)
    reopened = POIIdentityRegistry(path).reserve(poi)
    assert reopened.canonical_id == original.canonical_id
    assert reopened.last_effective_id == SURVIVOR
    same_osm_in_new_snapshot = replace(poi, catalog_id="osm:France:node:7000", snapshot_sha256="next")
    assert POIIdentityRegistry(path).reserve(same_osm_in_new_snapshot).canonical_id == original.canonical_id
    with duckdb.connect(str(path), read_only=True) as db:
        assert db.execute("""SELECT first_catalog_id, first_snapshot_sha256, count(*) OVER ()
            FROM accepted_poi_identity_v1""").fetchone() == (poi.catalog_id, poi.snapshot_sha256, 1)
    with pytest.raises(SelectionError, match="reconciliation"):
        POIIdentityRegistry(path).reserve(replace(poi, catalog_id="other-row-in-same-snapshot"))


def prepare(identity_parquet):
    poi = from_path(identity_parquet("promotion.parquet", [{}])).lookup(CATALOG_ID)
    return PreparedSelection(FIXTURE_ID, FIXTURE_ID, FIXTURE_ID, FIXTURE_ID, poi)


def saved_item(anchor):
    return {
        "effective_poi_id": str(SURVIVOR),
        "item": {field: str(FIXTURE_ID) for field in ("id", "trip_id", "version_id", "day_id")}
        | {"poi_id": str(anchor), "position": 1, "is_locked": False, "created_at": "2026-12-01T10:00:00Z"},
    }


def test_promotion_passes_only_trusted_values_and_reconciles_redirect(identity_parquet, tmp_path):
    selection = prepare(identity_parquet)
    payloads = []
    settings = Settings(supabase_server_secret=SecretStr(SERVER_KEY))
    path = tmp_path / "registry.duckdb"

    def reply(request):
        assert request.url.path == "/rest/v1/rpc/select_draft_poi"
        assert request.headers["apikey"] == SERVER_KEY and "Authorization" not in request.headers
        payloads.append(json.loads(request.content))
        assert payloads[-1]["p_user_id"] == str(FIXTURE_ID)
        return httpx.Response(200, json=saved_item(payloads[-1]["p_poi_id"]))

    for _ in range(2):
        registry = POIIdentityRegistry(path)
        writer = DraftItineraryWriter(settings, registry, httpx.MockTransport(reply))
        item = asyncio.run(writer.select(selection))
        assert str(item.poi_id) == payloads[-1]["p_poi_id"]
        assert registry.reserve(selection.poi).last_effective_id == SURVIVOR

    assert payloads[0] == payloads[1]
    assert payloads[0]["p_poi_id"] != str(SURVIVOR)
    source = payloads[0]["p_sources"][0]
    assert source["source_name"] == "tm:osm:node" and source["source_record_id"] == "7000"
    assert source["source_metadata"]["catalog_id"] == CATALOG_ID


@pytest.mark.parametrize(("upstream", "expected"), [(409, "poi_source_conflict"), (502, "draft_write_unconfirmed")])
def test_promotion_rejection_keeps_reservation_for_same_anchor(identity_parquet, tmp_path, upstream, expected):
    selection = prepare(identity_parquet)
    registry = POIIdentityRegistry(tmp_path / "registry.duckdb")
    settings = Settings(supabase_server_secret=SecretStr(SERVER_KEY))
    anchor = registry.reserve(selection.poi).canonical_id
    transport = httpx.MockTransport(lambda _: httpx.Response(upstream, json={"code": "23505" if upstream == 409 else "unknown",
                                                                            "details": "private upstream details"}))
    with pytest.raises(SelectionError) as caught:
        asyncio.run(DraftItineraryWriter(settings, registry, transport).select(selection))
    assert caught.value.code == expected
    assert "private" not in str(caught.value)
    assert registry.reserve(selection.poi).canonical_id == anchor
    assert registry.reserve(selection.poi).last_effective_id is None
    if upstream == 502:
        def retry(request):
            assert json.loads(request.content)["p_poi_id"] == str(anchor)
            return httpx.Response(200, json=saved_item(anchor))

        restarted = POIIdentityRegistry(registry.path)
        assert asyncio.run(DraftItineraryWriter(settings, restarted, httpx.MockTransport(retry)).select(selection)).poi_id == anchor
        assert restarted.reserve(selection.poi).last_effective_id == SURVIVOR


def test_promotion_success_then_local_record_failure_is_retryable(identity_parquet, tmp_path):
    class DroppedWrite(POIIdentityRegistry):
        def record_promotion(self, key, canonical_id, effective_id):
            raise SelectionError(503, "poi_registry_unavailable", "Registry disk unavailable")

    selection = prepare(identity_parquet)
    path = tmp_path / "registry.duckdb"
    settings = Settings(supabase_server_secret=SecretStr(SERVER_KEY))
    sent = []

    def reply(request):
        sent.append(json.loads(request.content)["p_poi_id"])
        return httpx.Response(200, json=saved_item(sent[-1]))

    with pytest.raises(SelectionError) as caught:
        asyncio.run(DraftItineraryWriter(settings, DroppedWrite(path), httpx.MockTransport(reply)).select(selection))
    assert caught.value.code == "selection_recording_failed"
    assert "was saved" in str(caught.value)
    restarted = POIIdentityRegistry(path)
    assert asyncio.run(DraftItineraryWriter(settings, restarted, httpx.MockTransport(reply)).select(selection)).poi_id == UUID(sent[-1])
    assert sent[0] == sent[1]
    assert restarted.reserve(selection.poi).last_effective_id == SURVIVOR
