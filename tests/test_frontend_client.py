import httpx
import pytest

from frontend.api import APIClient, APIError
from frontend.session import Session, SessionManager


@pytest.mark.parametrize("address", [
    "https://example.test:443", "http://127.0.0.1@host.test:80", "http://127.0.0.1:8000/path",
    "file://127.0.0.1:8000", "http://127.0.0.1",
])
def test_client_rejects_non_local_or_invalid_origin(address):
    with pytest.raises(APIError, match="loopback"):
        APIClient(address)


def test_bearer_never_follows_redirects_and_paths_are_relative():
    def upstream(request):
        assert request.url.host == "127.0.0.1"
        assert request.headers["authorization"] == "Bearer test"
        return httpx.Response(307, headers={"Location": "https://example.test"})

    client = APIClient(transport=httpx.MockTransport(upstream))
    with pytest.raises(APIError) as error:
        client.request("GET", "/trips", token="test")
    assert error.value.status == 307
    for path in ("https://example.test", "//example.test", "/\\example.test"):
        with pytest.raises(ValueError):
            client.request("GET", path, token="test")


@pytest.mark.parametrize("status", [401, 403, 404, 409, 422, 502, 503])
def test_client_sanitizes_api_errors(status):
    client = APIClient(transport=httpx.MockTransport(
        lambda _: httpx.Response(status, json={"error": {"message": "private fixture"}}),
    ))
    with pytest.raises(APIError) as error:
        client.request("GET", "/trips")
    assert error.value.status == status
    assert "private fixture" not in str(error.value)


def test_expired_session_refreshes_then_clears_private_state_after_rejection():
    calls = []

    def upstream(request):
        calls.append(request.url.path)
        if request.url.path == "/auth/refresh":
            return httpx.Response(200, json={"access_token": "new", "refresh_token": "rotated", "expires_in": 3600})
        assert request.headers["authorization"] == "Bearer new"
        return httpx.Response(401)

    state = {"tm_auth": Session("old", "old-refresh", 0), "tm_trip_id": "private", "unrelated": True}
    session = SessionManager(APIClient(transport=httpx.MockTransport(upstream)), state)
    with pytest.raises(APIError, match="expired"):
        session.request("GET", "/auth/me")
    assert calls == ["/auth/refresh", "/auth/me"]
    assert state == {"tm_notice": "Your session expired. Sign in again.", "unrelated": True}


def test_expired_access_token_refreshes_once_and_retries_after_401():
    calls = []

    def upstream(request):
        calls.append(request.url.path)
        if request.url.path == "/auth/refresh":
            return httpx.Response(200, json={"access_token": "new", "refresh_token": "rotated", "expires_in": 3600})
        if request.headers["authorization"] == "Bearer old":
            return httpx.Response(401)
        assert request.headers["authorization"] == "Bearer new"
        return httpx.Response(200, json={"results": []})

    session = SessionManager(APIClient(transport=httpx.MockTransport(upstream)), {})
    session.store({"access_token": "old", "refresh_token": "original", "expires_in": 3600})
    assert session.request("GET", "/trips") == {"results": []}
    assert session.current.refresh_token == "rotated"
    assert calls == ["/trips", "/auth/refresh", "/trips"]
