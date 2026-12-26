from datetime import date, time, timedelta
from hashlib import sha256
import json

from pydantic import TypeAdapter, ValidationError
import streamlit as st

from backend.planning.models import (
    CatalogID, DEFAULT_PLAN_CANDIDATES, MAX_PLAN_CANDIDATES, MAX_PLAN_DAYS, MAX_VISIT_MINUTES, PlanningRequest,
)


CATALOG_ID = TypeAdapter(CatalogID)
MODES = {"new_proposal": "Automatic personalized itinerary", "selected_visits": "Plan only my selected attractions"}
PACES = {"relaxed": "Relaxed · longer estimates", "moderate": "Moderate · standard estimates",
         "intensive": "Intensive · shorter estimates"}
TRANSPORT = {"walking": "Walking", "car": "Car"}
OPENING = {"allow_unknown": "Allow a provisional itinerary", "require_verified": "Require verified opening hours"}
INELIGIBLE_REQUIRED = {"accommodation", "support"}


def trip_window(trip: dict) -> tuple[date, date]:
    try:
        start, end = date.fromisoformat(trip["start_date"]), date.fromisoformat(trip["end_date"])
        if start <= end:
            return start, end
    except (TypeError, ValueError, KeyError):
        pass
    raise ValueError("This trip needs a valid start and end date before you can plan.")


def validate_inputs(payload: dict, trip: dict) -> PlanningRequest:
    start, end = trip_window(trip)
    if not payload.get("days"):
        raise ValueError("Select between 1 and 14 consecutive planning dates within this trip.")
    try:
        inputs = PlanningRequest.model_validate(payload)
    except ValidationError as error:
        issue = error.errors(include_url=False, include_input=False)[0]
        detail = issue["msg"].removeprefix("Value error, ")
        if len(issue["loc"]) > 1 and issue["loc"][0] == "days" and isinstance(issue["loc"][1], int):
            detail = f"Planning day {issue['loc'][1] + 1}. {detail}"
        raise ValueError(detail) from None
    if inputs.days[0].date < start or inputs.days[-1].date > end:
        raise ValueError("Select planning dates within this trip.")
    return inputs


def input_fingerprint(inputs: PlanningRequest, trip_revision, preference_revisions) -> str:
    payload = inputs.model_dump(mode="json")
    payload["excluded_categories"].sort()
    payload["excluded_poi_ids"].sort()
    encoded = json.dumps((payload, trip_revision, preference_revisions), sort_keys=True, separators=(",", ":"))
    return sha256(encoded.encode()).hexdigest()


def remember_places(target: dict, options: list[dict]) -> None:
    for item in options:
        try:
            identity = CATALOG_ID.validate_python(item.get("poi_id"))
        except ValidationError:
            continue
        if not isinstance(item.get("name"), str):
            continue
        target[identity] = target.get(identity, {}) | item


class Widgets:
    """Keep editable values when Streamlit unmounts widgets on a different trip section."""

    def __init__(self, prefix: str, values: dict):
        self.prefix, self.values = prefix, values

    def field(self, name, widget, label, default, **options):
        key = f"{self.prefix}_{name}"
        if key not in st.session_state:
            st.session_state[key] = self.values.get(name, default)
        value = widget(label, key=key, **options)
        self.values[name] = value
        return value


def _anchor(widget: Widgets, prefix, label, center, defaults):
    enabled = widget.field(prefix + "_custom", st.checkbox, f"Custom {label} coordinates", bool(defaults))
    if not enabled:
        return None
    a, b = st.columns(2)
    lat = widget.field(prefix + "_lat", a.number_input, f"{label.title()} latitude",
                       (defaults or center)["latitude"], min_value=-90.0, max_value=90.0, format="%.6f")
    lon = widget.field(prefix + "_lon", b.number_input, f"{label.title()} longitude",
                       (defaults or center)["longitude"], min_value=-180.0, max_value=180.0, format="%.6f")
    return {"latitude": lat, "longitude": lon}


def _minute(value: time | None):
    return value.hour * 60 + value.minute if value else None


def _window(widget, prefix, center, defaults, *, advanced=False):
    a, b, c = st.columns(3)
    start = widget.field(prefix + "_start", a.time_input, "Day starts", defaults["start"], step=60)
    end = widget.field(prefix + "_end", b.time_input, "Day ends", defaults["end"], step=60)
    visits = widget.field(prefix + "_limit", c.number_input, "Maximum visits per day", defaults["max_visits"],
                          min_value=1, max_value=12)
    count = widget.field(prefix + "_break_count", st.selectbox, "Fixed breaks", len(defaults["breaks"]), options=[0, 1, 2])
    intervals = []
    for index in range(count):
        fallback = ((time(13), time(14)), (time(15), time(15, 30)))
        first, last = defaults["breaks"][index] if index < len(defaults["breaks"]) else fallback[index]
        left, right = st.columns(2)
        first = widget.field(f"{prefix}_break_{index}_start", left.time_input, f"Break {index + 1} starts", first, step=60)
        last = widget.field(f"{prefix}_break_{index}_end", right.time_input, f"Break {index + 1} ends", last, step=60)
        intervals.append((first, last))
    with (st.container() if advanced else st.expander("Day anchors")):
        st.caption("Each anchor uses the verified destination center unless you supply coordinates.")
        start_anchor = _anchor(widget, prefix + "_start_anchor", "start", center, defaults.get("start_location"))
        end_anchor = _anchor(widget, prefix + "_end_anchor", "end", center, defaults.get("end_location"))
    return {"start": start, "end": end, "max_visits": visits, "breaks": intervals,
            "start_location": start_anchor, "end_location": end_anchor}


def _day_payload(day, settings):
    return {"date": day, **settings, "breaks": [{"start": _minute(a), "end": _minute(b)} for a, b in settings["breaks"]]}


def planning_fields(widget: Widgets, trip: dict, destination: dict) -> dict:
    first, last = trip_window(trip)
    for field in ("first", "last"):
        stored = widget.values.get(field)
        if stored and not first <= stored <= last:
            widget.values.pop(field)
            st.session_state.pop(f"{widget.prefix}_{field}", None)
    left, right = st.columns(2)
    start = widget.field("first", left.date_input, "First planning date", first, min_value=first, max_value=last)
    default_end = first + timedelta(days=min(MAX_PLAN_DAYS - 1, (last - first).days))
    end = widget.field("last", right.date_input, "Last planning date", default_end,
                       min_value=first, max_value=last)
    if (last - first).days + 1 > MAX_PLAN_DAYS:
        st.caption("Choose up to 14 consecutive days within this trip.")
    st.caption(f'Daily times use {destination.get("timezone") or "the destination’s local time zone"}.')
    mode = widget.field("mode", st.radio, "Planning mode", "new_proposal", options=list(MODES), format_func=MODES.get)
    if mode == "selected_visits":
        st.caption("Only your must-visit attractions are considered.")
    a, b = st.columns(2)
    pace = widget.field("pace", a.selectbox, "Travel pace", "moderate", options=list(PACES), format_func=PACES.get)
    transport = widget.field("transport", b.selectbox, "Transportation", "walking", options=list(TRANSPORT),
                             format_func=TRANSPORT.get)
    st.caption("Driving and walking times are estimates. Traffic, terrain and barriers can affect journeys.")
    st.markdown("**Default daily schedule**")
    default = _window(widget, "default", destination, {"start": time(9), "end": time(18), "max_visits": 6, "breaks": []})
    with st.expander("Advanced planning settings"):
        radius = widget.field("radius", st.number_input, "Planning radius (km)", 10.0, min_value=0.01, max_value=200.0,
                              step=0.5, format="%.2f")
        limit = widget.field("limit", st.number_input, "Optimization candidate limit", DEFAULT_PLAN_CANDIDATES,
                             min_value=1, max_value=MAX_PLAN_CANDIDATES)
        policy = widget.field("opening", st.selectbox, "Opening evidence", "allow_unknown", options=list(OPENING),
                              format_func=OPENING.get)
        count = (end - start).days + 1 if start and end else 0
        days = []
        if 1 <= count <= MAX_PLAN_DAYS:
            custom = widget.field("override_days", st.checkbox, "Customize individual days", False)
            for index in range(count):
                day = start + timedelta(days=index)
                settings = default
                key = f"day_{day}"
                if custom and widget.field(key, st.checkbox, f"Override schedule for {day}", False):
                    st.markdown(f"**{day}**")
                    settings = _window(widget, key, destination, default, advanced=True)
                days.append(_day_payload(day, settings))
    return {"geonameid": destination["geonameid"], "days": days, "mode": mode, "pace": pace,
            "transport": transport, "radius_km": radius, "candidate_limit": limit, "opening_policy": policy}


def attraction_fields(widget: Widgets, places: dict, categories: dict) -> dict:
    def label(identity):
        poi = places[identity]
        category = categories.get(poi.get("category"), poi.get("category") or "Uncategorized")
        return f'{poi["name"]} · {category}' + (f' · {identity}' if duplicates[poi["name"]] > 1 else "")

    duplicates = {}
    for item in places.values():
        duplicates[item["name"]] = duplicates.get(item["name"], 0) + 1
    choices = list(places)
    eligible = [identity for identity in choices if places[identity].get("category") not in INELIGIBLE_REQUIRED]
    must = widget.field("must", st.multiselect, "Must-visit attractions", [], options=eligible,
                        format_func=label, max_selections=MAX_PLAN_CANDIDATES)
    exclude = widget.field("exclude", st.multiselect, "Excluded attractions", [], options=choices,
                           format_func=label, max_selections=100)
    excluded_categories = widget.field("exclude_categories", st.multiselect, "Excluded categories", [],
                                       options=list(categories), format_func=categories.get)
    overrides = {}
    if must:
        with st.expander("Must-visit details and duration overrides"):
            for identity in must:
                st.text(label(identity))
                score = places[identity].get("final_score")
                if type(score) in (int, float):
                    st.caption(f"Algorithmic match score {score:.1f}/100")
                minutes = widget.field(f"duration_{identity}", st.number_input, f'Visit minutes for {places[identity]["name"]}',
                                       None, min_value=1, max_value=MAX_VISIT_MINUTES, placeholder="Use planner estimate")
                if minutes is not None:
                    overrides[identity] = minutes
    return {"mandatory_poi_ids": must, "excluded_poi_ids": exclude, "excluded_categories": excluded_categories,
            "visit_durations": overrides}
