"""Conservative content-eligibility policy and freshness classification (Stage 6.23B).

Decisions use **structured chunk metadata only** (the article section path and the listing category recorded by the
accepted corpus preparation), never names. A landmark whose name contains "Hotel" is therefore kept when it sits under
See/Do/Understand, and a hotel listed under Sleep is dropped.

Evidence for each rule (read-only profile of the 664,983 accepted chunks, Stage 6.23B):

* Accommodation: top-level section ``Sleep`` holds 77,481 chunks (77,485 incl. four others); listing family category
  ``sleep`` 64,098. The Stage 6.20 product rule is that accommodation is never recommended.
* Excursions: top-level ``Go next`` (898), ``Nearby`` (631), ``Get out`` (1) describe *other* places. The accepted blind
  evaluation (``STAGE_6_6B_2_R3_BLIND_FINAL_EVALUATION_REPORT.md``) recorded excursions outside Cairo as wrong-location
  results in Cairo guide queries.

Freshness is never a reason to drop a passage (history and time-sensitive details coexist in one passage). It is
reported so that a future answer layer can refuse to present snapshot prices/hours as current.
"""

from dataclasses import dataclass

ACCOMMODATION_SECTIONS = frozenset({"sleep"})
EXCURSION_SECTIONS = frozenset({"go next", "get out", "nearby"})
HISTORY_CULTURE_SECTIONS = frozenset({"understand", "respect", "learn", "talk", "history", "culture"})
TRANSPORT_SECTIONS = frozenset({"get in", "get around", "get in and around", "ground transportation", "drive", "walk"})
OVERVIEW_SECTIONS = frozenset({"introduction", "see and do", "go"})
NO_SIGNAL = "no_signal_detected"


@dataclass(frozen=True)
class Policy:
    exclude_accommodation: bool = True
    exclude_excursion_sections: bool = True


def top_section(section_path: str | None) -> str:
    return (section_path or "").split(" > ", 1)[0].strip().casefold()


def exclusion_reason(section_path: str | None, family: str | None, category: str | None, policy: Policy) -> str | None:
    """Why a chunk is not eligible for general destination knowledge, or None when it is eligible."""
    top = top_section(section_path)
    if policy.exclude_accommodation and (top in ACCOMMODATION_SECTIONS or
                                         (family == "listing" and (category or "").casefold() == "sleep")):
        return "accommodation"
    if policy.exclude_excursion_sections and top in EXCURSION_SECTIONS:
        return "excursion_section"
    return None


def content_kind(section_path: str | None, family: str | None) -> str:
    top = top_section(section_path)
    if family == "listing":
        return "listing"
    if top in HISTORY_CULTURE_SECTIONS or "history" in (section_path or "").casefold():
        return "history_culture"
    if top in TRANSPORT_SECTIONS:
        return "practical_transport"
    if top in OVERVIEW_SECTIONS:
        return "destination_overview"
    return "practical_other"


def freshness_view(raw: dict | None, revision: str, timestamp: str | None) -> dict:
    """Map the accepted per-chunk freshness record to the contract. A missing record is ``unknown``, never "safe"."""
    if not raw:
        return dict(time_sensitivity="unknown", snapshot_revision=revision, snapshot_timestamp=timestamp)
    flags = tuple(raw.get("source_flags") or ())
    dated = bool(raw.get("possible_dated_numerical_claim"))
    content = raw.get("content_class")
    sensitive = bool(flags) or dated or (content not in (None, NO_SIGNAL))
    return dict(time_sensitivity="possibly_time_sensitive" if sensitive else NO_SIGNAL, flags=flags,
                possible_dated_numeric_claim=dated, current_claim_policy=raw.get("current_claim_policy"),
                snapshot_revision=revision, snapshot_timestamp=timestamp)
