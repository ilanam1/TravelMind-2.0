import asyncio
import json

import httpx
import pytest

from frontend.api import APIClient, APIError
from frontend.session import SessionManager
from test_recommendation_api import GLOBAL_URL, RECOMMEND, SEARCH, TRIP_URL, recommendation_app
from test_trips import mock_token


@pytest.mark.parametrize("path", [GLOBAL_URL, TRIP_URL])
def test_preference_revision_prevents_an_old_editor_from_overwriting_a_newer_save(recommendation_app, path):
    app, upstream, _, _ = recommendation_app

    async def requests():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://test",
                                     headers={"Authorization": f"Bearer {mock_token()}"}) as client:
            original = await client.get(path)
            assert original.status_code == 200 and original.headers["etag"] == f'"{original.json()["updated_at"]}"'
            first = await client.patch(path, headers={"If-Match": original.headers["etag"]}, json={"interests": {"food": 4}})
            assert first.status_code == 200
            assert first.headers["etag"] != original.headers["etag"]
            before = upstream.calls.count(("PATCH", "/rest/v1/trips" if path == TRIP_URL else "/rest/v1/user_preferences"))
            stale = await client.patch(path, headers={"If-Match": original.headers["etag"]}, json={"interests": {"food": 0}})
            assert stale.status_code == 412 and stale.json()["error"]["code"] == "preference_conflict"
            assert upstream.calls.count(("PATCH", "/rest/v1/trips" if path == TRIP_URL else "/rest/v1/user_preferences")) == before
            assert (await client.get(path)).json()["interests"]["food"] == 4
            retry = await client.patch(path, headers={"If-Match": first.headers["etag"]}, json={"interests": {"food": 0}})
            assert retry.status_code == 200 and retry.json()["interests"]["food"] == 0

    asyncio.run(requests())


def test_client_preserves_body_and_revision_through_refresh():
    calls = []
    revision = '"2026-12-07T10:00:01Z"'
    patch = {"interests": {"food": 0}, "unset_interests": ["nature"]}

    def upstream(request):
        body = json.loads(request.content) if request.content else None
        path = request.url.path
        calls.append((request.method, path))
        if path == "/auth/refresh":
            assert body == {"refresh_token": "refresh"}
            return httpx.Response(200, json={"access_token": "new", "refresh_token": "changed", "expires_in": 300})
        if request.method == "PATCH":
            assert request.headers["if-match"] == revision and body == patch
            if request.headers["authorization"] == "Bearer old":
                return httpx.Response(401)
        if path == RECOMMEND:
            assert body == SEARCH | {"method": "personalized", "excluded_categories": ["support"]}
            return httpx.Response(200, json={"results": []})
        assert request.headers["authorization"] == "Bearer new"
        return httpx.Response(200, json={"interests": {"food": 0}, "updated_at": revision[1:-1]})

    session = SessionManager(APIClient(transport=httpx.MockTransport(upstream)), {})
    session.store({"access_token": "old", "refresh_token": "refresh", "expires_in": 300})
    for path in (GLOBAL_URL, TRIP_URL):
        assert session.request("PATCH", path, payload=patch, if_match=revision)["interests"] == {"food": 0}
        assert session.request("GET", path)["interests"] == {"food": 0}
    request = SEARCH | {"method": "personalized", "excluded_categories": ["support"]}
    assert session.request("POST", RECOMMEND, payload=request) == {"results": []}
    assert calls == [("PATCH", GLOBAL_URL), ("POST", "/auth/refresh"), ("PATCH", GLOBAL_URL), ("GET", GLOBAL_URL),
                     ("PATCH", TRIP_URL), ("GET", TRIP_URL), ("POST", RECOMMEND)]


@pytest.mark.parametrize("status,code", [(409, "preference_conflict"), (412, "preference_conflict"),
                                          (409, "preferences_missing"), (404, "destination_not_found")])
def test_client_surfaces_only_safe_known_preference_error_codes(status, code):
    client = APIClient(transport=httpx.MockTransport(
        lambda _: httpx.Response(status, json={"error": {"code": code, "message": "private filesystem detail"}}),
    ))
    with pytest.raises(APIError) as error:
        client.request("GET", GLOBAL_URL)
    assert error.value.code == code
    assert error.value.status == status
    assert "private filesystem detail" not in str(error.value)
