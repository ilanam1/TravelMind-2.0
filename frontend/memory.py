import streamlit as st

from frontend.api import APIError
from frontend.preferences import interest_label
from frontend.presentation import timestamp_label

RATINGS = {1: "1 · Strong dislike", 2: "2 · Dislike", 3: "3 · Neutral", 4: "4 · Like", 5: "5 · Strong like"}


def _submit(request, method: str, path: str, data: dict, notice: str, *, rerun: bool = True) -> None:
    try:
        profile = st.session_state.get("tm_memory_profile") or request("GET", "/memory", loading="Checking feedback…")
        if not profile["writable"]:
            st.warning("Feedback storage is unavailable.")
            return
        st.session_state["tm_memory_profile"] = request(
            method, path, payload={"revision": profile["revision"], **data}, loading="Saving feedback…",
        )
    except APIError as error:
        st.session_state.pop("tm_memory_profile", None)
        st.error(str(error))
        return
    st.session_state["tm_rec_refresh_needed"] = True
    if rerun:
        st.session_state["tm_memory_notice"] = notice
        st.rerun()
    st.success(notice)


def rate_recommendation(request, trip_id: str, catalog_id: str, *, key_suffix: str = "") -> None:
    with st.form(f"tm_rating_{trip_id}_{catalog_id}{key_suffix}", border=False):
        rating = st.selectbox("Rate this recommendation", list(RATINGS), index=None, format_func=RATINGS.get)
        submitted = st.form_submit_button("Save rating")
    if submitted:
        if rating is None:
            st.info("Choose a rating first.")
        else:
            _submit(request, "PUT", f"/trips/{trip_id}/memory/feedback", {"poi_id": catalog_id, "rating": rating},
                    "Rating saved. Generate recommendations again to see the effect.", rerun=False)


def show_memory(request, trip_id: str) -> None:
    if notice := st.session_state.pop("tm_memory_notice", None):
        st.success(notice)
    with st.expander("Personalized memory"):
        st.caption("Ratings help rank future recommendations across your trips. Saved preferences take precedence.")
        if st.button("Load feedback profile"):
            try:
                st.session_state["tm_memory_profile"] = request("GET", "/memory")
            except APIError as error:
                st.error(str(error))
        if not (profile := st.session_state.get("tm_memory_profile")):
            return
        writable = profile["writable"]
        if not writable:
            st.caption("Feedback storage is unavailable.")
        st.caption("Learned personalization is on." if profile["enabled"] else "Learned personalization is off.")
        if st.button("Disable learned personalization" if profile["enabled"] else "Enable learned personalization",
                     disabled=not writable):
            _submit(request, "PUT", "/memory/settings", {"enabled": not profile["enabled"]},
                    "Memory setting saved. Generate recommendations again to apply it.")
        st.caption(f'{len(profile["feedback"])} catalog ratings')
        if not profile["learned_interests"]:
            st.caption("No learned interests are available yet.")
        for item in profile["learned_interests"]:
            weight = f'{item["weight"]}/5' if item["weight"] is not None else "Collecting evidence"
            count = item["feedback_count"]
            unit = "rating" if count == 1 else "ratings"
            st.text(f'{interest_label(item["interest"])} · {weight} · {count} {unit} '
                    f'· evidence strength {item["confidence"]:.0%}')
        if profile["feedback"]:
            feedback = {item["poi_id"]: item for item in profile["feedback"]}
            choice = st.selectbox("Recorded rating", list(feedback), format_func=lambda key: feedback[key]["poi_name"])
            saved = feedback[choice]
            st.caption(f'Catalog rating · {saved["rating"]}/5 · {timestamp_label(saved["updated_at"])}')
            with st.form(f"tm_memory_correct_{choice}_{profile['revision']}", border=False):
                value = st.selectbox("Correct rating", list(RATINGS), index=saved["rating"] - 1, format_func=RATINGS.get)
                corrected = st.form_submit_button("Save correction", disabled=not writable)
            if corrected:
                _submit(request, "PUT", f"/trips/{trip_id}/memory/feedback",
                        {"poi_id": saved["catalog_id"], "rating": value},
                        "Rating corrected. Generate recommendations again to see the effect.")
            confirm = st.checkbox("Delete all my recorded catalog ratings")
            if st.button("Reset learned memory", disabled=not writable or not confirm):
                _submit(request, "POST", "/memory/reset", {},
                        "Ratings cleared. Generate recommendations again to see the effect.")
