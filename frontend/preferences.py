from dataclasses import dataclass

import streamlit as st

from frontend.api import APIError


INTERESTS = {
    "nature": ("Nature", "Parks, gardens, and natural landscapes."),
    "beaches": ("Beaches", "Beaches and coastal places."),
    "history_culture": ("History and culture", "Historic sites, heritage, and cultural landmarks."),
    "museums_art": ("Museums and art", "Museums, galleries, and art collections."),
    "food": ("Food and drink", "Food markets, cafés, and places to eat."),
    "nightlife": ("Nightlife", "Bars, clubs, and evening entertainment."),
    "adventure": ("Adventure", "Active outdoor experiences such as rafting or climbing."),
    "shopping": ("Shopping", "Markets, shops, and shopping districts."),
}
GLOBAL = "global"


def interest_label(interest: str) -> str:
    return INTERESTS[interest][0]


@dataclass
class Editor:
    saved: dict[str, int]
    draft: dict[str, int]
    revision: str
    generation: int = 0
    conflict: bool = False

    @property
    def pending(self) -> set[str]:
        return {key for key in INTERESTS if self.saved.get(key) != self.draft.get(key)}

    def patch(self) -> dict:
        pending = self.pending
        return {
            "interests": {key: self.draft[key] for key in INTERESTS if key in pending and key in self.draft},
            "unset_interests": [key for key in INTERESTS if key in pending and key not in self.draft],
        }

    def accept(self, data: dict, *, preserve_edits: bool = False, refresh_widgets: bool = True) -> None:
        latest, revision = data.get("interests"), data.get("updated_at")
        if (not isinstance(latest, dict) or not isinstance(revision, str) or not revision
                or any(key not in INTERESTS or type(weight) is not int or not 0 <= weight <= 5
                       for key, weight in latest.items())):
            raise APIError(502)
        pending = self.pending if preserve_edits else set()
        draft = {key: value for key, value in latest.items() if key not in pending}
        draft.update({key: self.draft[key] for key in pending if key in self.draft})
        if refresh_widgets or draft != self.draft:
            self.generation += 1
        self.saved, self.draft, self.revision = latest.copy(), draft, revision
        self.conflict = False


def editor_key(scope: str) -> str:
    return f"tm_preferences_{scope}"


def invalidate_recommendations() -> None:
    st.session_state.pop("tm_recommendations", None)
    st.session_state.pop("tm_rec_refresh_needed", None)


def pending_preferences(trip_id: str) -> bool:
    for scope in (GLOBAL, trip_id):
        editor = st.session_state.get(editor_key(scope))
        if editor and (editor.pending or editor.conflict):
            return True
    return False


def preferences_path(scope: str) -> str:
    return "/preferences" if scope == GLOBAL else f"/trips/{scope}/preferences"


def load_editor(request, scope: str) -> Editor:
    key = editor_key(scope)
    if key not in st.session_state:
        editor = Editor({}, {}, "")
        editor.accept(request("GET", preferences_path(scope)))
        st.session_state[key] = editor
    return st.session_state[key]


def show_preferences(request, scope: str = GLOBAL, *, editable: bool = True) -> None:
    global_scope = scope == GLOBAL
    title = "Global preferences" if global_scope else "Trip preferences"
    st.subheader(title)
    st.caption("Unset leaves room for learned preferences. Explicit 0 removes the interest boost. "
               "Weights 1 to 5 express increasing interest. Use category exclusions to filter places out.")
    if not global_scope:
        st.caption("Inherit uses your saved global preference. Choosing 0 overrides a global preference for this trip.")
    if not editable:
        st.info("Trip preferences can be changed while the trip is a draft.")
    key = editor_key(scope)
    try:
        editor = load_editor(request, scope)
    except APIError as error:
        st.error(str(error))
        st.button("Retry loading preferences", key=f"{key}_load")
        return

    global_values = None
    if not global_scope:
        try:
            global_values = load_editor(request, GLOBAL).saved
        except APIError as error:
            st.warning(f"Global preferences could not be loaded. {error}")

    absent = "Unset" if global_scope else "Inherit global preference"
    columns = st.columns(2)
    draft = {}
    for index, (interest, (label, help_text)) in enumerate(INTERESTS.items()):
        with columns[index % len(columns)]:
            if editable:
                widget_key = f"{key}_{editor.generation}_{interest}"
                if widget_key not in st.session_state:
                    st.session_state[widget_key] = editor.draft.get(interest)
                weight = st.selectbox(label, [None, *range(6)], format_func=lambda w: absent if w is None else str(w),
                                      key=widget_key, help=help_text)
                if weight is not None:
                    draft[interest] = weight
            else:
                weight = editor.saved.get(interest)
                st.text(f"{label}: {absent if weight is None else weight}", help=help_text)
            if not global_scope:
                if weight is not None:
                    st.caption(f"Effective {weight} · Trip override")
                elif global_values is None:
                    st.caption("Effective weight unavailable · Global preference")
                elif interest in global_values:
                    st.caption(f"Effective {global_values[interest]} · Global preference")
                else:
                    st.caption("Effective 0 · Unspecified")

    if editable:
        editor.draft = draft
    if editor.conflict:
        st.warning("Saved preferences changed. Refresh saved preferences to review the latest values and retry your edits.")
    if editor.pending and not editable:
        st.caption("Pending edits are kept for this session. The values above are saved preferences.")

    primary, secondary, tertiary = st.columns(3)
    save = editable and primary.button(
        f"Save {title.lower()}", key=f"{key}_save", type="primary", disabled=not editor.pending or editor.conflict,
    )
    refresh = secondary.button("Refresh saved preferences", key=f"{key}_refresh")
    discard = editor.pending and tertiary.button("Discard edits", key=f"{key}_discard")
    if editor.pending and editable and not (save or editor.conflict):
        st.caption("You have unsaved changes.")
    try:
        if discard:
            editor.draft = editor.saved.copy()
            editor.generation += 1
            st.rerun()
        if refresh:
            path = preferences_path(scope)
            editor.accept(request("GET", path), preserve_edits=True)
            invalidate_recommendations()
            st.rerun()
        if save and editor.pending and not editor.conflict:
            response = request("PATCH", preferences_path(scope), payload=editor.patch(), if_match=f'"{editor.revision}"',
                               loading="Saving preferences…")
            editor.accept(response, refresh_widgets=False)
            invalidate_recommendations()
            st.success(f"{title} saved.")
    except APIError as error:
        if save and error.status in (409, 412) and error.code in (None, "preference_conflict"):
            editor.conflict = True
            invalidate_recommendations()
            st.rerun()
        st.error(str(error))
