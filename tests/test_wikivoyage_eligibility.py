import pytest

from evaluation.corpus_pilot.eligibility import GEO_FIELDS, decide, disposition, duplicate_summary


def doc(**fields):
    return dict(family="listing",status="ready",reason="prepared",listing_name="Café 東京",
                listing_description="Outdoor seating.",category="eat",text="Café 東京\n\nOutdoor seating.", **{}) | fields


@pytest.mark.parametrize(("fields","expected"),[
    ({},("index_eligible","ready_with_retrieval_text")),
    ({"listing_description":""},("metadata_only","name_only_listing")),
    ({"listing_description":"CAFÉ 東京!"},("metadata_only","description_repeats_listing_name")),
    ({"listing_description":"!!!"},("metadata_only","no_lexical_content")),
    ({"status":"quarantine","reason":"unsupported_template"},("quarantine","unsupported_template")),
    ({"status":"excluded","reason":"navigation"},("excluded","navigation")),
    ({"listing_name":""},("quarantine","missing_meaningful_listing_name")),
    ({"family":"narrative","category":"History","text":"History"},("metadata_only","heading_only_narrative")),
    ({"family":"narrative","category":"History","text":"京都"},("index_eligible","ready_with_retrieval_text")),
])
def test_eligibility(fields,expected):
    assert disposition(doc(**fields))==expected


def test_context_provenance_and_freshness():
    row = {k:"source" for k in ("page_id","section","section_path","occurrence","revision","timestamp","source_url",
                               "snapshot","site","language","license","attribution","raw_sha256","listing_id")}
    row.update(doc(id="one",title="District",scope="district",holdout=True,geonameid=None,geo_disposition="unresolved",
                   catalog_id="poi1",exact_group="same",near_group="same",freshness=["price_fare"],
                   freshness_fields='{"price":"5 EUR"}',text="Price set in 2019."))
    context = dict.fromkeys(GEO_FIELDS) | dict(title="District",scope="district",holdout=True,
                direct_geonameid=None,direct_disposition="unresolved",point_country_codes=["FR"],
                district_parent_settlement={"geonameid":"city"})
    first = decide(row,context)
    second = decide(row | {"id":"two","catalog_id":"poi2"},context)
    assert first["id"]=="one" and first["source_url"]==row["source_url"]
    assert first["geography"]["district_parent_settlement"]=={"geonameid":"city"}
    assert first["geography"]["direct_geonameid"] is None and first["eligibility"]=="index_eligible"
    assert first["freshness"]["source_flags"]==["price_fare"]
    assert first["freshness"]["possible_dated_numerical_claim"]
    assert not first["freshness"]["independently_verified_live"]
    assert duplicate_summary([first,second])["eligible_rows_in_exact_repeated_groups"]==2
    assert duplicate_summary([first,second])["removed"]==0
    with pytest.raises(ValueError,match="Inconsistent page context"):
        decide(row,context | {"holdout":False})

