"""Local aggregate measurements. SQL identifiers below are fixed audit fields."""

import duckdb


def rows(db, sql):
    cursor = db.execute(sql)
    names = [col[0] for col in cursor.description]
    return [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]


def one(db, sql):
    return rows(db, sql)[0]


def schema(db, name):
    fields = db.table(name).columns
    types = db.table(name).types
    total = db.table(name).count("*").fetchone()[0]
    expressions = []
    for col, dtype in zip(fields, types, strict=True):
        expressions.append(f'count(*) - count("{col}")')
        if str(dtype) == "VARCHAR":
            expressions.append(f"""count(*) filter (where "{col}" = '')""")
    values = iter(db.execute(f"select {', '.join(expressions)} from {name}").fetchone())
    columns = {}
    for col, dtype in zip(fields, types, strict=True):
        missing = next(values)
        columns[col] = {"type": str(dtype), "null": missing, "null_pct": round(100 * missing / total, 4)}
        if str(dtype) == "VARCHAR":
            columns[col]["empty_string"] = next(values)
    return {"rows": total, "columns": columns}


def text_profile(db, table, field):
    # Text lengths are Unicode code points. Blank and NULL are distinct in the input.
    measures = r"""
        count(*) filter(where x is null) as nulls,
        count(*) filter(where x='') as empty,
        count(*) filter(where x<>'' and regexp_full_match(x,'\s+')) whitespace_only,
        count(*) filter(where n between 1 and 39) short_1_to_39,
        count(*) filter(where n>10000) over_10000,
        count(*) filter(where n>0) nonempty,
        sum(n) chars, sum(octet_length(encode(x))) utf8_bytes,
        quantile_disc(n,[0,0.25,0.5,0.75,0.9,0.95,0.99,1]) length_quantiles,
        count(*) filter(where contains(x,'s')) with_lower_s,
        count(*) filter(where regexp_matches(x,'\[\[|\]\]')) wikilink_delimiters,
        count(*) filter(where regexp_matches(x,'\{\{|\}\}')) template_delimiters,
        count(*) filter(where regexp_matches(x,'(?i)<[/!]?[a-z][^>]{0,150}>')) html_like,
        count(*) filter(where regexp_matches(x,'(?i)</?[a-z][^<>]{0,80}$')) possible_unclosed_tag_at_end,
        count(*) filter(where regexp_matches(x,'(?i)&(nbsp|amp|quot|lt|gt|#[0-9]+);')) entity_like,
        count(*) filter(where regexp_matches(x,'(?i)(thumb|thumbnail|upright)\|')) media_options,
        count(*) filter(where regexp_matches(x,'(?i)\{\{\s*(pagebanner|mapframe|mapshape|ispartof|geo)\s*[|}]')) navigation_template,
        count(*) filter(where contains(x,'�')) replacement_char,
        count(*) filter(where regexp_matches(x,'Ã[^\x00-\x7f]|Â[^\x00-\x7f]|â€')) mojibake_proxy,
        count(*) filter(where regexp_matches(x,'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]')) control_chars,
        count(*) filter(where regexp_matches(x,'[\p{Han}\p{Cyrillic}\p{Arabic}\p{Thai}]')) selected_nonlatin_script
    """
    report = one(db, f"select {measures} from (select {field} x, length({field}) n from {table})")
    # Fixed-length digests keep the exact-content grouping independent of prose length.
    report.update(one(db, f"""select count(*) unique_nonempty_text, sum(k-1) duplicate_excess,
        sum(k) filter(where k>1) rows_in_duplicate_groups from (
        select sha256({field}), count(*) k from {table} where {field}<>'' group by 1)"""))
    return report


def near_duplicates(db, table, field):
    # Count distinct nonidentical strings differing only in case, punctuation or spacing.
    return one(db, fr"""with fingerprints as (
        select sha256(regexp_replace(lower({field}),'[^\pL\pN]+','','g')) norm,
               sha256({field}) original from {table} where length({field})>=40
    ), groups as (select norm,count(distinct original) variants,count(*) records
                  from fingerprints group by norm having variants>1)
    select count(*) groups_with_variants, sum(records) rows_with_variants from groups""")


def s_check(db, table, raw, clean):
    return one(db, fr"""with t as (select {raw} r, {clean} c,
        trim(regexp_replace({raw},'\s+',' ','g')) plain,
        not regexp_matches({raw},'[\[\]{{}}<>&'']|https?://') as basic_text from {table})
        select count(*) filter(where contains(r,'s')) raw_contains_s,
        count(*) filter(where contains(c,'s')) clean_contains_s,
        count(*) filter(where contains(r,'s') and c=plain) s_retained_text_unchanged,
        count(*) filter(where basic_text and contains(r,'s') and c=plain) simple_s_text_unchanged,
        count(*) filter(where basic_text and contains(r,'s')) simple_s_total,
        count(*) filter(where basic_text and contains(r,'s') and c<>'' and
            (c=trim(replace(plain,'s','')) or c=trim(regexp_replace(plain,'s+',' ','g')))) simple_s_bug_nonempty,
        count(*) filter(where contains(r,'s') and c<>'' and not contains(c,'s')) lost_all_s_nonempty,
        count(*) filter(where contains(r,'s') and c<>plain and c=trim(regexp_replace(plain,'s+',' ','g')))
            equals_literal_s_bug,
        count(*) filter(where r<>'' and c='') became_empty from t""")


def profile(db, files):
    schema_profiles = {t: schema(db, t) for t in files}
    text_fields = {"articles": ["text_raw"], "sections": ["text_raw", "text_clean"],
                   "listings": ["description_raw", "description_clean"], "extras": ["description_raw"],
                   "catalog": ["description"]}
    return {"duckdb_version": duckdb.__version__, "schema": schema_profiles,
            "text": {f"{t}.{f}": text_profile(db, t, f) for t, fields in text_fields.items() for f in fields},
            "near_duplicate": {t: near_duplicates(db, t, f) for t, f in
                               [("listings", "description_clean"), ("sections", "text_clean")]},
            "s_check": {key: s_check(db, t, raw, clean) for key, t, raw, clean in
                        [("sections", "sections", "text_raw", "text_clean"),
                         ("listings", "listings", "description_raw", "description_clean"),
                         ("listing_names", "listings", "name", "name_clean")]}}


def relationships(db):
    result = {}
    keys = {"articles": "article_id", "sections": "section_id", "listings": "listing_id",
            "extras": "template_id", "places": "geonameid", "catalog": "poi_id", "features": "(poi_id,interest)"}
    result["keys"] = {t: one(db, f"select count(*) n, count(distinct {k}) unique_keys from {t}")
                      for t, k in keys.items()}
    result["child_links"] = {t: one(db, f"""select count(distinct x.article_id) parents,
        count(*) filter(where a.article_id is null) missing_parent,
        count(*) filter(where x.article_title is distinct from a.article_title) title_mismatch
        from {t} x left join articles a using(article_id)""") for t in ["sections", "listings", "extras"]}
    result["catalog_join"] = one(db, """select count(*) n,
        count(distinct c.wv_source_id) linked_ids, count(*) filter(where l.listing_id is null) orphan_catalog_wv,
        count(*) filter(where c.article_id is distinct from l.article_id) parent_mismatch,
        count(*) filter(where c.description is distinct from l.description_clean) text_mismatch,
        count(*) filter(where c.article_title is distinct from l.article_title) title_mismatch,
        count(*) filter(where c.listing_type is distinct from l.listing_type) kind_mismatch,
        (select count(*) from listings l anti join catalog c on c.wv_source_id=l.listing_id) orphan_listing
        from catalog c left join listings l on c.wv_source_id=l.listing_id where c.wv_source_id is not null""")
    result["feature_join"] = one(db, """select count(*) n, count(distinct f.poi_id) pois,
        count(distinct catalog_sha256) snapshot_count,min(catalog_sha256) embedded_digest,
        count(*) filter(where c.poi_id is null or l.listing_id is null or s.section_id is null
        or c.article_id<>f.article_id or l.article_id<>f.article_id or s.article_id<>f.article_id
        or c.wv_source_id<>f.wv_source_id) inconsistent_link from features f left join catalog c using(poi_id)
        left join listings l on l.listing_id=f.wv_source_id
        left join sections s on s.section_id=split_part(f.evidence_ref,':',4)""")
    result["geography"] = one(db, """select count(c.geonameid) official_id, count(c.city) city,
        count(c.geo_candidate_geonameid) nearby_candidate, count(c.country_iso2_for_use) usable_country,
        count(distinct c.country_iso2_for_use) countries,
        count(*) filter(where c.geo_candidate_geonameid is not null and (g.geonameid is null or
        g.country_code is distinct from c.geo_candidate_country_code)) invalid_candidate,
        count(*) filter(where c.wv_source_id is not null and c.geo_candidate_geonameid is not null) wv_candidate,
        count(*) filter(where c.wv_source_id is not null and c.country_iso2_for_use is not null) wv_country
        from catalog c left join places g on g.geonameid=c.geo_candidate_geonameid""")
    result["title_ambiguity"] = rows(db, """with candidates as (select a.article_id,count(g.geonameid) n
        from articles a left join places g on lower(a.article_title)=lower(g.name) group by 1)
        select case when n=0 then 'none' when n=1 then 'one' else 'multiple' end matches,count(*) articles
        from candidates group by 1 order by 1""")
    result["paris_named_places"] = rows(db, """select geonameid,country_code,admin1_code
        from places where lower(name)='paris' order by geonameid""")
    result["repeated_heading_paths"] = one(db, """select count(*) groups_repeated,sum(n) rows_in_groups
        from (select article_id,section_path,count(*) n from sections group by 1,2 having n>1)""")
    result["frequencies"] = {f"{t}.{f}": rows(db, f"select {f} as field_value,count(*) n from {t} group by 1 order by n desc,1")
                             for t, f in [("sections","heading_level"), ("listings","listing_type"),
                                          ("extras","template_type"), ("catalog","source_type"),
                                          ("catalog","matching_method"), ("features","interest")]}
    result["common_section_roots"] = rows(db, """select split_part(section_path,' > ',1) root,
        count(*) n, count(*) filter(where rag_eligible) eligible from sections group by 1 order by n desc,1 limit 40""")
    result["section_flags"] = one(db, """select countif(rag_eligible) eligible,countif(became_empty) lost,
        countif(potentially_over_cleaned) overcleaned,count(distinct section_title) titles,
        count(distinct section_path) paths from sections""")
    result["listing_flags"] = one(db, """select countif(rag_eligible) eligible,
        countif(route_eligible) route,countif(valid_coordinates) valid_coords,countif(zero_zero_coordinates) zero_coords,
        countif(potential_duplicate) possible_dupes,countif(over_cleaned_description) overcleaned,
        countif(trim(lastedit)<>'') lastedit,countif(trim(wikidata)<>'') qid from listings""")
    review = r"""with j as (select a.*,c.poi_id catalog_id,
        coalesce(source_description,'') shown, coalesce(description,'') original,
        left(trim(regexp_replace(coalesce(description,''),'s+',' ','g')),600) bad,
        left(trim(regexp_replace(coalesce(description,''),'\s+',' ','g')),600) intended
        from annotations a left join catalog c using(poi_id)) """
    result["review_export"] = one(db, review + """select count(*) pairs,count(distinct poi_id) pois,
        countif(catalog_id is null) unmatched,countif(shown<>'') nonempty,countif(shown=bad) matches_replay,
        countif(shown=bad and bad<>intended) affected,
        count(distinct poi_id) filter(where shown=bad and bad<>intended) affected_pois,
        count(distinct scenario_id) filter(where shown=bad and bad<>intended) affected_scenarios,
        countif(shown=bad and bad<>intended and try_cast(relevance_grade as int) between 0 and 3) affected_graded
        from j""")
    examples = rows(db, review + """select distinct poi_id,original as catalog_snippet,shown as review_snippet
        from j where shown<>intended and length(original) between 25 and 95 order by poi_id limit 4""")
    for example in examples:
        listing, page, raw = db.execute("""select l.listing_id,l.article_id,l.description_raw from listings l
            join (select wv_source_id from catalog where poi_id=?) c on c.wv_source_id=l.listing_id""",
            [example["poi_id"]]).fetchone()
        found = db.execute("select contains(text_raw,?) from articles where article_id=?", [raw,page]).fetchone()[0]
        example.update(listing_id=listing, article_id=page, raw_snippet=raw[:100], raw_literal_in_xml_matched_article=found)
    result["review_examples"] = examples
    result["overlap"] = one(db, """select count(*) listing_text_equal_to_section
        from listings l semi join sections s on s.article_id=l.article_id and sha256(s.text_clean)=sha256(l.description_clean)
        where l.description_clean<>''""")
    for t, f in [("sections","text_clean"),("listings","description_clean")]:
        result[t+"_volume"] = one(db, f"""select count(*) n, count(distinct article_id) parents,
            sum(length({f})) chars, sum(octet_length(encode({f}))) utf8_bytes,
            count(distinct sha256({f})) distinct_texts from {t} where rag_eligible""")
    result["sample_overlap"] = one(db, """with picked as (select article_id, listing_id, description_raw
        from listings where cast(substr(listing_id,4) as bigint)%101=0 and description_raw<>''),
        counts as (select listing_id,countif(contains(s.text_raw,p.description_raw)) hits from picked p
        left join sections s using(article_id) group by 1)
        select count(*) as sampled_listings,countif(hits=0) as absent,countif(hits=1) one_section,countif(hits>1) multiple
        from counts""")
    result["reviewable_narrative_proxy"] = one(db, r"""with candidates as (
        select article_id,text_clean from sections where rag_eligible
        and not potentially_over_cleaned and article_id not in (select article_id from articles where regexp_matches(text_raw,
        '(?i)\{\{\s*(disamb|disambig|disambiguation)\s*[|}]')) and not regexp_matches(text_clean,
        '(?i)(thumb|thumbnail|upright)\||\{\{|\}\}|\[\[|\]\]|�')
    ) select count(*) sections,count(distinct article_id) parents,sum(length(text_clean)) chars,
        sum(octet_length(encode(text_clean))) utf8_bytes,count(distinct sha256(text_clean)) distinct_texts
        from candidates""")
    return result


def details(db):
    length_checks = (
        ("articles", "text_raw", "text_length"),
        ("sections", "text_raw", "raw_length"),
        ("sections", "text_clean", "clean_length"),
        ("listings", "description_raw", "description_raw_length"),
        ("listings", "description_clean", "description_clean_length"),
    )
    return {
        "length_inconsistencies": {f"{table}.{field}": db.execute(f"""
            select count(*) from {table} where length({field}) is distinct from {stored}
            """).fetchone()[0] for table, field, stored in length_checks},
        "occurrence_id_range": {table: one(db, f"""select min({key}) first_id,max({key}) last_id,
            count(*) filter(where not regexp_full_match({key},'{prefix}[0-9]{{7}}')) malformed
            from {table}""") for table, key, prefix in (
                ("sections", "section_id", "wv_section_"), ("listings", "listing_id", "wv_"),
                ("extras", "template_id", "wv_extra_"),
            )},
        "lastedit_screen": one(db, r"""select countif(trim(lastedit)<>'') nonblank,
            countif(regexp_full_match(lastedit,'[0-9]{4}-[0-9]{2}-[0-9]{2}')) iso_shape,
            countif(regexp_full_match(lastedit,'[0-9]{2}-[0-9]{2}-[0-9]{4}')) day_month_shape,
            countif(try_cast(lastedit as date) between date '1900-01-01' and date '2026-11-01') iso_parseable_in_range,
            countif(trim(hours)<>'') as with_hours,countif(trim(price)<>'') as with_price,
            countif(trim(url)<>'') as with_urls
            from listings"""),
        "lost_sections_screen": one(db, r"""select count(*) lost,
            countif(regexp_matches(text_raw,'(?i)\{\{\s*(see|do|eat|drink|sleep|buy|listing)\s*\|')) standard_listing_like,
            countif(regexp_matches(text_raw,'(?i)\{\{\s*(go|marker|event)\s*\|')) extra_template_like
            from sections where became_empty"""),
        "unrepaired_examples": rows(db, """select section_id,article_id,section_path,left(text_raw,148) raw_prefix,
            left(text_clean,148) clean_prefix from sections where section_id in ('wv_section_0000001','wv_section_0000017')
            order by section_id"""),
        "named_places": rows(db, """select geonameid,name,country_code,admin1_code
            from places where geonameid in ('3169070','1609350','2988507','5856195','5416005') order by geonameid"""),
        "matching_country_and_geoname_status": rows(db, """select geo_candidate_status,count(*) n,
            count(wv_source_id) wv,count(country_iso2_for_use) usable_country from catalog group by 1 order by n desc"""),
        "extra_coordinates_and_json": one(db, """select countif(valid_coordinates) has_valid_flag,
            countif(valid_coordinates and latitude=0 and longitude=0) zero_sentinel,
            countif(not json_valid(fields_json)) bad_json from extras"""),
    }
