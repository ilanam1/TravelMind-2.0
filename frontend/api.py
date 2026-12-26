from ipaddress import ip_address
from os import environ
from urllib.parse import urlsplit

import httpx


STATUS_MESSAGES = {
    401: "Your session expired. Sign in again.",
    403: "You don't have access to this action.",
    404: "This trip, day, or attraction is unavailable.",
    409: "This action conflicts with saved data. Refresh and try again.",
    412: "Saved data changed. Refresh and try again.",
    422: "Check the information you entered and try again.",
    429: "Too many requests. Wait a moment before trying again.",
    502: "A local service could not complete the request. Try again shortly.",
    503: "A local service is unavailable. Check that FastAPI and Supabase are running.",
}
ERROR_MESSAGES = {
    "invalid_credentials": "Could not sign in. Check your email and password.",
    "weak_password": "Use a password with at least six characters.",
    "signup_rejected": "Could not create an account with those details.",
    "trip_not_draft": "This trip is no longer a draft.",
    "itinerary_not_draft": "This itinerary version can no longer be edited.",
    "profile_required": "This account needs a profile before it can create a trip.",
    "unreliable_poi_identity": "This attraction has no supported source identity and cannot be saved.",
    "poi_source_conflict": "This attraction's source identity needs review before it can be saved.",
    "draft_write_unconfirmed": "Could not confirm the save. Refresh your itinerary or retry the same attraction.",
    "selection_recording_failed": "The item was saved, but identity recording needs a retry. Select the same attraction again.",
    "preferences_missing": "This account has no saved preference record.",
    "preference_conflict": "Saved preferences changed while you were editing.",
    "memory_revision_conflict": "Feedback changed. Reload the feedback profile before retrying.",
    "personalized_memory_unavailable": "Personalized memory is unavailable. Reload the feedback profile before retrying.",
    "feedback_poi_ineligible": "This catalog category cannot be rated for recommendations.",
    "destination_not_found": "This search center is unavailable. Search for a destination again.",
    "planning_proposal_not_found": "This preview is unavailable or expired. Generate a new itinerary.",
    "planning_proposal_stale": "The trip or planning data changed. Generate a fresh preview before approving.",
    "planning_idempotency_conflict": "This approval key is already bound to different content. Check your saved itineraries and generate a fresh preview.",
    "planning_acknowledgment_required": "Acknowledge the itinerary's assumptions before saving.",
    "planning_review_mismatch": "This itinerary review changed. Request a fresh preview.",
    "provider_unavailable": "AI is unavailable for this trip.",
    "planning_proposal_capacity": "You have reached the preview limit. Wait for a preview to expire before generating another.",
    "planning_busy": "The planner is busy. Try again shortly.",
    "planning_write_unconfirmed": "TravelMind could not confirm the approval. Retry the same approval.",
    "planning_identity_sync_pending": "The itinerary was saved. Retry the same approval to finish local synchronization.",
    "planning_persistence_conflict": "The itinerary conflicts with existing records. Review your saved itinerary before generating again.",
    "planning_identity_conflict": "A selected attraction's catalog identity needs review.",
    "planning_dates_invalid": "Choose consecutive planning dates within the trip.",
    "trip_not_plannable": "Only draft and planning trips can generate or approve routes.",
    "timezone_unavailable": "Select a destination with a supported local time zone.",
}


class APIError(Exception):
    def __init__(self, status: int, message: str | None = None, *, code: str | None = None) -> None:
        self.status = status
        self.code = code if code in ERROR_MESSAGES else None
        super().__init__(message or STATUS_MESSAGES.get(status, "TravelMind could not complete the request."))


def backend_origin(value: str) -> str:
    try:
        url = urlsplit(value)
        host = ip_address(url.hostname or "")
        port = url.port
        if (
            not host.is_loopback or not port or url.scheme not in {"http", "https"}
            or url.username is not None or url.path not in {"", "/"} or url.query or url.fragment
        ):
            raise ValueError
    except ValueError:
        raise APIError(503, "Set TRAVELMIND_BACKEND_URL to a loopback URL with an explicit port.") from None
    authority = f"[{host}]" if host.version == 6 else str(host)
    return f"{url.scheme}://{authority}:{port}"


class APIClient:
    def __init__(self, base_url: str | None = None, *, transport: httpx.BaseTransport | None = None) -> None:
        self.origin = backend_origin(base_url or environ.get("TRAVELMIND_BACKEND_URL", "http://127.0.0.1:8000"))
        self.transport = transport

    def request(
        self, method: str, path: str, *, token: str | None = None, params=None, payload=None, if_match: str | None = None,
        timeout: float = 10.0,
    ) -> dict:
        if not path.startswith("/") or path.startswith("//") or any(char in path for char in "\\?#\r\n\t"):
            raise ValueError("API paths must be relative to the configured backend origin.")
        headers = {"Accept": "application/json"}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        if if_match is not None:
            headers["If-Match"] = if_match
        try:
            with httpx.Client(
                base_url=self.origin, timeout=timeout, follow_redirects=False, trust_env=False, transport=self.transport,
            ) as client:
                response = client.request(method, path, headers=headers, params=params, json=payload)
        except (httpx.RequestError, UnicodeError):
            raise APIError(503, "Unable to reach the local TravelMind backend. Try again shortly.") from None
        if response.status_code == 204:
            return {}
        try:
            body = response.json()
        except ValueError:
            body = None
        if not response.is_success:
            error = body.get("error") if isinstance(body, dict) else None
            code = error.get("code") if isinstance(error, dict) else None
            safe_code = code if isinstance(code, str) and code in ERROR_MESSAGES else None
            raise APIError(response.status_code, ERROR_MESSAGES.get(safe_code), code=safe_code)
        if not isinstance(body, dict):
            raise APIError(502)
        return body
