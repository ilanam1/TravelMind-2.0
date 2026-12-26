"""Opt-in HTTP tests against the existing local Supabase development stack."""

import base64
import hmac
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest

from backend.supabase import local_supabase_origin

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(
    os.environ.get("TRAVELMIND_RUN_SUPABASE_INTEGRATION") != "1",
    reason="Set TRAVELMIND_RUN_SUPABASE_INTEGRATION=1 to use the existing local Supabase stack.",
)


def status_is(response, expected, operation):
    if response.status_code != expected:
        pytest.fail(f"{operation}: expected HTTP {expected}, got {response.status_code}", pytrace=False)


def local_status():
    bundled = ROOT / "node_modules/@supabase/cli-windows-x64/bin/supabase.exe"
    executable = str(bundled) if bundled.is_file() else shutil.which("supabase")
    if not executable:
        pytest.fail("The existing Supabase CLI is required for the local integration test.", pytrace=False)
    result = subprocess.run(
        [executable, "status", "--output-format", "json", "--agent", "yes", "--log-level", "error"],
        cwd=ROOT, env={**os.environ, "DO_NOT_TRACK": "1"}, capture_output=True, timeout=25,
    )
    if result.returncode:
        pytest.fail("Local Supabase CLI status failed. No credentials were displayed.", pytrace=False)
    try:
        status = json.loads(result.stdout)
        origin = local_supabase_origin(status["API_URL"])
        if origin != "http://127.0.0.1:54321":
            raise ValueError("unexpected local gateway")
        publishable, secret = status["PUBLISHABLE_KEY"], status["SECRET_KEY"]
        if not publishable.startswith("sb_publishable_") or not secret.startswith("sb_secret_"):
            raise ValueError("unexpected credential type")
    except (ValueError, KeyError, TypeError, AttributeError):
        pytest.fail("Unable to verify the expected local gateway and credential types", pytrace=False)
    return origin, publishable, secret, status.get("JWT_SECRET")


@dataclass
class UserFixture:
    id: str
    email: str
    token: str | None = field(default=None, repr=False)
    password: str | None = field(default=None, repr=False)

    def bearer(self):
        return {"Authorization": f"Bearer {self.token}"}


@dataclass
class LiveAPI:
    backend: httpx.Client
    supabase: httpx.Client
    users: list[UserFixture]
    marker: str
    jwt_secret: str | None = field(repr=False)
    server_secret: str = field(repr=False)


def create_user(client, admin, users, marker, number):
    email = f"tm2a-{marker}-{number}@example.test"
    password = secrets.token_urlsafe(24) + "Aa1!"
    response = client.post("/auth/v1/admin/users", headers=admin, json={
        "email": email, "password": password, "email_confirm": True,
        "user_metadata": {"full_name": f"Milestone 2A User {number}", "tm2a_fixture": marker},
    })
    status_is(response, 200, "Create synthetic Auth account")
    user = UserFixture(str(UUID(response.json()["id"])), email, password=password)
    users.append(user)
    response = client.post("/auth/v1/token", params={"grant_type": "password"}, json={"email": email, "password": password})
    status_is(response, 200, "Sign in synthetic Auth account")
    payload = response.json()
    if payload.get("user", {}).get("id") != user.id or not isinstance(payload.get("access_token"), str):
        pytest.fail("Supabase Auth did not return the expected synthetic session", pytrace=False)
    user.token = payload["access_token"]


def cleanup_user(client, admin, user, marker):
    if user.token:
        route = "/rest/v1/trips"
        filters = {"select": "id,title", "user_id": f"eq.{user.id}"}
        response = client.get(route, headers=user.bearer(), params=filters)
        status_is(response, 200, "Find exact synthetic trip fixtures")
        for trip in response.json():
            if not trip["title"].startswith(f"TM2A {marker} "):
                pytest.fail("Cleanup withheld because the synthetic account has an unrelated trip", pytrace=False)
            trip_id = str(UUID(trip["id"]))
            # Refuse cascading deletion if a fixture gained a related row this test did not create.
            for child in ("trip_destinations", "trip_days", "itinerary_versions", "itinerary_items",
                          "visit_records", "chat_threads", "chat_messages", "change_proposals"):
                related = client.get(f"/rest/v1/{child}", headers=user.bearer(), params={
                    "select": "id", "trip_id": f"eq.{trip_id}", "limit": 1,
                })
                status_is(related, 200, "Verify synthetic trip has no dependent rows")
                if related.json():
                    pytest.fail("Cleanup withheld because the synthetic trip has unexpected dependencies", pytrace=False)
            result = client.delete(route, headers=user.bearer(), params={
                "id": f"eq.{trip_id}", "user_id": f"eq.{user.id}", "title": f"eq.{trip['title']}",
            })
            status_is(result, 204, "Delete exact synthetic trip fixture")
        remaining = client.get(route, params=filters, headers=user.bearer())
        status_is(remaining, 200, "Confirm synthetic trips were removed")
        if remaining.json():
            pytest.fail("Unexpected trips remain for the synthetic account", pytrace=False)

    route = f"/auth/v1/admin/users/{user.id}"
    response = client.get(route, headers=admin)
    status_is(response, 200, "Verify synthetic Auth account before deletion")
    identity = response.json()
    if (identity.get("id") != user.id or identity.get("email") != user.email
        or identity.get("user_metadata", {}).get("tm2a_fixture") != marker):
        pytest.fail("Cleanup withheld because the Auth fixture identity does not match", pytrace=False)
    status_is(client.delete(route, headers=admin), 200, "Delete synthetic Auth account")
    status_is(client.get(route, headers=admin), 404, "Confirm synthetic Auth account was removed")


@pytest.fixture(scope="module")
def live_backend_env():
    return {}


@pytest.fixture(scope="module")
def live(live_backend_env):
    origin, publishable, secret, jwt_secret = local_status()
    admin = {"apikey": secret}
    users = []
    marker = uuid4().hex
    with httpx.Client(base_url=origin, headers={"apikey": publishable}, timeout=6, trust_env=False) as upstream:
        status_is(upstream.get("/auth/v1/health"), 200, "Local Auth health")
        try:
            for number in (1, 2):
                create_user(upstream, admin, users, marker, number)
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
                port = probe.getsockname()[1]
            environment = {
                **os.environ, **live_backend_env, "TRAVELMIND_SUPABASE_URL": origin,
                "TRAVELMIND_SUPABASE_PUBLISHABLE_KEY": publishable, "TRAVELMIND_SUPABASE_SECRET_KEY": secret,
            }
            backend = subprocess.Popen(
                [sys.executable, "-m", "uvicorn", "backend.main:app", "--host", "127.0.0.1", "--port", str(port), "--no-access-log"],
                cwd=ROOT, env=environment, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            try:
                with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=8, trust_env=False) as api:
                    for _ in range(50):
                        if backend.poll() is not None:
                            pytest.fail("Temporary loopback FastAPI server exited before testing", pytrace=False)
                        try:
                            status_is(api.get("/auth/me"), 401, "Protected route readiness check")
                            break
                        except httpx.ConnectError:
                            time.sleep(0.1)
                    else:
                        pytest.fail("Temporary loopback FastAPI server did not become ready", pytrace=False)
                    yield LiveAPI(api, upstream, users, marker, jwt_secret, secret)
            finally:
                if backend.poll() is None:
                    backend.terminate()
                    try:
                        backend.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        backend.kill()
                        backend.wait(timeout=5)
        finally:
            cleanup_errors = []
            for user in reversed(users):
                try:
                    cleanup_user(upstream, admin, user, marker)
                except (Exception, pytest.fail.Exception):
                    cleanup_errors.append(user.id)
            if cleanup_errors:
                pytest.fail(f"Synthetic cleanup needs review for test marker {marker}", pytrace=False)


def test_live_auth_rejects_missing_and_tampered_tokens_and_returns_profiles(live):
    status_is(live.backend.get("/auth/me"), 401, "Missing token")
    status_is(live.backend.get("/auth/me", headers={"Authorization": "Bearer invalid"}), 401, "Malformed token")
    owner = live.users[0]
    head, payload, signature = owner.token.split(".")
    replacement = "A" if signature[0] != "A" else "B"
    tampered = f"{head}.{payload}.{replacement}{signature[1:]}"
    status_is(live.backend.get("/auth/me", headers={"Authorization": f"Bearer {tampered}"}), 401, "Tampered signature")

    for number, user in enumerate(live.users, start=1):
        response = live.backend.get("/auth/me", headers=user.bearer())
        status_is(response, 200, "Verify user and read profile")
        assert response.json() == {
            "id": user.id, "email": user.email,
            "display_name": f"Milestone 2A User {number}", "preferred_language": "en",
        }


def test_live_destination_creation_reads_rls_and_atomic_failure(live):
    owner, other = live.users
    path = "/trips"
    rpc = "/rest/v1/rpc/create_trip_with_destination"
    created = []
    title = f"TM2A {live.marker} destination"
    payload = {
        "p_user_id": owner.id, "p_title": title, "p_start_date": None, "p_end_date": None,
        "p_travelers_count": 1, "p_geonameid": "2988507", "p_name": "Paris", "p_country_code": "FR",
        "p_admin1_code": "11", "p_admin2_code": "75", "p_latitude": 48.85341, "p_longitude": 2.3488,
        "p_timezone": "Europe/Paris",
    }
    denied = live.supabase.post(rpc, json=payload, headers=owner.bearer())
    status_is(denied, 403, "Authenticated role cannot execute privileged destination RPC")
    invalid = live.supabase.post(rpc, json={**payload, "p_latitude": 999},
                                 headers={"apikey": live.server_secret})
    status_is(invalid, 400, "Destination constraint rolls back trip creation")
    result = live.backend.get(path, headers=owner.bearer())
    status_is(result, 200, "Read own trip list after rollback")
    assert all(row["title"] != title for row in result.json()["results"])
    try:
        for identifier, country in (("2988507", "FR"), ("4717560", "US")):
            response = live.backend.post(path, headers=owner.bearer(), json={
                "title": f"{title} {country}", "destination_geonameid": identifier,
            })
            status_is(response, 201, f"Create destination-aware {country} trip")
            trip = response.json()
            created.append(trip)
            destination = trip["destination"]
            assert (destination["geonameid"], destination["country_code"], destination["name"]) == (
                identifier, country, "Paris",
            )
            resource = f"{path}/{trip['id']}"
            status_is(live.backend.get(resource, headers=other.bearer()), 404, "Foreign destination trip denied")
            detail = live.backend.get(resource, headers=owner.bearer())
            status_is(detail, 200, "Read owned destination via PostgREST embedding")
            assert detail.json() == trip
            direct = live.supabase.get("/rest/v1/trip_destinations", headers=other.bearer(), params={
                "trip_id": f"eq.{trip['id']}", "select": "geonameid",
            })
            status_is(direct, 200, "RLS destination read")
            assert direct.json() == []
        listed = live.backend.get(path, headers=owner.bearer())
        status_is(listed, 200, "List both Paris destinations")
        assert all(trip in listed.json()["results"] for trip in created)
    finally:
        for trip in created:
            status_is(live.supabase.delete("/rest/v1/trips", headers=owner.bearer(), params={
                "id": f"eq.{trip['id']}", "user_id": f"eq.{owner.id}", "title": f"eq.{trip['title']}",
            }), 204, "Clean up exact synthetic destination trip")


def test_live_auth_rejects_expired_locally_signed_access_token(live):
    if not live.jwt_secret:
        pytest.skip("The local CLI did not provide a test signing secret for the expired-token fixture.")
    payload = live.users[0].token.split(".")[1]
    claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    claims.update(iat=int(time.time()) - 3600, exp=int(time.time()) - 1800)

    def encode(value):
        return base64.urlsafe_b64encode(value).rstrip(b"=").decode()

    header = encode(b'{"alg":"HS256","typ":"JWT"}')
    unsigned = f"{header}.{encode(json.dumps(claims).encode())}"
    signature = encode(hmac.digest(live.jwt_secret.encode(), unsigned.encode(), "sha256"))
    expired = {"Authorization": f"Bearer {unsigned}.{signature}"}
    auth = live.supabase.get("/auth/v1/user", headers=expired)
    if auth.status_code not in (401, 403) or "expir" not in str(auth.json().get("msg", "")).lower():
        pytest.fail("Local Auth did not identify the signed token as expired", pytrace=False)
    invalid = live.backend.get("/auth/me", headers=expired)
    status_is(invalid, 401, "Expired token rejected by protected FastAPI route")
    assert invalid.json()["error"]["code"] == "invalid_token"


def test_live_trips_creation_listing_detail_and_cross_user_denial(live):
    owner, other = live.users
    owner_title, other_title = f"TM2A {live.marker} Owner", f"TM2A {live.marker} Other"
    forged = live.backend.post("/trips", headers=owner.bearer(), json={"title": owner_title, "user_id": other.id})
    status_is(forged, 422, "Reject client-supplied ownership")
    assert forged.json()["error"]["code"] == "invalid_request"

    created = live.backend.post("/trips", headers=owner.bearer(), json={"title": owner_title})
    status_is(created, 201, "Create a draft for the verified owner")
    own = created.json()
    assert own["user_id"] == owner.id and own["title"] == owner_title
    assert own["status"] == "draft" and own["travelers_count"] == 1
    assert own["start_date"] is None and own["end_date"] is None

    created = live.backend.post("/trips", headers=other.bearer(), json={
        "title": other_title, "start_date": "2026-12-10", "end_date": "2026-12-12", "travelers_count": 3,
    })
    status_is(created, 201, "Create a separate dated trip")
    separate = created.json()
    assert separate["user_id"] == other.id and separate["travelers_count"] == 3
    assert separate["start_date"] == "2026-12-10" and separate["end_date"] == "2026-12-12"

    for user, expected in ((owner, own), (other, separate)):
        listing = live.backend.get("/trips", headers=user.bearer())
        status_is(listing, 200, "List own trips")
        assert listing.json() == {"results": [expected]}
        detail = live.backend.get(f"/trips/{expected['id']}", headers=user.bearer())
        status_is(detail, 200, "Get own trip")
        assert detail.json() == expected
        for child in ("trip_destinations", "trip_days", "itinerary_versions"):
            rows = live.supabase.get(f"/rest/v1/{child}", headers=user.bearer(), params={"trip_id": f"eq.{expected['id']}"})
            status_is(rows, 200, "Verify trip creation did not manufacture dependent rows")
            assert rows.json() == []

    hidden = live.backend.get(f"/trips/{own['id']}", headers=other.bearer())
    missing = live.backend.get(f"/trips/{uuid4()}", headers=other.bearer())
    status_is(hidden, 404, "Hide the other user's trip")
    status_is(missing, 404, "Return the same result for a missing trip")
    assert hidden.json() == missing.json()
    denied_change = live.supabase.patch("/rest/v1/trips", params={"id": f"eq.{own['id']}"},
                                      headers={**other.bearer(), "Prefer": "return=representation"}, json={"title": "Unauthorized"})
    status_is(denied_change, 200, "Check cross-user RLS on an attempted direct update")
    assert denied_change.json() == []
    detail = live.backend.get(f"/trips/{own['id']}", headers=owner.bearer())
    status_is(detail, 200, "Confirm denied update left the owner's trip intact")
    assert detail.json() == own
