"""Offline R3 eligibility and evidence policy for prepared pilot records."""
from collections import Counter
import re
import unicodedata


def words(text):
    return re.findall(r"[^\W_]+", unicodedata.normalize("NFKC",text or "").casefold())


def disposition(row):
    status = row["status"]
    if status in {"excluded","quarantine"}:
        return status, row["reason"]
    if status!="ready":
        raise ValueError(f"Unknown preparation status: {status}")
    if row["family"]=="listing":
        name,description = words(row["listing_name"]),words(row["listing_description"])
        if not any(any(c.isalpha() for c in token) for token in name):
            return "quarantine","missing_meaningful_listing_name"
        if not (row["listing_description"] or "").strip():
            return "metadata_only","name_only_listing"
        if description==name:
            return "metadata_only","description_repeats_listing_name"
        meaningful = description
    elif row["family"]=="narrative":
        meaningful = words(row["text"])
        if meaningful==words(row["category"]) and meaningful:
            return "metadata_only","heading_only_narrative"
    else:
        raise ValueError(f"Unknown document family: {row['family']}")
    if not any(any(c.isalpha() for c in token) for token in meaningful):
        return "metadata_only","no_lexical_content"
    return "index_eligible","ready_with_retrieval_text"


GEO_FIELDS = ("scope","direct_geonameid","direct_disposition","direct_diagnosis","source_coordinates",
              "point_country_codes","country_claims","country_context_code","country_context_disposition",
              "country_conflict","parent_page_relationships","district_parent_settlement",
              "district_parent_settlement_candidates")


def decide(row, context):
    if (row["title"],row["scope"],row["holdout"],row["geonameid"],row["geo_disposition"]) != (
        context["title"],context["scope"],context["holdout"],context["direct_geonameid"],context["direct_disposition"]
    ):
        raise ValueError(f"Inconsistent page context: {row['id']}")
    state,reason = disposition(row)
    dated = bool(re.search(r"\b(?:18|19|20)\d{2}\b",row["text"]))
    return {
        **{key:row[key] for key in ("id","family","page_id","title","section","section_path","occurrence","revision",
               "timestamp","source_url","snapshot","site","language","license","attribution","raw_sha256","holdout",
               "listing_id","catalog_id","exact_group","near_group")},
        "preparation_status":row["status"],"preparation_reason":row["reason"],"eligibility":state,"reason":reason,
        "geography":{key:context[key] for key in GEO_FIELDS},
        "freshness":{
            "source_flags":row["freshness"],"source_fields":row["freshness_fields"],
            "possible_dated_numerical_claim":dated,
            "content_class":"potentially_mixed_or_sensitive" if row["freshness"] or dated
            else "no_signal_detected",
            "current_claim_policy":"independent_current_evidence_required",
            "snapshot_evidence":True,"independently_verified_live":False,
        },
    }


def duplicate_summary(decisions):
    exact = Counter(d["exact_group"] for d in decisions if d["exact_group"])
    near = Counter(d["near_group"] for d in decisions if d["near_group"])
    eligible = Counter(d["exact_group"] for d in decisions if d["eligibility"]=="index_eligible")
    return dict(exact_repeated_groups=sum(n>1 for n in exact.values()),
                exact_rows_in_repeated_groups=sum(n for n in exact.values() if n>1),
                near_hash_repeated_groups=sum(n>1 for n in near.values()),
                eligible_exact_repeated_groups=sum(n>1 for n in eligible.values()),
                eligible_rows_in_exact_repeated_groups=sum(n for n in eligible.values() if n>1),
                removed=0,policy="retain_occurrences_and_group_for_review")

