from dataclasses import dataclass, field
from datetime import UTC, datetime
from uuid import uuid4

import streamlit as st
from pydantic import ValidationError

from backend.agents.contracts import AgentResponse
from backend.agents.orchestrator import message_for
from backend.agents.privacy import redact_credentials
from frontend.api import APIError
from frontend.chat_evidence import interest_name, label, plain, show_knowledge, show_preference, show_read, show_replan, show_weather
from frontend.memory import rate_recommendation
from frontend.planning_client import ApprovalAttempt, PlanningClient, aware_time
from frontend.preferences import GLOBAL, Editor, editor_key, invalidate_recommendations, preferences_path

MAX_TURNS = 12


@dataclass
class Turn:
    message: str
    key: str = field(default_factory=lambda: uuid4().hex)
    result: dict | None = None
    error: str | None = None
    notice: tuple[str, str] | None = None
    preference_closed: bool = False
    plan_closed: bool = False
    attempt: ApprovalAttempt | None = None
    previous_names: dict[str, str] = field(default_factory=dict)
    previous_itinerary: dict | None = None
    approved_number: int | None = None
    current_number: int | None = None


@dataclass
class Conversation:
    turns: list[Turn] = field(default_factory=list)
    queued: str | None = None
    pending: bool = False

    def enqueue(self, value: str) -> None:
        if not self.pending and self.queued is None and value.strip() and len(value) <= 2000:
            self.queued = value


def _enqueue(conversation: Conversation, key: str, redactor) -> None:
    value = st.session_state.get(key)
    if isinstance(value, str):
        conversation.enqueue(redactor(value.strip()))


def _send(conversation: Conversation, request, client: PlanningClient, redactor) -> None:
    message, conversation.queued = conversation.queued, None
    conversation.pending = True
    turn = Turn(message)
    conversation.turns.append(turn)
    del conversation.turns[:-MAX_TURNS]
    try:
        data = request("POST", client.trip_path + "/agents/chat", payload={"message": message}, timeout=65,
                       loading="Working on your trip…")
        response = AgentResponse.model_validate(data).model_dump(mode="json", exclude={"trace", "request_id"})
        response["message"] = redactor(response["message"])
        turn.result = response
        for result in response["evidence"]:
            if result["tool"] != "preview_trip_changes" or result["status"] != "preview_ready" or not result["preview"]:
                continue
            preview = result["preview"]
            if preview["candidate"]["trip_id"] != client.trip_id:
                turn.result = None
                raise APIError(502)
            try:
                saved = client.version(preview["baseline"]["version_id"])
                turn.previous_names = {item["poi_id"]: redactor(item["poi"]["name"]) for item in saved["items"]}
                visits = sorted(({
                    "date": item["day"]["trip_date"], "planned_start": item["planned_start"],
                    "planned_end": item["planned_end"], "name": turn.previous_names[item["poi_id"]],
                    "position": item["position"],
                } for item in saved["items"]), key=lambda item: (item["date"], item["position"]))
                turn.previous_itinerary = {"status": "ok", "version_number": saved["version_number"],
                                           "items": visits, "truncated": False}
            except APIError:
                # The review can display the verified diff even if a supplemental label lookup fails.
                pass
    except ValidationError:
        turn.error = "The local Backend returned an unreadable response."
    except APIError as error:
        turn.error = str(error)
    finally:
        conversation.pending = False


def _refresh_preferences(request, scope: str, data: dict | None = None) -> None:
    key = editor_key(scope)
    editor = st.session_state.get(key) or Editor({}, {}, "")
    if data is None:
        data = request("GET", preferences_path(scope))
    editor.accept(data, preserve_edits=True)
    st.session_state[key] = editor
    invalidate_recommendations()


def _preference_actions(turn: Turn, evidence: dict, request, trip: dict) -> None:
    proposal = evidence.get("proposal")
    if turn.preference_closed or evidence["status"] != "review_required" or not proposal:
        return
    scope = GLOBAL if proposal["scope"] == "global" else trip["id"]
    edit, cancel = st.columns(2)
    can_save = scope == GLOBAL or trip["status"] == "draft"
    if not can_save:
        st.caption("Trip preferences are editable on draft trips.")
    if edit.button("Save proposed preferences", key=f"tm_chat_{turn.key}_pref", type="primary", disabled=not can_save):
        try:
            data = request("PATCH", preferences_path(scope), payload=proposal["patch"], if_match=proposal["revision"])
            turn.preference_closed = True
            _refresh_preferences(request, scope, data)
            turn.notice = ("success", "Preferences saved.")
        except APIError as error:
            if error.status in {409, 412}:
                turn.preference_closed = True
                invalidate_recommendations()
                try:
                    _refresh_preferences(request, scope)
                except APIError:
                    st.session_state.pop(editor_key(scope), None)
                turn.notice = ("warning", "Saved preferences changed. Request a fresh proposal and confirm it again.")
            else:
                turn.notice = ("error", str(error))
        st.rerun()
    if cancel.button("Cancel preference proposal", key=f"tm_chat_{turn.key}_cancel_pref"):
        turn.preference_closed = True
        turn.notice = ("info", "Preference proposal cancelled.")
        st.rerun()


def _refresh_versions(turn: Turn, client: PlanningClient) -> None:
    try:
        current = next((row for row in client.versions(limit=25, offset=0) if row["is_current"]), None)
        if current:
            turn.current_number = current["version_number"]
    except APIError:
        pass


def _approve(turn: Turn, client: PlanningClient, changed) -> None:
    if turn.attempt is None:
        return
    try:
        result = client.approve(turn.attempt)
    except APIError as error:
        if error.status >= 500 or error.status in {408, 429}:
            turn.notice = ("warning", "Approval confirmation is pending. Retry the same approval to check.")
        else:
            turn.attempt = None
            turn.plan_closed = True
            turn.notice = ("warning", "Approval could not be applied. Request a fresh preview. " + str(error))
    else:
        turn.attempt = None
        turn.plan_closed = True
        turn.approved_number = result["version"]["version_number"]
        changed()
        _refresh_versions(turn, client)
        turn.notice = ("success", f"Itinerary approved as version {turn.approved_number}.")


def _confirm_plan(turn: Turn, preview: dict, checked: bool, client: PlanningClient, changed) -> None:
    approval = preview["approval"]
    if (turn.plan_closed or turn.attempt is not None or aware_time(approval["expires_at"]) <= datetime.now(UTC)
            or approval["acknowledgment_required"] and not checked):
        return
    turn.attempt = ApprovalAttempt.replan(preview, checked)
    _approve(turn, client, changed)


def _plan_actions(turn: Turn, evidence: dict, client: PlanningClient, changed) -> None:
    if turn.approved_number is not None:
        if turn.current_number is not None:
            st.caption(f"Saved Itineraries · Current version {turn.current_number}")
        elif st.button("Refresh saved versions", key=f"tm_chat_{turn.key}_fetch"):
            _refresh_versions(turn, client)
            st.rerun()
    if turn.attempt is not None:
        st.button("Retry the same approval", type="primary", key=f"tm_chat_{turn.key}_retry",
                  on_click=_approve, args=(turn, client, changed))
        return
    preview = evidence.get("preview")
    if turn.plan_closed or evidence["status"] != "preview_ready" or not preview or not preview["approval"]:
        return
    approval = preview["approval"]
    expired = aware_time(approval["expires_at"]) <= datetime.now(UTC)
    if expired:
        st.warning("This preview expired. Request a fresh preview.")
        return
    checked = False
    if approval["acknowledgment_required"]:
        checked = st.checkbox("I accept the itinerary assumptions shown above.", key=f"tm_chat_{turn.key}_ack")
    st.button("Approve itinerary changes", type="primary", disabled=approval["acknowledgment_required"] and not checked,
              key=f"tm_chat_{turn.key}_approve", on_click=_confirm_plan, args=(turn, preview, checked, client, changed))


def _places(evidence: dict, turn: Turn, request, trip: dict, categories: dict, day, select, active: bool) -> None:
    ranking = evidence.get("ranking")
    rows = ranking["results"] if ranking else evidence.get("items", [])
    language = turn.result["language"]
    if rows:
        heading = "ranked_near" if ranking else "poi"
        st.text(plain(message_for(language, heading, destination=evidence["destination"]), language))
    elif evidence["status"] == "no_matches":
        st.text(plain(message_for(language, "no_matches", destination=evidence["destination"]), language))
    elif evidence["status"] == "destination_required":
        st.text(plain(message_for(language, "clarify_destination"), language))
    if ranking:
        if ranking.get("learned_ranking_adjusted"):
            st.caption("Confidence affects learned boosts. Shortlist balancing can change score order.")
        for warning in ranking["warnings"]:
            st.text(plain(warning))
        if rows and not ranking["personalization_applied"]:
            st.caption(message_for(language, "distance_ranked"))
        if rows:
            st.caption(message_for(language, "unverified_facts"))
    for index, item in enumerate(rows):
        with st.container(border=True):
            st.text(plain(item["name"], language))
            category = categories.get(item["category"], label(item["category"]))
            details = f'{category} · {item["distance_km"]:.2f} km'
            if ranking:
                details += f' · Score {item["final_score"]:.1f}/100'
            st.caption(details)
            for match in item.get("matched_interests", []):
                st.text(f'{interest_name(match["interest"])} · {label(match["preference_origin"])} '
                        f'interest · {label(match["evidence"]["field"])}')
            if not active:
                continue
            key = f"tm_chat_{turn.key}_{evidence['tool']}_{index}"
            if trip["status"] == "draft" and st.button("Add to draft itinerary", disabled=day is None, key=key):
                select(day, item["poi_id"])
            if ranking:
                rate_recommendation(request, trip["id"], item["poi_id"], key_suffix=f"_{key}")


def _primary_evidence(evidence: dict) -> bool:
    return evidence["status"] in {
        "get_current_itinerary": {"ok", "no_active_itinerary"},
        "search_trip_pois": {"ok", "no_matches", "destination_required"},
        "recommend_trip_pois": {"ok", "no_matches", "destination_required"},
        "propose_preference_changes": {"review_required", "temporary"},
        "preview_trip_changes": {"preview_ready"},
        "get_trip_weather": {"forecast", "partial_forecast", "forecast_unavailable"},
        "get_trip_knowledge": {"grounded"},
    }.get(evidence["tool"], set())


def show_chat(request, trip: dict, categories: dict, prepare_day, select, changed, redactor=redact_credentials) -> None:
    root = f'/trips/{trip["id"]}/agents'
    client = PlanningClient(request, trip["id"])
    scope = (st.session_state.get("tm_account"), trip["id"])
    conversation = st.session_state.setdefault("tm_chat_sessions", {}).setdefault(scope, Conversation())
    st.subheader("AI assistant")
    st.caption("Each message is a separate request. Include the dates, places or changes it needs.")
    if not conversation.turns:
        with st.expander("What you can ask", expanded=True):
            st.text("Show my approved itinerary.")
            st.text("Recommend four places based on my saved preferences.")
            st.text("What is tomorrow’s forecast at my trip destination?")
    try:
        availability = request("GET", root + "/status")
        status = availability.get("status")
    except APIError:
        availability, status = {}, None
    if conversation.queued is not None and not conversation.pending:
        if status in {"available", "live_demo"}:
            waiting = st.empty()
            with waiting.container():
                st.chat_input("Working on your trip", key=f'tm_chat_wait_{trip["id"]}', disabled=True)
                _send(conversation, request, client, redactor)
            waiting.empty()
            if status == "live_demo":
                try:
                    availability = request("GET", root + "/status")
                    status = availability.get("status")
                except APIError:
                    availability, status = {}, None
        else:
            message, conversation.queued = conversation.queued, None
            conversation.turns.append(Turn(message, error="AI became unavailable before the request could be sent."))
            del conversation.turns[:-MAX_TURNS]

    if status == "live_demo":
        st.info(f'Live demo enabled for this trip · {availability["remaining_chat_turns"]} chat submissions remaining')
    elif status == "available":
        st.info("AI available")
    elif status == "disabled":
        st.info("AI disabled for this trip.")
    else:
        st.warning("AI provider unavailable. Reload the status before sending.")
    st.button("Refresh AI status", key=f"tm_chat_status_{trip['id']}")
    latest = conversation.turns[-1] if conversation.turns else None
    day = None
    if trip["status"] == "draft":
        with st.expander("Draft selection date"):
            day = prepare_day()

    for turn in conversation.turns:
        active = turn is latest
        with st.chat_message("user"):
            language = "he" if any("\u0590" <= char <= "\u05ff" for char in turn.message) else "en"
            st.text(plain(turn.message, language))
        with st.chat_message("assistant"):
            if turn.error:
                st.error(turn.error)
            if turn.notice and turn.approved_number is None:
                getattr(st, turn.notice[0])(turn.notice[1])
            if not turn.result:
                continue
            response = turn.result
            language = response["language"]
            # A complete typed display owns the answer. The localized message remains the fallback.
            if not response["evidence"] or not all(map(_primary_evidence, response["evidence"])):
                if response["outcome"] == "failed":
                    st.warning("Request failed")
                st.text(plain(response["message"], language))
            for evidence in response["evidence"]:
                match evidence["tool"]:
                    case "get_current_itinerary":
                        show_read(evidence, language)
                    case "search_trip_pois" | "recommend_trip_pois":
                        _places(evidence, turn, request, trip, categories, day, select, active)
                    case "propose_preference_changes":
                        show_preference(evidence, language, closed=turn.preference_closed, historical=not active)
                        if active and response["outcome"] == "preview":
                            _preference_actions(turn, evidence, request, trip)
                    case "preview_trip_changes":
                        if turn.previous_itinerary:
                            with st.expander("Current approved visits at preview time"):
                                show_read(turn.previous_itinerary, language, historical=True)
                        show_replan(evidence, turn.previous_names, language, approved=turn.approved_number,
                                    closed=turn.plan_closed or not active, pending=turn.attempt is not None)
                        if active and response["outcome"] == "preview":
                            _plan_actions(turn, evidence, client, changed)
                    case "get_trip_weather":
                        show_weather(evidence, language)
                    case "get_trip_knowledge":
                        show_knowledge(evidence, language)
    key = f'tm_chat_input_{trip["id"]}'
    enabled = status in {"available", "live_demo"}
    st.chat_input("Ask about this trip", key=key, max_chars=2000, on_submit=_enqueue,
                  args=(conversation, key, redactor), disabled=not enabled or conversation.pending
                  or conversation.queued is not None or bool(latest and latest.attempt))
