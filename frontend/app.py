from datetime import date
from functools import partial
from time import monotonic
from uuid import UUID

import streamlit as st

from backend.agents.privacy import redact_credentials
from frontend.api import APIClient, APIError
from frontend.preferences import invalidate_recommendations, show_preferences
from frontend.presentation import apply_theme, day_label
from frontend.recommendations import show_recommendations
from frontend.session import SessionManager


CATEGORIES = {
    "sightseeing": "Sightseeing",
    "nature": "Nature",
    "activities": "Activities",
    "food_drink": "Food and drink",
    "shopping": "Shopping",
    "nightlife": "Nightlife",
    "accommodation": "Accommodation",
    "support": "Travel services",
}
PAGE_SIZE = 25
SAVED_ITEMS_TTL = 30


def protected(session: SessionManager, method: str, path: str, *, loading: str | None = None, **options) -> dict:
    try:
        if loading:
            with st.spinner(loading):
                return session.request(method, path, **options)
        return session.request(method, path, **options)
    except APIError:
        if session.current is None:
            st.rerun()
        raise


def auth_screen(api: APIClient, session: SessionManager) -> None:
    _, center, _ = st.columns([1, 2, 1])
    with center:
        with st.container(key="tm_auth_intro"):
            st.title("TravelMind")
            st.write("Discover places that fit your interests and build a trip you can review day by day.")
        notice = st.session_state.pop("tm_notice", None)
        if notice:
            st.info(notice)
        login, signup = st.tabs(["Sign in", "Create an account"])
        for tab, action, button in ((login, "login", "Sign in"), (signup, "signup", "Create account")):
            with tab, st.form(f"tm_{action}_form", clear_on_submit=True, border=False):
                email = st.text_input("Email", max_chars=254, key=f"tm_{action}_email")
                password = st.text_input("Password", type="password", max_chars=1024, key=f"tm_{action}_password")
                if action == "signup":
                    st.caption("Use at least six characters.")
                if not st.form_submit_button(button, type="primary"):
                    continue
                if not email.strip() or not password or (action == "signup" and len(password) < 6):
                    st.warning("Enter an email and a valid password.")
                    continue
                try:
                    with st.spinner("Contacting local authentication…"):
                        result = api.request("POST", f"/auth/{action}", payload={
                            "email": email.strip(), "password": password,
                        })
                    if action == "signup":
                        if result.get("confirmation_required") is True:
                            st.info("Check your email to confirm the account, then sign in.")
                            continue
                        result = result.get("session")
                    if not isinstance(result, dict):
                        raise APIError(502)
                    session.sign_in(result)
                    st.rerun()
                except APIError as error:
                    st.error(str(error))


def open_trip(trip_id: str) -> None:
    previous = st.session_state.get("tm_trip_id")
    if previous != trip_id:
        invalidate_recommendations()
        planner = st.session_state.get("tm_planners", {}).get((st.session_state.get("tm_account"), previous))
        if planner:
            planner.invalidate()
    st.session_state["tm_trip_id"] = trip_id
    st.session_state["tm_next_page"] = "Plan trip"
    st.rerun()


def _planning_destination(trip_id: str, destination_id: str | None) -> None:
    if st.session_state.get("tm_planners"):
        from frontend.planning import switch_destination

        switch_destination(trip_id, destination_id)


def _manual_itinerary_changed(trip_id: str) -> None:
    scope = st.session_state.get("tm_account"), trip_id
    st.session_state.pop(f"tm_saved_items_{trip_id}", None)
    planner = st.session_state.get("tm_planners", {}).get(scope)
    if planner:
        planner.invalidate()
        planner.versions = None
        planner.opened = None


def trip_dates(trip: dict) -> str:
    start, end = trip.get("start_date"), trip.get("end_date")
    if start and end:
        return f"{day_label(start)} to {day_label(end)}"
    if start:
        return f"Starts {day_label(start)} · End date unavailable"
    if end:
        return f"Start date unavailable · Ends {day_label(end)}"
    return "Dates unavailable"


def pager(key: str, offset: int, total: int) -> None:
    if not offset and total <= PAGE_SIZE:
        return
    previous, count, following = st.columns(3)
    if previous.button("Previous page", key=f"{key}_prev", disabled=offset == 0):
        st.session_state[key] = offset - PAGE_SIZE
        st.rerun()
    count.caption(f"Page {offset // PAGE_SIZE + 1}")
    if following.button("Next page", key=f"{key}_next", disabled=total <= PAGE_SIZE):
        st.session_state[key] = offset + PAGE_SIZE
        st.rerun()


def my_trips(session: SessionManager) -> None:
    st.title("My trips")
    listing, create = st.columns([3, 2], gap="large")
    with create, st.container(border=True):
        st.subheader("Create a trip")
        with st.form("tm_create_trip"):
            title = st.text_input("Trip name", max_chars=200, placeholder="A weekend in Rome", key="tm_trip_title")
            start_col, end_col = st.columns(2)
            start = start_col.date_input("Start date", value=None, key="tm_trip_start")
            end = end_col.date_input("End date", value=None, key="tm_trip_end")
            travelers = st.number_input("Travelers", min_value=1, max_value=2_147_483_647, value=1, key="tm_trip_travelers")
            submit = st.form_submit_button("Create trip", type="primary")
        if submit:
            if not title.strip() or start is None or end is None:
                st.warning("Enter a trip name and both dates.")
            elif end < start:
                st.warning("The end date must be on or after the start date.")
            else:
                try:
                    trip = protected(session, "POST", "/trips", loading="Creating your trip…", payload={
                        "title": title.strip(), "start_date": start.isoformat(), "end_date": end.isoformat(),
                        "travelers_count": travelers,
                    })
                    open_trip(trip["id"])
                except APIError as error:
                    st.error(str(error))
    with listing:
        offset = st.session_state.get("tm_trip_offset", 0)
        try:
            trips = protected(session, "GET", "/trips", params={"limit": PAGE_SIZE + 1, "offset": offset})["results"]
        except APIError as error:
            st.error(str(error))
            return
        if not trips:
            st.info("No trips on this page. Create a dated trip to start planning.")
        for trip in trips[:PAGE_SIZE]:
            with st.container(border=True):
                details, action = st.columns([3, 1])
                details.text(trip["title"])
                details.caption(f'{trip_dates(trip)} · {trip["travelers_count"]} travelers · {trip["status"].title()}')
                if action.button("Open trip", key=f'tm_open_{trip["id"]}'):
                    open_trip(trip["id"])
        pager("tm_trip_offset", offset, len(trips))


def draft_day(session: SessionManager, trip: dict) -> dict | None:
    st.subheader("Plan a day")
    if trip["status"] != "draft":
        st.info("Only draft trips can be edited.")
        return None
    if not trip["start_date"] or not trip["end_date"]:
        st.info("Both trip dates are required to plan an itinerary.")
        return None
    trip_id = trip["id"]
    chosen = st.date_input(
        "Itinerary date", value=None, min_value=date.fromisoformat(trip["start_date"]),
        max_value=date.fromisoformat(trip["end_date"]), key=f"tm_day_{trip_id}",
    )
    if chosen is None:
        return None
    day_key = (trip_id, chosen.isoformat())
    draft_days = st.session_state.setdefault("tm_drafts", {})
    if day_key not in draft_days and st.button("Prepare this day", key="tm_init_day"):
        try:
            draft_days[day_key] = protected(session, "POST", f"/trips/{trip_id}/itinerary/draft",
                                           loading="Preparing the itinerary date…", payload={"trip_date": day_key[1]})
            _manual_itinerary_changed(trip_id)
        except APIError as error:
            st.error(str(error))
    day = draft_days.get(day_key)
    if day:
        st.caption(f'Day {day["day_number"]} · Draft version {day["version_number"]}')
    return day


def itinerary(session: SessionManager, trip_id: str) -> None:
    st.subheader("Saved itinerary")
    refresh = st.button("Refresh itinerary", key="tm_refresh_items")
    key = f"tm_item_offset_{trip_id}"
    offset = st.session_state.get(key, 0)
    cache_key = f"tm_saved_items_{trip_id}"
    owner = st.session_state.get("tm_account")
    cached = st.session_state.get(cache_key)
    try:
        if refresh or not cached or cached[:2] != (owner, offset) or cached[2] <= monotonic():
            items = protected(session, "GET", f"/trips/{trip_id}/itinerary/items/display",
                              params={"limit": PAGE_SIZE + 1, "offset": offset})["results"]
            st.session_state[cache_key] = (owner, offset, monotonic() + SAVED_ITEMS_TTL, items)
        else:
            items = cached[3]
    except APIError as error:
        st.session_state.pop(cache_key, None)
        st.error(str(error))
        return
    if not items:
        st.info("No attractions saved on this page yet.")
    previous_day = previous_version = None
    for item in items[:PAGE_SIZE]:
        day = item["trip_date"] or "Date unavailable"
        version = item["version_number"] or "unavailable"
        if day != previous_day:
            st.markdown(f"**{day_label(item['trip_date'])}**")
            previous_version = None
        if version != previous_version:
            st.caption(f"Version {version}")
        st.text(f'{item["position"]}. {item["poi_name"] or "Name unavailable"}')
        previous_day, previous_version = day, version
    pager(key, offset, len(items))


def destination_search(api: APIClient, trip_id: str) -> dict | None:
    st.subheader("Destination")
    with st.form("tm_destination_form", border=False):
        city, country = st.columns([2, 1])
        query = city.text_input("City name", max_chars=100, placeholder="Paris", key=f"tm_city_query_{trip_id}")
        country_code = country.text_input("Country code", max_chars=2, placeholder="FR", key=f"tm_country_query_{trip_id}")
        search = st.form_submit_button("Search destinations")
    result_key = f"tm_destinations_{trip_id}"
    choice_key = f"tm_destination_{trip_id}"
    selected_key = f"tm_search_center_{trip_id}"
    if search:
        invalidate_recommendations()
        _planning_destination(trip_id, None)
        st.session_state.pop(result_key, None)
        st.session_state.pop(choice_key, None)
        st.session_state.pop(selected_key, None)
        st.session_state.pop(f"tm_pois_{trip_id}", None)
        code = country_code.strip().upper()
        if len(query.strip()) < 2 or (code and (not code.isascii() or not code.isalpha() or len(code) != 2)):
            st.warning("Enter at least two characters for the city and an optional two-letter country code.")
        else:
            params = {"q": query.strip(), "limit": 20}
            if code:
                params["country_code"] = code
            try:
                with st.spinner("Searching GeoNames…"):
                    st.session_state[result_key] = api.request("GET", "/destinations/search", params=params)["results"]
            except APIError as error:
                st.error(str(error))
    candidates = st.session_state.get(result_key)
    if candidates is None:
        return None
    if not candidates:
        st.info("No destinations match your search.")
        return None
    by_id = {item["geonameid"]: item for item in candidates}

    def destination_label(identifier: str) -> str:
        item = by_id[identifier]
        coordinates = ""
        if item["latitude"] is not None and item["longitude"] is not None:
            coordinates = f' · {item["latitude"]:.4f}, {item["longitude"]:.4f}'
        return f'{item["name"]} · {item["country_code"] or "Country unavailable"}{coordinates} · GeoNames {identifier}'

    if choice_key not in st.session_state and st.session_state.get(selected_key) in by_id:
        st.session_state[choice_key] = st.session_state[selected_key]
    chosen = st.selectbox("Destination", list(by_id), index=None, format_func=destination_label, key=choice_key,
                          on_change=invalidate_recommendations)
    st.session_state[selected_key] = chosen
    _planning_destination(trip_id, chosen)
    if chosen is None:
        return None
    selected = by_id[chosen]
    if selected["latitude"] is None or selected["longitude"] is None:
        st.warning("This destination does not have coordinates for attraction search.")
        return None
    st.caption(f'Search center · {selected["name"]} · GeoNames {chosen} · Applies to this search')
    return selected


def source_label(poi: dict) -> str:
    values = []
    if poi.get("osm_source_id"):
        values.append(f'OSM {poi["osm_source_id"]}')
    if poi.get("wv_source_id"):
        values.append(f'Wikivoyage {poi["wv_source_id"]}')
    return " · ".join(values) or poi.get("source_type") or "Unavailable"


def save_attraction(session: SessionManager, trip_id: str, day: dict, poi_id: str) -> None:
    try:
        saved = protected(session, "POST", f"/trips/{trip_id}/itinerary/selections", loading="Adding the attraction…", payload={
            "poi_id": poi_id, "version_id": day["version_id"], "day_id": day["day_id"],
        })
        if (saved.get("trip_id"), saved.get("day_id"), saved.get("version_id")) != (
            trip_id, day["day_id"], day["version_id"],
        ) or not saved.get("id"):
            raise APIError(502)
        st.session_state["tm_saved"] = (trip_id, day["trip_date"])
        st.session_state[f"tm_item_offset_{trip_id}"] = 0
        _manual_itinerary_changed(trip_id)
        st.rerun()
    except APIError as error:
        st.error(str(error))


def discover(api: APIClient, session: SessionManager, trip_id: str, day: dict | None, destination: dict) -> None:
    st.subheader("Nearby attractions")
    with st.form("tm_attraction_form", border=False):
        radius, count = st.columns(2)
        distance = radius.number_input("Radius (km)", min_value=0.1, max_value=200.0, value=10.0, step=0.5,
                                       key=f"tm_discovery_radius_{trip_id}")
        limit = count.number_input("Maximum results", min_value=1, max_value=100, value=25,
                                   key=f"tm_discovery_limit_{trip_id}")
        categories = st.multiselect("Categories", list(CATEGORIES), format_func=CATEGORIES.get, placeholder="All categories",
                                    key=f"tm_discovery_categories_{trip_id}")
        search = st.form_submit_button("Find attractions")
    result_key = f"tm_pois_{trip_id}"
    choice_key = f"tm_selected_poi_{trip_id}"
    if search:
        st.session_state.pop(result_key, None)
        st.session_state.pop(choice_key, None)
        try:
            with st.spinner("Searching the local attraction catalog…"):
                response = api.request("GET", "/pois/search", params={
                    "latitude": destination["latitude"], "longitude": destination["longitude"],
                    "radius_km": distance, "category": categories, "limit": limit,
                })
            st.session_state[result_key] = (destination["geonameid"], response["results"])
        except APIError as error:
            st.error(str(error))
    cached = st.session_state.get(result_key)
    if cached is None or cached[0] != destination["geonameid"]:
        return
    pois = cached[1]
    if not pois:
        st.info("No attractions found. Try a larger radius or fewer category filters.")
        return
    st.caption(f"{len(pois)} catalog results")
    with st.container(height=250, border=True):
        for poi in pois:
            category = CATEGORIES.get(poi["category"], poi["category"] or "Uncategorized")
            st.text(poi["name"])
            st.text(f'{category} · {poi["distance_km"]:.2f} km · {source_label(poi)}')
    selected = st.selectbox(
        "Attraction to save", range(len(pois)), index=None, key=choice_key,
        format_func=lambda index: f'{pois[index]["name"]} · {pois[index]["distance_km"]:.2f} km · {pois[index]["poi_id"]}',
    )
    save = st.button("Save attraction", type="primary", disabled=selected is None or day is None, key="tm_save")
    if day is None:
        st.caption("Prepare an itinerary date to save an attraction.")
    if save and selected is not None and day is not None:
        save_attraction(session, trip_id, day, pois[selected]["poi_id"])


def plan_trip(api: APIClient, session: SessionManager) -> None:
    trip_id = st.session_state.get("tm_trip_id")
    if trip_id is None:
        st.info("Open a trip from My trips to start planning.")
        return
    try:
        trip_id = str(UUID(trip_id))
        trip = protected(session, "GET", f"/trips/{trip_id}")
    except APIError as error:
        st.error(str(error))
        return
    saved_destination = trip.get("destination")
    with st.container(key="tm_trip_header"):
        st.caption("Trip workspace")
        st.text(trip["title"])
        center = st.session_state.get(f"tm_search_center_{trip_id}")
        destination = next((item["name"] for item in st.session_state.get(f"tm_destinations_{trip_id}", [])
                            if item["geonameid"] == center), None)
        details = [trip_dates(trip), f'{trip["travelers_count"]} traveler(s)', trip["status"].title()]
        if saved_destination:
            details.insert(0, f'{saved_destination["name"]}, {saved_destination["country_code"]}')
        elif destination:
            details.insert(0, f"Search center · {destination}")
        st.caption(" · ".join(details))
    saved = st.session_state.pop("tm_saved", None)
    if saved and saved[0] == trip_id:
        st.success(f"Attraction is on your itinerary for {saved[1]}.")
    mode = st.radio("Trip workspace", ["Nearby attractions", "Recommendations", "Trip preferences",
                                       "Trip Planner", "Saved Itineraries", "AI assistant", "Overview"],
                    horizontal=True, key=f"tm_mode_{trip_id}")
    if mode == "Overview":
        from frontend.planning import show_saved_versions

        with st.container(border=True):
            st.subheader("Trip overview")
            st.write("Use Nearby attractions or Recommendations to choose places. In Trip Planner, build and review your route.")
            if not saved_destination and destination is None:
                destination_search(api, trip_id)
        show_saved_versions(partial(protected, session), trip_id, CATEGORIES)
        return
    if mode == "AI assistant":
        from frontend.chat import show_chat

        current = session.current
        show_chat(partial(protected, session), trip, CATEGORIES, partial(draft_day, session, trip),
                  partial(save_attraction, session, trip_id), partial(_manual_itinerary_changed, trip_id),
                  lambda value: redact_credentials(value, current.access_token, current.refresh_token))
        return
    if mode == "Trip Planner":
        from frontend.planning import show_planner

        destination = saved_destination or destination_search(api, trip_id)
        show_planner(partial(protected, session), trip, destination, CATEGORIES)
        return
    if mode == "Saved Itineraries":
        from frontend.planning import show_saved_versions

        show_saved_versions(partial(protected, session), trip_id, CATEGORIES)
        return
    if mode == "Trip preferences":
        with st.container(border=True):
            show_preferences(partial(protected, session), trip_id, editable=trip["status"] == "draft")
        return
    discovery, planning = st.columns([3, 2], gap="large")
    with planning:
        with st.container(border=True):
            day = draft_day(session, trip)
        with st.container(border=True):
            itinerary(session, trip_id)
    with discovery, st.container(border=True):
        destination = saved_destination or destination_search(api, trip_id)
        if destination is None:
            return
        if mode == "Nearby attractions":
            discover(api, session, trip_id, day, destination)
        else:
            show_recommendations(partial(protected, session), partial(save_attraction, session, trip_id, day),
                                 trip_id, destination, CATEGORIES, can_save=day is not None)


def main() -> None:
    st.set_page_config(page_title="TravelMind", layout="wide")
    apply_theme()
    try:
        api = APIClient()
    except APIError as error:
        st.error(str(error))
        return
    session = SessionManager(api, st.session_state)
    if session.current is None:
        auth_screen(api, session)
        return
    st.sidebar.title("TravelMind")
    if st.sidebar.button("Sign out", key="tm_sign_out"):
        session.logout()
        st.rerun()
    try:
        user = protected(session, "GET", "/auth/me")
    except APIError as error:
        st.error(str(error))
        st.button("Retry connection")
        return
    session.bind_account(user.get("id"))
    st.sidebar.text(user.get("display_name") or user.get("email") or "Signed-in traveler")
    if user.get("display_name") and user.get("email"):
        st.sidebar.text(user["email"])
    pending_page = st.session_state.pop("tm_next_page", None)
    if pending_page:
        st.session_state["tm_page"] = pending_page
    page = st.sidebar.radio("Navigation", ["My trips", "Plan trip", "Global preferences"], key="tm_page")
    if page == "My trips":
        my_trips(session)
    elif page == "Plan trip":
        plan_trip(api, session)
    else:
        st.title("Account")
        show_preferences(partial(protected, session))


if __name__ == "__main__":
    main()
