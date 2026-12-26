from base64 import b64encode
from collections import defaultdict
from html import escape
import json
from math import asinh, atan, degrees, isfinite, log2, pi, radians, sinh, tan

import pydeck as pdk
from pydeck.types import String
import streamlit as st


DAY_COLORS = (
    (32, 112, 179), (175, 77, 38), (29, 124, 99), (132, 73, 170), (172, 53, 111),
    (139, 106, 32), (36, 125, 140), (189, 55, 53), (94, 99, 180), (65, 130, 42),
    (182, 73, 142), (98, 104, 40), (130, 87, 68), (94, 102, 120),
)
# An explicit local style prevents Streamlit from substituting a hosted tile style.
OFFLINE_STYLE = "data:application/json;base64," + b64encode(json.dumps({
    "version": 8, "sources": {},
    "layers": [{"id": "background", "type": "background", "paint": {"background-color": "#edf3f8"}}],
}).encode()).decode("ascii")


def coordinates(value) -> tuple[float, float] | None:
    if not isinstance(value, dict):
        return None
    lon, lat = value.get("longitude"), value.get("latitude")
    if (type(lon) in (float, int) and type(lat) in (float, int) and isfinite(lon) and isfinite(lat)
            and -180 <= lon <= 180 and -90 <= lat <= 90):
        return lon, lat
    return None


def map_data(proposal: dict, focus: str | None = None) -> tuple[list[dict], list[dict], int]:
    places = {item["poi_id"]: item for item in proposal.get("selected", [])}
    markers, lines, missing = [], [], 0
    colocated = defaultdict(int)
    for index, day in enumerate(proposal.get("schedules", [])):
        if focus is not None and day["date"] != focus:
            continue
        color = DAY_COLORS[index % len(DAY_COLORS)]
        day_points = {}
        start_ref, end_ref = day.get("start_ref"), day.get("end_ref")
        coincident = start_ref is not None and start_ref == end_ref
        stops = [(start_ref, "S/E" if coincident else "S", "Start and end anchor" if coincident else "Start anchor",
                  day.get("start_location"))]
        for visit in day.get("visits", []):
            poi_id = visit["poi_id"]
            poi = places.get(poi_id, {})
            stops.append((poi_id, str(visit["order"]), poi.get("name") or "Attraction", poi.get("coordinates")))
        if not coincident:
            stops.append((end_ref, "E", "End anchor", day.get("end_location")))
        for ref, label, name, source in stops:
            point = coordinates(source)
            if point is None:
                missing += 1
                continue
            if ref is not None:
                day_points[ref] = point
            shift = colocated[point]
            colocated[point] += 1
            markers.append({"position": point, "color": (*color, 230), "label": label, "day": day["date"],
                            "offset": [0, -13 - shift * 14], "ref": ref,
                            "tooltip": f"{day['date']} · {label} · {name}"})
        for leg in day.get("legs", []):
            start, end = day_points.get(leg["origin"]), day_points.get(leg["destination"])
            if start is not None and end is not None and start != end:
                lines.append({"path": [start, end], "day": day["date"], "color": (*color, 140)})
    return markers, lines, missing


def view_state(points: list[dict]) -> pdk.ViewState:
    longitudes, latitudes = zip(*(item["position"] for item in points))
    if max(longitudes) - min(longitudes) > 180:
        longitudes = tuple(lon % 360 for lon in longitudes)
    # Use Web Mercator span to fit the markers with space for labels.
    projected = [asinh(tan(radians(max(-85, min(85, lat))))) for lat in latitudes]
    lon = ((max(longitudes) + min(longitudes)) / 2 + 180) % 360 - 180
    lat = degrees(atan(sinh((min(projected) + max(projected)) / 2)))
    span = max((max(projected) - min(projected)) / (2 * pi), (max(longitudes) - min(longitudes)) / 360)
    return pdk.ViewState(latitude=lat, longitude=lon, zoom=max(0.1, min(15, log2(0.48 / max(span, 1e-8)))))


def show_map(proposal: dict, key: str) -> None:
    dates = [day["date"] for day in proposal.get("schedules", [])]
    focus = st.selectbox("Map day", [None, *dates], format_func=lambda day: day or "All planning days", key=f"{key}_day")
    markers, lines, missing = map_data(proposal, focus)
    st.caption("Schematic connections between scheduled locations. Travel times are estimates and the lines show straight connections.")
    if missing:
        st.caption(f"Coordinates are unavailable for {missing} map marker(s). The timeline includes every returned stop.")
    if not markers:
        st.info("There are no locations to display for this selection.")
        return
    legend = [f'<span style="color:{_color(DAY_COLORS[index])}">●</span> {escape(day)}'
              for index, day in enumerate(dates) if focus in (None, day)]
    st.html("<p>" + " · ".join(legend) + " · S start · E end · S/E shared anchor</p>")
    try:
        st.pydeck_chart(build_deck(markers, lines), height=440, key=f"{key}_map_{focus or 'all'}")
    except (ValueError, TypeError, RuntimeError, st.errors.StreamlitAPIException):
        st.warning("The map could not load. The itinerary timeline is available below.")


def _color(rgb: tuple[int, int, int]) -> str:
    return "#" + "".join(f"{channel:02x}" for channel in rgb)


def build_deck(markers: list[dict], lines: list[dict]) -> pdk.Deck:
    pixels = String("pixels")
    return pdk.Deck(
        layers=[
            pdk.Layer("PathLayer", lines, get_path="path", get_color="color", get_width=2,
                      width_units=pixels, width_min_pixels=1, width_max_pixels=3, wrap_longitude=True),
            pdk.Layer("ScatterplotLayer", markers, get_position="position", get_fill_color="color", get_radius=6,
                      radius_units=pixels, stroked=True, get_line_color=[255, 255, 255], line_width_min_pixels=1,
                      pickable=True),
            pdk.Layer("TextLayer", markers, get_position="position", get_text="label", get_pixel_offset="offset",
                      get_color="color", get_size=13, pickable=False),
        ],
        initial_view_state=view_state(markers), map_provider=None, map_style=OFFLINE_STYLE, tooltip={"text": "{tooltip}"},
    )
