import asyncio
import base64
import json

import httpx
import pytest
from pydantic import SecretStr

from backend.config import Settings
from backend.main import create_app


def fake_jwt(role="authenticated"):
    claims = base64.urlsafe_b64encode(json.dumps({"role": role}).encode()).decode().rstrip("=")
    return f"header.{claims}.signature"


def call(path, upstream, *, payload=None, bearer=None):
    async def send():
        app = create_app(Settings(
            supabase_publishable_key=SecretStr("sb_publishable_mock_for_tests"),
            supabase_server_secret=SecretStr("unused_mock_secret"),
        ), supabase_transport=httpx.MockTransport(upstream))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            return await client.post(path, json=payload, headers={"Authorization": f"Bearer {bearer}"} if bearer else {})
    return asyncio.run(send())


@pytest.mark.parametrize(("route", "upstream_path", "grant", "body"), [
    ("signup", "/auth/v1/signup", None, {"email": "person@example.test", "password": "Fixture password"}),
    ("login", "/auth/v1/token", "password", {"email": "person@example.test", "password": "Fixture password"}),
    ("refresh", "/auth/v1/token", "refresh_token", {"refresh_token": "fixture-refresh"}),
])
def test_public_auth_uses_publishable_key_only(route, upstream_path, grant, body):
    session = {"access_token": fake_jwt(), "refresh_token": "rotated-token", "expires_in": 3600}

    def upstream(request):
        assert request.url.path == upstream_path
        assert request.url.params.get("grant_type") == grant
        assert request.headers["apikey"] == "sb_publishable_mock_for_tests"
        assert "authorization" not in request.headers
        assert json.loads(request.content) == body
        return httpx.Response(200, json={**session, "user": {"metadata": "private"}})

    result = call(f"/auth/{route}", upstream, payload=body)
    assert result.status_code == 200
    assert result.headers["cache-control"] == "no-store"
    expected = {"session": session, "confirmation_required": False} if route == "signup" else session
    assert result.json() == expected


def test_signup_confirmation_and_weak_password():
    body = {"email": "person@example.test", "password": "Fixture password"}
    result = call("/auth/signup", lambda _: httpx.Response(200, json={"id": "test-account"}), payload=body)
    assert result.json() == {"session": None, "confirmation_required": True}
    result = call("/auth/signup", lambda _: pytest.fail("Weak input reached Auth"),
                  payload={**body, "password": "short"})
    assert result.status_code == 422
    assert result.json()["error"]["code"] == "weak_password"


@pytest.mark.parametrize(("upstream_status", "expected"), [(400, 401), (429, 503), (500, 503), (302, 502)])
def test_public_auth_hides_upstream_error_detail(upstream_status, expected):
    result = call("/auth/login", lambda _: httpx.Response(upstream_status, text="private upstream details"),
                  payload={"email": "person@example.test", "password": "Fixture password"})
    assert result.status_code == expected
    assert "private upstream" not in result.text
    assert "Fixture password" not in result.text


def test_logout_has_only_caller_bearer_and_local_scope():
    token = fake_jwt()

    def upstream(request):
        assert request.url.path == "/auth/v1/logout" and request.url.params["scope"] == "local"
        assert request.headers["authorization"] == f"Bearer {token}"
        assert request.headers["apikey"] == "sb_publishable_mock_for_tests"
        return httpx.Response(204)

    assert call("/auth/logout", upstream, bearer=token).status_code == 204
    for bearer in (None, fake_jwt("service_role")):
        assert call("/auth/logout", lambda _: pytest.fail("Unexpected upstream call"), bearer=bearer).status_code == 401
