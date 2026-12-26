from datetime import UTC, datetime

import streamlit as st

from backend.agents.context_rendering import CONTEXT_MESSAGES, context_message
from backend.agents.orchestrator import message_for
from backend.agents.privacy import redact_credentials
from frontend.itinerary_view import clock, day_segments, duration, saved_clock
from frontend.planning_client import aware_time
from frontend.preferences import INTERESTS, interest_label
from frontend.presentation import day_label, timestamp_label


def plain(value: str, language: str = "en") -> str:
    safe = redact_credentials(value)
    if language == "he":
        return "\n".join(f"\u2067{line}\u2069" for line in safe.split("\n"))
    return safe


def label(value: str | None) -> str:
    return value.replace("_", " ").capitalize() if value else "Unavailable"


def interest_name(value: str) -> str:
    return interest_label(value) if value in INTERESTS else label(value)


def show_read(evidence: dict, language: str, *, historical: bool = False) -> None:
    if evidence["status"] != "ok":
        st.text(plain(message_for(language, evidence["status"]), language))
        return
    heading = (f'Baseline version {evidence["version_number"]}' if historical
               else message_for(language, "itinerary", number=evidence["version_number"]))
    st.text(plain(heading, language))
    if not evidence["items"]:
        st.caption("This version has no scheduled visits.")
    previous_day = None
    for visit in evidence["items"]:
        if visit["date"] != previous_day:
            st.markdown(f'**{day_label(visit["date"])}**')
            previous_day = visit["date"]
        start, end = saved_clock(visit["planned_start"]), saved_clock(visit["planned_end"])
        timing = f" · {start}–{end}" if start and end else f" · {start}" if start else ""
        st.text(plain(visit["name"] + timing, language))
    if evidence["truncated"]:
        st.caption("See Saved Itineraries for the complete version.")


def show_preference(evidence: dict, language: str, *, closed: bool, historical: bool) -> None:
    if evidence["status"] == "temporary":
        st.text(plain(message_for(language, "temporary"), language))
    elif evidence["status"] == "review_required":
        if closed or historical:
            st.caption(f'{label(evidence["scope"])} preference review history')
        else:
            st.text(plain(message_for(language, "preference_review",
                                      scope=message_for(language, evidence["scope"])), language))
    proposal = evidence["proposal"]
    for change in evidence["interpreted"]:
        key = change["interest"]
        text = f'{interest_name(key)} · {label(change["level"])}'
        if proposal is not None:
            empty = "Inherit" if evidence["scope"] == "trip" else "Unset"
            text += f' · {proposal["before"].get(key, empty)} → {proposal["after"].get(key, empty)}'
        st.text(text)


def show_replan(evidence: dict, before: dict[str, str], language: str, *,
                approved: int | None = None, closed: bool = False, pending: bool = False) -> None:
    preview = evidence["preview"]
    if evidence["status"] != "preview_ready" or preview is None:
        for choice in evidence["choices"]:
            distance = f' · {choice["distance_km"]:.2f} km' if choice["distance_km"] is not None else ""
            st.text(plain(choice["name"] + distance, language))
        return
    candidate = preview["candidate"]
    diff = preview["diff"]
    names = {item["poi_id"]: item["name"] for item in candidate["selected"]}
    after = {}
    approval = preview["approval"]
    baseline = preview["baseline"]["version_number"]
    expired = approval is not None and aware_time(approval["expires_at"]) <= datetime.now(UTC)
    if approved is not None:
        heading, visits_label = f"Approved version {approved} · Changes from version {baseline}", "Approved visits"
    elif pending:
        heading, visits_label = f"Awaiting approval confirmation · Based on version {baseline}", "Proposed visits"
    elif expired:
        heading, visits_label = f"Expired proposal · Based on version {baseline}", "Reviewed visits"
    elif closed:
        heading, visits_label = f"Historical review · Based on version {baseline}", "Reviewed visits"
    else:
        heading, visits_label = f"Proposal awaiting your review · Based on version {baseline}", "Proposed visits"
    st.markdown(f"**{heading}**")
    st.caption("Previous day window → new day window")
    for day in diff["days"]:
        previous, proposed = day["before"], day["after"]
        previous_range = f'{previous["window_start"]}–{previous["window_end"]}'
        proposed_range = f'{proposed["window_start"]}–{proposed["window_end"]}'
        marker = " · Schedule changed" if day["schedule_changed"] else ""
        st.text(f'{day_label(day["date"])} · {previous_range} → {proposed_range} · '
                f'{previous["visit_count"]} → {proposed["visit_count"]} visits{marker}')
    if diff["other_changed_dates"]:
        st.caption("Additional changed days · " + ", ".join(map(day_label, diff["other_changed_dates"])))
    st.caption("Mandatory visits preserved." if diff["mandatory_preserved"] else "Mandatory visit validation needs review.")
    for day in candidate["schedules"]:
        with st.expander(f'{visits_label} · {day_label(day["date"])}'):
            for start, end, kind, segment in day_segments(day):
                if kind == "Visit":
                    name = names.get(segment["poi_id"], "Attraction")
                    order = segment["order"]
                    after[(day["date"], order)] = name
                    mandatory = " · Must visit" if segment["poi_id"] in candidate["mandatory_poi_ids"] else ""
                    st.text(plain(f"{clock(start)}–{clock(end)} · {name}{mandatory}", language))
                else:
                    text = f"{clock(start)}–{clock(end)} · {kind} · {duration(end - start)}"
                    if kind == "Travel":
                        text += " · " + label(segment.get("basis"))
                    st.text(text)
    for kind in ("added", "removed", "retained"):
        for change in diff[kind]:
            old, new = change["before"], change["after"]
            if kind == "retained" and (not old or not new or old["date"] == new["date"]):
                continue
            name = after.get((new["date"], new["order"])) if new else None
            name = name or before.get(change["canonical_poi_id"], "Attraction")
            old_date, new_date = day_label(old["date"]) if old else "—", day_label(new["date"]) if new else "—"
            st.text(plain(f'{label("moved" if kind == "retained" else kind)} · {name} · {old_date} → {new_date}', language))
    with st.expander("Validation and assumptions"):
        for check in preview["validation"]:
            st.text(plain(f'{label(check["constraint"])} · {label(check["status"])}', language))
        for note in dict.fromkeys(candidate["assumptions"] + candidate["warnings"]):
            st.text(plain(note, language))
    if approval and approved is None and not closed and not pending and not expired:
        st.caption(f'Review deadline · {timestamp_label(approval["expires_at"])}')


def show_weather(evidence: dict, language: str) -> None:
    if evidence["destination"]:
        if evidence["days"]:
            title = context_message(language, "weather_heading", destination=evidence["destination"],
                                    timezone=evidence["timezone"] or "—")
        else:
            title = f'{evidence["destination"]} · {evidence["timezone"] or "Timezone unavailable"}'
        st.text(plain(title, language))
    if evidence["status"] == "forecast_unavailable":
        st.text(plain(context_message(language, "forecast_unavailable"), language))
    if evidence["retrieved_at"]:
        st.caption(f'Retrieved {timestamp_label(evidence["retrieved_at"])} · Condition labels translated by TravelMind')
        st.link_button("Open-Meteo forecast source", evidence["source_url"])
    if evidence["days"]:
        units = evidence["units"] or {}

        def measurement(day, key, unit):
            value = day[key]
            return f"{value:g} {units.get(unit, '')}".strip() if value is not None else "Unavailable"

        rows = []
        for day in evidence["days"]:
            condition = day["condition"]
            if condition in CONTEXT_MESSAGES:
                name = context_message(language, condition)
            elif day["weather_code"] is not None:
                name = context_message(language, "unknown_weather_code", code=day["weather_code"])
            else:
                name = "Unavailable"
            rows.append({
                "Local date": day_label(day["date"]), "Condition": name,
                "Min": measurement(day, "temperature_min", "temperature"),
                "Max": measurement(day, "temperature_max", "temperature"),
                "Max precipitation chance": measurement(day, "precipitation_probability_max", "precipitation_probability"),
                "Precipitation": measurement(day, "precipitation_sum", "precipitation"),
                "Max wind": measurement(day, "wind_speed_max", "wind_speed"),
            })
        st.table(rows)
        suggestions = dict.fromkeys(suggestion for day in evidence["days"] for suggestion in day["suggestions"])
        for suggestion in suggestions:
            st.text(plain(context_message(language, suggestion), language))
    for period in evidence["unavailable_periods"]:
        st.text(plain(f'{period["start"]} to {period["end"]} · {context_message(language, period["reason"])}', language))


def show_knowledge(evidence: dict, language: str) -> None:
    if evidence["status"] == "grounded" and evidence["entity"]:
        entity = evidence["entity"]
        st.text(plain(entity["name"], language))
        for key in ("category", "country_code", "timezone"):
            if entity[key]:
                value = label(entity[key]) if key == "category" else entity[key]
                st.text(plain(f'{context_message(language, key)} · {value}', language))
        source = entity["source"]
        reference = f' · {source["reference"]}' if source["reference"] else ""
        st.caption(plain(f'{context_message(language, "source")} · {context_message(language, source["kind"])}{reference}', language))
        if evidence["missing_properties"]:
            st.caption("Missing · " + ", ".join(label(key) for key in evidence["missing_properties"]))
        if evidence["unverified_properties"]:
            st.caption("Unverified · " + ", ".join(label(key) for key in evidence["unverified_properties"]))
    for choice in evidence["choices"]:
        st.text(plain(f'{choice["name"]} · {choice["distance_km"]:.2f} km', language))
