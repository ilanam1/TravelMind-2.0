from datetime import date, datetime

import streamlit as st


def apply_theme() -> None:
    st.html("""
        <style>
        [data-testid="stMainBlockContainer"] {max-width: 78rem; padding-top: 2.5rem;}
        [data-testid="stHeading"] h1 {letter-spacing: -.045em; font-weight: 750;}
        [data-testid="stHeading"] h2, [data-testid="stHeading"] h3 {letter-spacing: -.025em;}
        [data-testid="stSidebar"] {border-right: 1px solid #dce4db;}
        [data-testid="stAppDeployButton"] {display: none;}
        [data-testid="stVerticalBlockBorderWrapper"] {border-radius: 1rem;}
        [data-testid="stChatMessage"] {border: 1px solid #dfe6df; border-radius: .95rem;}
        [data-testid="stText"] {white-space: pre-wrap; overflow-wrap: anywhere; unicode-bidi: plaintext;}
        [data-testid="stText"] * {white-space: inherit;}
        [data-testid="stRadio"] [role="radiogroup"] {flex-wrap: wrap; row-gap: .45rem;}
        button:focus-visible, a:focus-visible {outline: 2px solid #116a59; outline-offset: 3px;}
        .st-key-tm_trip_header, .st-key-tm_auth_intro {
            background: #e7efe7; border-radius: 1.1rem; padding: 1.35rem 1.55rem;
            border: 1px solid #d1dfd4; border-left: .34rem solid #116a59;
        }
        .st-key-tm_trip_header [data-testid="stText"] {font-size: 1.12rem; font-weight: 650;}
        @media (max-width: 680px) {
            [data-testid="stMainBlockContainer"] {padding-top: 1.4rem;}
            .st-key-tm_trip_header, .st-key-tm_auth_intro {padding: 1rem;}
        }
        </style>
    """)


def day_label(value: str | None) -> str:
    if not value:
        return "Date unavailable"
    try:
        day = date.fromisoformat(value)
    except ValueError:
        return "Date unavailable"
    return f"{day.day} {day:%b %Y}"


def timestamp_label(value: str) -> str:
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError:
        return "Time unavailable"
    zone = stamp.strftime("%Z") or stamp.strftime("%z")
    return f"{stamp.day} {stamp:%b %Y at %H:%M} {zone}".strip()
