"""Opt-in persistence and approval with a deterministic discovery provider."""

import asyncio
import os
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr

from backend.catalog_identity import ProviderKey
from backend.config import Settings
from backend.discovery_store import DiscoveryOverlay
from backend.main import create_app
from backend.planning.operational_data import Admission, OpeningHours, WeeklyInterval
from backend.poi_registry import canonical_anchor
from test_attraction_intelligence import FixtureIntelligence, fact
from test_discovery import FixtureProvider, pair
from test_local_supabase_itinerary import literal, local_admin  # noqa: F401
from test_local_supabase_trips import cleanup_user, create_user, local_status, status_is

pytestmark = pytest.mark.skipif(
    os.environ.get("TRAVELMIND_RUN_SUPABASE_INTEGRATION") != "1",
    reason="Requires explicit local Supabase integration mode.",
)


def test_offline_discovery_selection_rating_and_approval_on_local_supabase(local_admin, tmp_path):
    origin, publishable, secret, _ = local_status()
    settings = Settings(supabase_url=origin, supabase_publishable_key=SecretStr(publishable),
                        supabase_server_secret=SecretStr(secret), poi_registry_path=tmp_path / "registry.duckdb")
    marker = uuid4().hex
    reference = f"Q{900_000_000_000 + int(marker[:8], 16)}"
    poi_id = f"ext:wd:{reference}"
    anchor = canonical_anchor(ProviderKey("tm:external:wikidata", reference))
    title = f"TM2A {marker} external overlay"
    name = f"Synthetic Garden {marker}"
    provider = FixtureProvider([pair(reference, name, 48.86)])
    intelligence = FixtureIntelligence([
        fact("opening_hours", OpeningHours(timezone="Europe/Paris", closed_weekdays={2},
                                          weekly=(WeeklyInterval(weekday=6, start=660, end=900),))),
        fact("price", Admission(status="free")),
    ])
    admin = {"apikey": secret}
    users = []
    trip = None
    assert local_admin(f"SELECT count(*) FROM public.poi_catalog WHERE id={literal(anchor)};") == "0"

    async def check():
        nonlocal trip
        app = create_app(settings, discovery_provider=provider, intelligence_provider=intelligence)
        owner, other = users
        auth = owner.bearer()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as api:
            response = await api.post("/trips", headers=auth, json={
                "title": title, "destination_geonameid": "2988507", "start_date": "2027-05-08", "end_date": "2027-05-11",
            })
            status_is(response, 201, "Create verified destination")
            trip = response.json()["id"]
            base = f"/trips/{trip}"
            response = await api.post(base + "/discovery", headers=other.bearer())
            status_is(response, 404, "Reject foreign discovery")
            assert not provider.calls
            response = await api.post(base + "/discovery", headers=auth)
            status_is(response, 200, "Run fixture discovery")
            assert response.json() == {"status": "available", "validated_count": 1}
            response = await api.get(base + "/discovery", headers=auth)
            assert response.json()["offers"][0]["catalog_id"] == poi_id
            assert len(provider.calls) == 1
            details_path = base + "/attraction-intelligence"
            detail_params = {"poi_id": poi_id}
            status_is(await api.post(details_path, params=detail_params, headers=other.bearer()),
                      404, "Reject foreign operational refresh")
            assert not intelligence.calls
            details = await api.get(details_path, params=detail_params, headers=auth)
            status_is(details, 200, "Read external attraction details without a provider attempt")
            assert details.json()["fields"]["opening_hours"]["status"] == "unknown"
            assert not intelligence.calls

            draft = await api.post(base + "/itinerary/draft", headers=auth, json={"trip_date": "2027-05-08"})
            status_is(draft, 200, "Initialize draft")
            selection = await api.post(base + "/itinerary/selections", headers=auth, json={
                "poi_id": poi_id, **{key: draft.json()[key] for key in ("day_id", "version_id")},
            })
            status_is(selection, 200, "Promote verified external attraction and save draft")
            assert selection.json()["poi_id"] == str(anchor)
            profile = await api.get("/memory", headers=auth)
            status_is(profile, 200, "Read rating revision")
            feedback = await api.put(base + "/memory/feedback", headers=auth, json={
                "poi_id": poi_id, "rating": 5, "revision": profile.json()["revision"],
            })
            status_is(feedback, 200, "Rate the verified external attraction")
            assert feedback.json()["feedback"][0]["catalog_id"] == poi_id
            closed = await api.post(base + "/planning/proposals", headers=auth, json={
                "geonameid": "2988507", "days": [{"date": "2027-05-11", "start": "09:00", "end": "17:00"}],
                "mode": "selected_visits", "candidate_limit": 1, "mandatory_poi_ids": [poi_id],
            })
            status_is(closed, 200, "Check only-day closure on the required external attraction")
            assert closed.json()["proposal"]["outcome"] == "infeasible"
            assert not closed.json()["approvable"] and len(intelligence.calls) == 1
            details = await api.post(details_path, params=detail_params, headers=auth)
            status_is(details, 200, "Reuse the opening-hours enrichment in Manual Planning")
            assert details.json()["fields"]["price"]["status"] == "verified"
            assert len(intelligence.calls) == 1

        reopened = create_app(settings)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=reopened), base_url="http://test") as api:
            layout = await api.get(base + "/itinerary/draft", headers=auth)
            status_is(layout, 200, "Reopen the draft and its catalog reference with a fresh app")
            assert layout.json()["items"][0]["catalog_id"] == poi_id
            proposal = await api.post(base + "/planning/proposals", headers=auth, json={
                "geonameid": "2988507", "days": [{"date": "2027-05-08", "start": "09:00", "end": "17:00"}],
                "mode": "selected_visits", "candidate_limit": 1, "mandatory_poi_ids": [poi_id],
            })
            status_is(proposal, 200, "Generate an independently validated external itinerary")
            result = proposal.json()
            assert result["approvable"] and result["proposal"]["mandatory_satisfied"] == [poi_id]
            visit = result["proposal"]["schedules"][0]["visits"][0]
            assert visit["opening_status"] == "verified"
            assert 660 <= visit["visit"]["start"] < visit["visit"]["end"] <= 900
            approval = base + "/planning/proposals/" + result["proposal"]["proposal_id"] + "/approve"
            body = {"input_sha256": result["proposal"]["input_sha256"], "idempotency_key": str(uuid4()),
                    "acknowledge_assumptions": result["acknowledgment_required"]}
            saved = await api.post(approval, headers=auth, json=body)
            status_is(saved, 200, "Approve the external visit")
            version = saved.json()["version"]
            assert version["is_current"] and version["items"][0]["poi_id"] == str(anchor)
            replay = await api.post(approval, headers=auth, json=body)
            status_is(replay, 200, "Replay identical approval")
            assert replay.json()["replayed"] and replay.json()["version"]["id"] == version["id"]
            new_hours = fact("opening_hours", OpeningHours(timezone="Europe/Paris", closed_weekdays={6}))
            DiscoveryOverlay(settings.poi_registry_path.with_suffix(".discovery.sqlite3")).store_operational([
                (str(anchor), new_hours.field, new_hours.source_url, int(new_hours.retrieved_at.timestamp()),
                 new_hours.model_dump_json()),
            ])
            latest = await api.get(details_path, params=detail_params, headers=auth)
            status_is(latest, 200, "Refresh the visitor information independently of the saved schedule")
            assert latest.json()["fields"]["opening_hours"]["sources"][0]["values"][0]["value"]["closed_weekdays"] == [6]
            reread = await api.get(base + f"/itinerary/versions/{version['id']}", headers=auth)
            status_is(reread, 200, "Reopen the approved version after visitor data changed")
            assert reread.json() == version
            status_is(await api.get(base + f"/itinerary/versions/{version['id']}", headers=other.bearer()),
                      404, "Protect the saved external itinerary")

    with httpx.Client(base_url=origin, headers={"apikey": publishable}, timeout=8, trust_env=False) as upstream:
        try:
            for number in (1, 2):
                create_user(upstream, admin, users, marker, number)
            asyncio.run(check())
        finally:
            if trip is not None:
                local_admin(f"""BEGIN;
                  DO $guard$ BEGIN
                    IF NOT EXISTS (SELECT 1 FROM public.trips WHERE id={literal(trip)}
                            AND user_id={literal(users[0].id)} AND title={literal(title)})
                       OR EXISTS (SELECT 1 FROM public.itinerary_items WHERE
                           (trip_id={literal(trip)} AND poi_id<>{literal(anchor)})
                           OR (trip_id<>{literal(trip)} AND poi_id={literal(anchor)}))
                       OR EXISTS (SELECT 1 FROM public.poi_catalog
                           WHERE id={literal(anchor)} AND name<>{literal(name)})
                       OR EXISTS (SELECT 1 FROM public.poi_sources WHERE poi_id={literal(anchor)}
                           AND (source_name<>'tm:external:wikidata' OR source_record_id<>{literal(reference)}))
                    THEN RAISE EXCEPTION 'Unexpected hybrid fixture dependencies'; END IF;
                  END $guard$;
                  UPDATE public.itinerary_versions SET status='draft', activated_at=NULL WHERE trip_id={literal(trip)};
                  DELETE FROM public.itinerary_items WHERE trip_id={literal(trip)} AND poi_id={literal(anchor)};
                  DELETE FROM public.trips WHERE id={literal(trip)} AND user_id={literal(users[0].id)}
                    AND title={literal(title)};
                  DELETE FROM public.poi_catalog WHERE id={literal(anchor)} AND name={literal(name)};
                  COMMIT;""")
            for user in users:
                cleanup_user(upstream, admin, user, marker)
