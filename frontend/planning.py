from dataclasses import dataclass, field
from datetime import UTC, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import streamlit as st

from frontend.api import APIError
from frontend.itinerary_view import VALID_ROUTES, show_route, show_version
from frontend.planning_client import ApprovalAttempt, PlanningClient, aware_time
from frontend.planning_inputs import (
    Widgets, attraction_fields, input_fingerprint, planning_fields, remember_places, validate_inputs,
)
from frontend.preferences import GLOBAL, INTERESTS, load_editor, pending_preferences


VERSION_PAGE = 25


@dataclass
class Preview:
    response: dict
    fingerprint: str
    names: dict
    interests: tuple[str, ...]
    invalidated: bool = False

    @property
    def proposal(self):
        return self.response["proposal"]

    @property
    def expires(self):
        return aware_time(self.response["expires_at"]) if self.response.get("expires_at") else None

    def eligible(self, fingerprint: str | None, now: datetime) -> bool:
        return bool(not self.invalidated and fingerprint == self.fingerprint and self.response["approvable"]
                    and self.proposal["outcome"] in VALID_ROUTES and self.proposal["schedules"]
                    and self.expires and now < self.expires)


@dataclass
class PlannerState:
    destination_id: str | None = None
    generation: int = 0
    edits: dict = field(default_factory=dict)
    places: dict = field(default_factory=dict)
    preview: Preview | None = None
    attempt: ApprovalAttempt | None = None
    approval_requested: bool = False
    retry_requested: bool = False
    accepted: dict | None = None
    message: tuple[str, str] | None = None
    versions: list[dict] | None = None
    offset: int = 0
    opened: dict | None = None

    def invalidate(self):
        if self.preview:
            self.preview.invalidated = True
            st.session_state.pop(f'tm_ack_{self.preview.proposal["proposal_id"]}', None)


def trip_planner(trip_id: str) -> PlannerState:
    # Auth binds tm_account before rendering, and clears all tm_ state on account change.
    key = st.session_state.get("tm_account"), trip_id
    return st.session_state.setdefault("tm_planners", {}).setdefault(key, PlannerState())


def switch_destination(trip_id: str, destination_id: str | None) -> None:
    states = st.session_state.get("tm_planners", {})
    current = states.get((st.session_state.get("tm_account"), trip_id))
    if current and current.destination_id != destination_id:
        current.invalidate()
        current.destination_id = destination_id
        current.generation += 1
        current.places.clear()
        current.edits = {key: value for key, value in current.edits.items()
                         if not (key in {"must", "exclude"} or key.startswith("duration_"))}


def _local_expiry(preview: Preview) -> str:
    timezone = preview.proposal.get("destination", {}).get("timezone")
    try:
        zone = ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError, TypeError):
        zone, timezone = UTC, "UTC"
    return f'{preview.expires.astimezone(zone):%b %d, %H:%M} ({timezone})'


def _submit_approval(client: PlanningClient, state: PlannerState) -> None:
    try:
        result = client.approve(state.attempt)
    except APIError as error:
        if error.status >= 500 or error.status == 429:
            state.message = ("warning", f"{error} The approval may have completed. Use Retry the same approval to check.")
        else:
            state.attempt = None
            if error.code != "planning_acknowledgment_required":
                state.invalidate()
            state.message = ("error", str(error))
    else:
        state.attempt = None
        state.preview = None
        state.accepted = result["version"]
        state.opened = result["version"]
        state.versions = None
        state.offset = 0
        st.session_state.pop(f"tm_saved_items_{client.trip_id}", None)
        state.message = ("success", f'Itinerary saved as version {state.accepted["version_number"]}.')


def _request_approval(state: PlannerState) -> None:
    state.approval_requested = True


def _request_retry(state: PlannerState) -> None:
    state.retry_requested = True


def _show_attempt(client: PlanningClient, state: PlannerState, prefix: str) -> None:
    if state.retry_requested:
        state.retry_requested = False
        if state.attempt is not None:
            _submit_approval(client, state)
    if state.attempt is not None:
        st.warning("Approval confirmation is pending. Retrying uses the original approval even if its preview has expired.")
        st.button("Retry the same approval", key=f"{prefix}_retry", type="primary", on_click=_request_retry, args=(state,))


def _process_approval(client: PlanningClient, state: PlannerState, fingerprint: str | None) -> None:
    # Process the click before drawing the new preview. Recheck the current form even if
    # the button in the previous render was enabled.
    if not state.approval_requested:
        return
    state.approval_requested = False
    preview = state.preview
    if state.attempt is not None or preview is None or not preview.eligible(fingerprint, datetime.now(UTC)):
        return
    checked = bool(st.session_state.get(f'tm_ack_{preview.proposal["proposal_id"]}', False))
    if preview.response["acknowledgment_required"] and not checked:
        return
    state.attempt = ApprovalAttempt.start(preview.response, checked)
    _submit_approval(client, state)


def _show_message(state: PlannerState) -> None:
    if state.message:
        kind, message = state.message
        getattr(st, kind)(message)


def _current_interests(request, trip_id: str) -> tuple[tuple[str, ...], tuple[str, str]]:
    global_pref = load_editor(request, GLOBAL)
    trip_pref = load_editor(request, trip_id)
    effective = global_pref.saved | trip_pref.saved
    labels = [f"{label} {effective[key]}" for key, (label, _) in INTERESTS.items() if effective.get(key, 0) > 0]
    st.caption(f"Saved interests · {', '.join(labels)}" if labels else "There are no positive saved interests for this trip.")
    return tuple(key for key, value in effective.items() if value > 0), (global_pref.revision, trip_pref.revision)


def _merge_nearby_places(state: PlannerState, trip_id, destination_id):
    nearby = st.session_state.get(f"tm_pois_{trip_id}")
    if nearby and nearby[0] == destination_id:
        remember_places(state.places, nearby[1])
    recommendations = st.session_state.get("tm_recommendations")
    if recommendations and recommendations[0][:2] == (trip_id, destination_id):
        remember_places(state.places, recommendations[1]["results"])


def _suggest(request, state, trip_id, destination_id, radius, prefix, *, pending):
    if st.button("Find planning attractions", key=f"{prefix}_suggest", disabled=pending):
        try:
            result = request("POST", f"/trips/{trip_id}/recommendations", loading="Finding catalog attractions…",
                             payload={"geonameid": destination_id, "radius_km": radius, "limit": 35,
                                      "excluded_categories": [], "method": "personalized"})
            if result.get("trip_id") != trip_id or result.get("destination", {}).get("geonameid") != destination_id:
                raise APIError(502)
            remember_places(state.places, result["results"])
            if not result["results"]:
                st.info("There are no suggestions for this search radius.")
        except APIError as error:
            st.error(str(error))


def _show_preview(client, state, fingerprint, categories, prefix):
    preview = state.preview
    if preview is None:
        return
    now = datetime.now(UTC)
    expired = preview.expires is not None and now >= preview.expires
    eligible = preview.eligible(fingerprint, now)
    if preview.invalidated or preview.fingerprint != fingerprint:
        st.info("The preview below uses earlier inputs. Generate a new itinerary to approve the current inputs.")
    elif expired:
        st.warning("This preview expired. Generate a new itinerary to approve it.")
    elif preview.expires:
        st.caption(f'Preview expires {_local_expiry(preview)} and can become unavailable after a backend restart.')
        if state.attempt is None and st.button("Check preview availability", key=f"{prefix}_verify"):
            try:
                current = client.refresh(preview.proposal["proposal_id"])
                if current["proposal"]["input_sha256"] != preview.proposal["input_sha256"]:
                    state.invalidate()
                    raise APIError(502)
                preview.response = current
                st.rerun()
            except APIError as error:
                if error.status in (404, 409):
                    state.invalidate()
                    state.message = ("error", str(error))
                    st.rerun()
                st.error(str(error))
    st.markdown("**Unsaved itinerary preview**")
    show_route(preview.proposal, categories, preview.names, f'tm_preview_{preview.proposal["proposal_id"]}',
               interests=preview.interests)
    if not preview.response["approvable"]:
        return
    checked = False
    if eligible and state.attempt is None and preview.response["acknowledgment_required"]:
        checked = st.checkbox("I accept that opening hours may be unverified and travel or visit durations may be estimated.",
                              value=False, key=f'tm_ack_{preview.proposal["proposal_id"]}')
    disabled = not eligible or state.attempt is not None or (preview.response["acknowledgment_required"] and not checked)
    st.button("Approve & Save Itinerary", type="primary", disabled=disabled, key=f"{prefix}_approve",
              on_click=_request_approval, args=(state,))


def show_planner(request, trip: dict, destination: dict | None, categories: dict) -> None:
    trip_id = trip["id"]
    state = trip_planner(trip_id)
    client = PlanningClient(request, trip_id)
    st.subheader("Trip Planner")
    if destination is None or trip["status"] not in {"draft", "planning"}:
        state.approval_requested = False
        _show_attempt(client, state, f"tm_plan_{trip_id}")
        _show_message(state)
        st.info("Choose a verified destination to plan a route." if destination is None
                else "Automatic planning is available for draft and planning trips.")
        return
    switch_destination(trip_id, destination["geonameid"])
    prefix = f"tm_plan_{trip_id}_{state.generation}"
    widget = Widgets(prefix, state.edits)
    try:
        fields = planning_fields(widget, trip, destination)
    except ValueError as error:
        state.invalidate()
        state.approval_requested = False
        _show_attempt(client, state, f"tm_plan_{trip_id}")
        _show_message(state)
        st.info(str(error))
        return
    interests, revisions = (), None
    try:
        interests, revisions = _current_interests(request, trip_id)
    except APIError as error:
        st.warning(str(error))
    pending = pending_preferences(trip_id) or revisions is None
    if pending:
        st.info("Load saved preferences and save or discard any edits before generating.")
    st.markdown("**Attractions**")
    st.caption("Choose places from nearby searches or recommendations. Places you leave unmarked remain optional in automatic mode.")
    _merge_nearby_places(state, trip_id, destination["geonameid"])
    _suggest(request, state, trip_id, destination["geonameid"], fields["radius_km"], prefix, pending=pending)
    checked = None
    try:
        checked = validate_inputs(fields | attraction_fields(widget, state.places, categories), trip)
    except ValueError as error:
        st.warning(str(error))
    fingerprint = input_fingerprint(checked, trip.get("updated_at"), revisions) if checked and not pending else None
    if state.preview and state.preview.fingerprint != fingerprint:
        state.invalidate()
    _process_approval(client, state, fingerprint)
    _show_attempt(client, state, f"tm_plan_{trip_id}")
    if st.button("Generate Personalized Itinerary", disabled=fingerprint is None or state.attempt is not None,
                 type="primary", key=f"{prefix}_generate"):
        try:
            response = client.generate(checked)
            state.message = None
            state.accepted = None
            state.preview = Preview(response, fingerprint, {key: item["name"] for key, item in state.places.items()}, interests)
        except APIError as error:
            st.error(str(error))
    _show_message(state)
    _show_preview(client, state, fingerprint, categories, prefix)
    if state.accepted is not None:
        show_version(state.accepted, categories, f'tm_accepted_{state.accepted["id"]}')


def _stamp(value):
    return aware_time(value).astimezone(UTC).strftime("%d %b %Y, %H:%M UTC") if value else "—"


def show_saved_versions(request, trip_id: str, categories: dict) -> None:
    state = trip_planner(trip_id)
    client = PlanningClient(request, trip_id)
    prefix = f"tm_versions_{trip_id}"
    st.subheader("Saved Itineraries")
    refresh = st.button("Refresh saved versions", key=f"{prefix}_refresh")
    try:
        if state.versions is None or refresh:
            state.versions = client.versions(limit=VERSION_PAGE + 1, offset=state.offset)
            if refresh and state.opened is not None:
                state.opened = client.version(state.opened["id"])
        versions = state.versions[:VERSION_PAGE]
        if not versions:
            st.info("There are no saved versions on this page.")
        else:
            labels = {item["id"]: (f'Version {item["version_number"]} · {item["status"].title()}'
                                    + (" · Current" if item["is_current"] else "")) for item in versions}
            for item in versions:
                st.text(labels[item["id"]])
                st.caption(f'Created {_stamp(item.get("created_at"))} · Activated {_stamp(item.get("activated_at"))}')
            chosen = st.selectbox("Saved version", list(labels), index=None, format_func=labels.get, key=f"{prefix}_choose")
            if st.button("Open saved version", key=f"{prefix}_open", disabled=chosen is None):
                state.opened = client.version(chosen)
        if state.offset or len(state.versions) > VERSION_PAGE:
            a, b, c = st.columns(3)
            previous = a.button("Previous versions", key=f"{prefix}_prev", disabled=state.offset == 0)
            b.caption(f"Page {state.offset // VERSION_PAGE + 1}")
            following = c.button("More versions", key=f"{prefix}_next", disabled=len(state.versions) <= VERSION_PAGE)
            if previous or following:
                state.offset += -VERSION_PAGE if previous else VERSION_PAGE
                state.versions = None
                st.rerun()
        if state.opened is not None:
            show_version(state.opened, categories, f'tm_saved_version_{state.opened["id"]}')
    except APIError as error:
        st.error(str(error))
