import re

import streamlit as st

from frontend.api import APIError
from frontend.memory import rate_recommendation, show_memory
from frontend.preferences import INTERESTS, interest_label, invalidate_recommendations, pending_preferences


PROVIDERS = {"osm": "OpenStreetMap", "wikivoyage": "Wikivoyage", "integrated": "TravelMind catalog"}
EVIDENCE_FIELDS = {
    "primary_category": "primary category", "travelmind_categories": "catalog categories",
    "listing_type": "listing type", "travel_category": "travel category", "section_title": "section",
}
ENRICHMENT_LIMITATIONS = {
    "missing": "The section evidence dataset is missing.",
    "stale": "The section evidence dataset is out of date for this catalog.",
    "empty": "The section evidence dataset contains no records.",
    "unavailable": "The section evidence dataset could not be read.",
}


def show_coverage(batch: dict) -> None:
    coverage = batch["interest_coverage"]
    if not coverage:
        st.info("There are no positive effective interests for this search. Results are ordered by proximity.")
    elif not batch["personalization_available"]:
        st.warning("The candidate pool has no evidence for your positive interests. Available results follow proximity.")
    missing = [interest_label(key) for key in batch["unsupported_interests"]]
    if missing:
        st.caption(f"No supporting evidence in this search for {', '.join(missing)}.")
    if coverage:
        with st.expander("Interest coverage and effective weights"):
            for item in batch["preferences"]["interests"]:
                interest = item["interest"]
                origin = {"global": "global preference", "trip": "trip override", "unspecified": "unspecified",
                          "learned": "learned from ratings", "temporary": "temporary"}[item["origin"]]
                count = f" · {coverage[interest]} supporting candidates" if interest in coverage else ""
                feedback = (f' · {item["supporting_feedback_count"]} ratings · evidence strength {item["confidence"]:.0%}'
                            if item["origin"] == "learned" else "")
                st.text(f'{interest_label(interest)} · {item["weight"]} ({origin}){feedback}{count}')
    if batch.get("learned_personalization_applied"):
        st.caption("Learned interests contributed to this ranking.")
    if batch.get("learned_ranking_adjusted"):
        st.caption("Confidence affects learned boosts. Broad result lists can balance repeated matches after scoring.")
    if not batch["enrichment_available"]:
        message = ENRICHMENT_LIMITATIONS.get(batch["enrichment_status"], "Section evidence is unavailable.")
        st.caption(f"{message} The search uses the catalog evidence available.")


def show_evidence(poi: dict) -> None:
    with st.expander("Score and evidence"):
        st.text(f'Interest similarity {poi["interest_score"]:.2f} · Proximity component {poi["distance_score"]:.2f}')
        for matched in poi["matched_interests"]:
            evidence = matched["evidence"]
            provider = PROVIDERS.get(evidence["provider"])
            field = EVIDENCE_FIELDS.get(evidence["field"])
            if provider and field:
                origin = " · learned interest" if matched.get("preference_origin") == "learned" else ""
                st.text(f'{interest_label(matched["interest"])} · {provider} {field}: {evidence["value"]}{origin}')
                reference = evidence.get("reference")
                if field == "section" and reference and re.fullmatch(
                    r"enwikivoyage:[0-9]+:wv_[0-9]+:wv_section_[0-9]+", reference,
                ):
                    st.text(f"Source reference: {reference}")
        if poi["interest_evidence_insufficient"]:
            st.caption("Some requested interests lack evidence for this place.")
        profile = poi["feature_profile"]
        if profile["conflicting_sources"]:
            st.caption("Source classifications for this place disagree.")
        if profile["source_metadata_incomplete"]:
            st.caption("Some source details are unavailable.")


def show_comparison(before: dict, after: dict) -> None:
    def index(batch):
        return {poi["poi_id"]: (rank, poi) for rank, poi in enumerate(batch["results"], 1)}

    previous, current = index(before), index(after)
    with st.expander("Compare with previous results"):
        for poi_id in dict.fromkeys([*current, *previous]):
            old_rank, old_poi = previous.get(poi_id, (None, None))
            new_rank, new_poi = current.get(poi_id, (None, None))
            old = f'#{old_rank} · {old_poi["final_score"]:.1f}' if old_poi else "Outside previous results"
            new = f'#{new_rank} · {new_poi["final_score"]:.1f}' if new_poi else "Outside current results"
            st.text(f'{(new_poi or old_poi)["name"]} · {old} → {new}')


def show_recommendations(request, save, trip_id: str, destination: dict, categories: dict, *, can_save: bool) -> None:
    st.subheader("Recommendations")
    st.caption("Generate recommendations using your saved preferences and eligible learned interests.")
    memory = st.container()
    pending = pending_preferences(trip_id)
    if pending:
        st.info("Save or discard your preference edits before generating recommendations.")
    with st.form(f"tm_rec_filters_{trip_id}", border=False):
        radius_col, count_col = st.columns(2)
        radius = radius_col.number_input(
            "Recommendation radius (km)", min_value=0.1, max_value=200.0, value=10.0, step=0.5,
            key=f"tm_rec_radius_{trip_id}",
        )
        limit = count_col.number_input(
            "Recommendation count", min_value=1, max_value=100, value=20, key=f"tm_rec_limit_{trip_id}",
        )
        excluded = st.multiselect(
            "Exclude categories", list(categories), format_func=categories.get, key=f"tm_rec_excluded_{trip_id}",
            help="Excluded categories are filtered out. A zero interest weight still allows places to appear.",
        )
        generate = st.form_submit_button("Generate recommendations", type="primary", disabled=pending)
    context = (trip_id, destination["geonameid"], radius, limit, tuple(sorted(excluded)))
    existing = st.session_state.get("tm_recommendations")
    if existing is not None and existing[0] != context:
        invalidate_recommendations()
    if generate and not pending:
        try:
            batch = request("POST", f"/trips/{trip_id}/recommendations", loading="Ranking places near your search center…",
                            payload={"geonameid": destination["geonameid"], "radius_km": radius, "limit": limit,
                                     "excluded_categories": sorted(excluded), "method": "personalized"})
            if (batch.get("trip_id") != trip_id or batch.get("destination", {}).get("geonameid") != destination["geonameid"]
                    or batch.get("radius_km") != radius or batch.get("requested_limit") != limit):
                raise APIError(502)
            st.session_state["tm_previous_recommendations"] = existing if existing and existing[0] == context else None
            st.session_state["tm_recommendations"] = (context, batch)
            st.session_state.pop("tm_rec_refresh_needed", None)
        except APIError as error:
            st.error(str(error))
    cached = st.session_state.get("tm_recommendations")
    freshness = st.empty()
    if cached is not None and not pending:
        show_results(request, save, trip_id, categories, can_save, context, cached[1])
    if cached and st.session_state.get("tm_rec_refresh_needed"):
        freshness.caption("Showing the previous ranking. Generate recommendations again to apply your latest feedback.")
    with memory:
        show_memory(request, trip_id)


def show_results(request, save, trip_id, categories, can_save, context, batch) -> None:
    show_coverage(batch)
    previous = st.session_state.get("tm_previous_recommendations")
    if previous and previous[0] == context:
        show_comparison(previous[1], batch)
    if not batch["results"]:
        st.info("No eligible places were found. Try changing the radius or category exclusions, then generate again.")
        return
    st.caption(f'{batch["result_count"]} results from {batch["candidate_count"]} candidates. Distances are straight-line.')
    if not can_save:
        st.caption("Prepare an itinerary date on a draft trip to add a recommendation.")
    for poi in batch["results"]:
        with st.container(border=True):
            st.text(poi["name"])
            category = categories.get(poi["category"], "Uncategorized")
            st.caption(f'{category} · {poi["distance_km"]:.2f} km · Algorithmic match score {poi["final_score"]:.1f}/100')
            matched = [interest_label(item["interest"]) for item in poi["matched_interests"] if item["interest"] in INTERESTS]
            if matched:
                st.caption(f"Matches {', '.join(matched)}")
            sources = {item.get("preference_origin") for item in poi["matched_interests"]}
            source_labels = {"global": "saved global", "trip": "trip preference", "learned": "learned from ratings",
                             "temporary": "for this search"}
            origins = [value for key, value in source_labels.items() if key in sources]
            if origins:
                st.caption("Personalized by " + " · ".join(origins))
            show_evidence(poi)
            rate_recommendation(request, trip_id, poi["poi_id"])
            if st.button("Add to itinerary", key=f'tm_add_recommended_{trip_id}_{poi["poi_id"]}', disabled=not can_save):
                save(poi["poi_id"])
