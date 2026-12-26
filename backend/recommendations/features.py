import json
import re
from enum import StrEnum
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..models import POI
from .preferences import INTERESTS, Interest


LEGACY_MAPPING_VERSION = "catalog-interest-v1"
MAPPING_VERSION = "catalog-interest-v2"
FEATURE_ARTIFACT = "poi_interest_features_v2.parquet"
SECTION_EVIDENCE_STATUS = "source_section_classification"

# Catalog categories and typed listing values observed in integrated_pois_v4.
CATEGORY_INTEREST = {
    "nature": Interest.NATURE,
    "food_drink": Interest.FOOD,
    "nightlife": Interest.NIGHTLIFE,
    "shopping": Interest.SHOPPING,
}
WIKIVOYAGE_CATEGORY = {
    "see": "sightseeing", "do": "activities", "sleep": "accommodation",
    "eat": "food_drink", "drink": "nightlife", "buy": "shopping",
}


class FeatureEvidence(BaseModel):
    model_config = ConfigDict(frozen=True)
    provider: Literal["osm", "wikivoyage", "integrated", "curated"]
    field: Literal["primary_category", "travelmind_categories", "listing_type", "travel_category", "curated_label",
                   "section_title"]
    value: str = Field(min_length=1, max_length=100)
    reference: str | None = None

    @model_validator(mode="after")
    def validate_reference(self) -> Self:
        if self.field == "section_title":
            if self.provider != "wikivoyage" or not re.fullmatch(
                r"enwikivoyage:[0-9]+:wv_[0-9]+:wv_section_[0-9]+", self.reference or "",
            ):
                raise ValueError("Section evidence requires a source-qualified listing and section reference.")
        elif self.reference or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", self.value):
            raise ValueError("Expected a normalized catalog classification.")
        return self


class MappedFeature(BaseModel):
    model_config = ConfigDict(frozen=True)
    interest: Interest
    strength: float = Field(strict=True, gt=0, le=1, allow_inf_nan=False)
    evidence: FeatureEvidence


class CatalogCandidate(POI):
    model_config = ConfigDict(frozen=True)
    primary_category: str | None = None
    travelmind_categories: str | None = None
    listing_type: str | None = None
    wikidata: str | None = None  # catalog Wikidata identifier ('' = the snapshot has the column but no identifier; None = no column)
    visit_info: bool | None = None  # the listing carries opening hours or a price (None = the snapshot has neither column)
    section_features: tuple[MappedFeature, ...] = ()


class FeatureStatus(StrEnum):
    MAPPED = "mapped"
    UNMAPPED = "unmapped"
    INSUFFICIENT = "insufficient"


class FeatureProfile(BaseModel):
    model_config = ConfigDict(frozen=True)
    mapping_version: str = MAPPING_VERSION
    features: tuple[MappedFeature, ...] = ()
    status: FeatureStatus = FeatureStatus.INSUFFICIENT
    conflicting_sources: bool = False
    source_metadata_incomplete: bool = False

    @model_validator(mode="after")
    def validate_features(self) -> Self:
        if len({feature.interest for feature in self.features}) != len(self.features):
            raise ValueError("Each interest can occur only once in a feature profile.")
        if bool(self.features) != (self.status == FeatureStatus.MAPPED):
            raise ValueError("Mapped feature status requires positive feature evidence.")
        return self

    @property
    def vector(self) -> tuple[float, ...]:
        values = {feature.interest: feature.strength for feature in self.features}
        return tuple(values.get(interest, 0.0) for interest in INTERESTS)


def category_key(value: str | None) -> str:
    return (value or "").strip().lower()


def _osm_categories(encoded: str | None) -> tuple[list[str], bool]:
    if not encoded:
        return [], False
    try:
        values = json.loads(encoded)
    except (ValueError, RecursionError):
        return [], True
    if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
        return [], True
    return sorted({category_key(value) for value in values if value.strip()}), False


def map_features(candidate: CatalogCandidate, *, mapping_version: str = MAPPING_VERSION) -> FeatureProfile:
    """Map structured labels with OSM precedence for provisional matched rows."""
    if mapping_version not in {LEGACY_MAPPING_VERSION, MAPPING_VERSION}:
        raise ValueError("Unknown feature mapping version.")
    legacy = mapping_version == LEGACY_MAPPING_VERSION
    has_osm = candidate.source_type in {"osm_only", "matched"} and bool((candidate.osm_source_id or "").strip())
    has_wv = candidate.source_type in {"wikivoyage_only", "matched"} and bool((candidate.wv_source_id or "").strip())
    primary = category_key(candidate.primary_category) if has_osm else ""
    osm_categories, malformed = _osm_categories(candidate.travelmind_categories) if has_osm else ([], False)
    listing = category_key(candidate.listing_type) if has_wv else ""
    broad = category_key(candidate.category)
    osm_labels = set(osm_categories)
    if primary:
        osm_labels.add(primary)
    wv_category = WIKIVOYAGE_CATEGORY.get(listing)
    conflict = bool(osm_labels and wv_category and wv_category not in osm_labels)
    incomplete = malformed or (
        candidate.source_type in {"osm_only", "matched"} and not (has_osm and osm_labels)
        or candidate.source_type in {"wikivoyage_only", "matched"} and not (has_wv and listing)
        or not (has_osm or has_wv)
    )

    features_by_interest: dict[Interest, MappedFeature] = {}
    if osm_labels:
        for label in sorted(osm_labels):
            if label in CATEGORY_INTEREST:
                interest = CATEGORY_INTEREST[label]
                features_by_interest[interest] = MappedFeature(interest=interest, strength=0.75, evidence=FeatureEvidence(
                    provider="osm", field="primary_category" if label == primary else "travelmind_categories", value=label,
                ))
    elif wv_category in CATEGORY_INTEREST and (legacy or listing != "drink"):
        interest = CATEGORY_INTEREST[wv_category]
        features_by_interest[interest] = MappedFeature(interest=interest, strength=0.9, evidence=FeatureEvidence(
            provider="wikivoyage", field="listing_type", value=listing,
        ))
    elif not wv_category and broad in CATEGORY_INTEREST and (legacy or broad != "nightlife"):
        interest = CATEGORY_INTEREST[broad]
        features_by_interest[interest] = MappedFeature(interest=interest, strength=0.55, evidence=FeatureEvidence(
            provider="integrated", field="travel_category", value=broad,
        ))
    if (not legacy and has_wv and candidate.source_type == "wikivoyage_only"
        and candidate.poi_id == f"wv:{candidate.wv_source_id}"):
        sections = {feature for feature in candidate.section_features
                    if feature.evidence.field == "section_title"
                    and feature.evidence.reference.split(":")[2] == candidate.wv_source_id}
        if len({feature.evidence.reference for feature in sections}) > 1:
            conflict = True
        else:
            for interest in INTERESTS:
                matching = {feature for feature in sections if feature.interest == interest}
                if len(matching) == 1:
                    features_by_interest[interest] = next(iter(matching))
                elif matching:
                    conflict = True
    features = tuple(features_by_interest[interest] for interest in INTERESTS if interest in features_by_interest)
    status = FeatureStatus.INSUFFICIENT
    if features:
        status = FeatureStatus.MAPPED
    elif osm_labels or listing or broad:
        status = FeatureStatus.UNMAPPED
    return FeatureProfile(
        mapping_version=mapping_version, features=features, status=status, conflicting_sources=conflict,
        source_metadata_incomplete=incomplete,
    )
