BEGIN;

-- Keep existing receipts valid. Only replan receipts carry a reviewed-content digest.
ALTER TABLE travelmind_internal.planning_approval_receipts
    ADD COLUMN review_sha256 text CHECK (review_sha256 ~ '^[a-f0-9]{64}$');

-- Retain the existing planning fingerprint and add the saved facts used by replan previews.
CREATE OR REPLACE FUNCTION travelmind_internal.planning_state_v1(p_user_id uuid, p_trip_id uuid, p_keys jsonb)
RETURNS jsonb LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp AS $$
    WITH owned AS (
        SELECT t.updated_at AS trip_revision, u.updated_at AS global_revision,
               to_jsonb(t) AS trip, u.interests AS interests
        FROM public.trips t JOIN public.user_preferences u ON u.user_id = t.user_id
        WHERE t.id = p_trip_id AND t.user_id = p_user_id
    ), identities AS (
        SELECT coalesce(jsonb_agg(
            jsonb_build_object('poi_id', k.poi_id, 'anchor_id', k.anchor_id, 'effective_id', resolved.effective,
                               'source_effective_id', travelmind_internal.effective_poi_id(s.poi_id),
                               'source_version', s.identity_key_version, 'known', c.id IS NOT NULL,
                               'observations', facts.result)
            ORDER BY k.poi_id), '[]'::jsonb) AS info
        FROM owned
        CROSS JOIN LATERAL jsonb_to_recordset(p_keys) k(poi_id text, anchor_id uuid, source_name text, source_record_id text)
        CROSS JOIN LATERAL (SELECT travelmind_internal.effective_poi_id(k.anchor_id) AS effective) resolved
        LEFT JOIN public.poi_catalog c ON c.id = resolved.effective
        LEFT JOIN public.poi_sources s ON (s.source_name, s.source_record_id) = (k.source_name, k.source_record_id)
        CROSS JOIN LATERAL (
            SELECT coalesce(jsonb_agg(to_jsonb(item) - 'raw_value'
                ORDER BY item.fact_key, item.source_ref, item.observation_ref), '[]'::jsonb) AS result
            FROM (
                SELECT o.* FROM public.poi_operational_observations o
                WHERE o.poi_id = c.id AND o.scope_key = 'default' AND o.fact_key IN ('opening_hours', 'visit_duration')
                ORDER BY o.fact_key, o.source_ref, o.observation_ref LIMIT 101
            ) item
        ) facts
    )
    SELECT jsonb_build_object(
        'trip_revision', trip_revision, 'global_revision', global_revision, 'identities', info,
        'fingerprint', encode(sha256(convert_to(jsonb_build_object(
            'trip', trip, 'global_revision', global_revision, 'interests', interests, 'identities', info,
            'days', (SELECT jsonb_agg(to_jsonb(d) ORDER BY d.id) FROM public.trip_days d WHERE d.trip_id = p_trip_id),
            'versions', (SELECT jsonb_agg(to_jsonb(v) - 'plan_snapshot' ORDER BY v.id)
                         FROM public.itinerary_versions v WHERE v.trip_id = p_trip_id),
            'destinations', (SELECT jsonb_agg(to_jsonb(d) ORDER BY d.id)
                             FROM public.trip_destinations d WHERE d.trip_id = p_trip_id),
            'active_snapshot', (SELECT v.plan_snapshot FROM public.itinerary_versions v
                                WHERE v.trip_id = p_trip_id AND v.status = 'active'),
            'active_poi_redirects', (
                SELECT jsonb_agg(travelmind_internal.effective_poi_id(i.poi_id) ORDER BY i.id)
                FROM public.itinerary_items i JOIN public.itinerary_versions v ON v.id = i.version_id
                WHERE v.trip_id = p_trip_id AND v.status = 'active'
            ),
            'items', (SELECT jsonb_agg(to_jsonb(i) ORDER BY i.id) FROM public.itinerary_items i WHERE i.trip_id = p_trip_id)
        )::text, 'UTF8')), 'hex')
    ) FROM owned CROSS JOIN identities;
$$;

CREATE FUNCTION travelmind_internal.planning_receipt_v2(
    p_trip_id uuid, p_proposal_id uuid, p_input_sha256 text, p_key uuid, p_review_sha256 text
) RETURNS jsonb LANGUAGE plpgsql VOLATILE SET search_path = pg_catalog, pg_temp AS $$
DECLARE receipt travelmind_internal.planning_approval_receipts%ROWTYPE;
BEGIN
    SELECT r.* INTO receipt FROM travelmind_internal.planning_approval_receipts r
    WHERE r.trip_id = p_trip_id AND r.idempotency_key = p_key;
    IF FOUND AND (receipt.proposal_id, receipt.input_sha256, receipt.review_sha256)
        IS DISTINCT FROM (p_proposal_id, p_input_sha256, p_review_sha256) THEN
        RAISE EXCEPTION 'Approval key already used' USING ERRCODE = 'TM011';
    END IF;
    IF NOT FOUND THEN
        SELECT r.* INTO receipt FROM travelmind_internal.planning_approval_receipts r
        WHERE r.trip_id = p_trip_id AND r.proposal_id = p_proposal_id ORDER BY r.idempotency_key LIMIT 1;
        IF NOT FOUND THEN RETURN NULL; END IF;
        IF (receipt.input_sha256, receipt.review_sha256) IS DISTINCT FROM (p_input_sha256, p_review_sha256) THEN
            RAISE EXCEPTION 'Approval fingerprint mismatch' USING ERRCODE = 'TM011';
        END IF;
        INSERT INTO travelmind_internal.planning_approval_receipts (
            trip_id, idempotency_key, proposal_id, input_sha256, version_id, identity_sync, review_sha256
        ) VALUES (p_trip_id, p_key, p_proposal_id, p_input_sha256, receipt.version_id, receipt.identity_sync, receipt.review_sha256);
    END IF;
    RETURN jsonb_build_object('version_id', receipt.version_id, 'identities', receipt.identity_sync, 'replayed', true);
END;
$$;

REVOKE ALL ON FUNCTION travelmind_internal.planning_receipt_v2(uuid, uuid, text, uuid, text)
    FROM PUBLIC, anon, authenticated, service_role;

CREATE OR REPLACE FUNCTION travelmind_internal.planning_receipt_v1(
    p_trip_id uuid, p_proposal_id uuid, p_input_sha256 text, p_key uuid
) RETURNS jsonb LANGUAGE sql VOLATILE SET search_path = pg_catalog, pg_temp AS $$
    SELECT travelmind_internal.planning_receipt_v2(p_trip_id, p_proposal_id, p_input_sha256, p_key, NULL)
$$;

CREATE FUNCTION public.read_replan_receipt_v2(
    p_user_id uuid, p_trip_id uuid, p_proposal_id uuid, p_input_sha256 text, p_key uuid, p_review_sha256 text
) RETURNS jsonb LANGUAGE plpgsql VOLATILE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp SET row_security = off SET lock_timeout = '3s' AS $$
BEGIN
    PERFORM 1 FROM public.trips t WHERE t.id = p_trip_id AND t.user_id = p_user_id FOR UPDATE;
    IF NOT FOUND THEN RAISE EXCEPTION 'Owned trip not found' USING ERRCODE = '42501'; END IF;
    RETURN travelmind_internal.planning_receipt_v2(p_trip_id, p_proposal_id, p_input_sha256, p_key, p_review_sha256);
END;
$$;

-- Both public entry points use the same locked version-transition transaction.
CREATE FUNCTION travelmind_internal.approve_planning_proposal_v2(
    p_user_id uuid, p_trip_id uuid, p_proposal_id uuid, p_input_sha256 text, p_key uuid,
    p_fingerprint text, p_approve_before timestamptz, p_keys jsonb, p_snapshot jsonb, p_promotions jsonb,
    p_review_sha256 text, p_baseline jsonb
) RETURNS jsonb LANGUAGE plpgsql VOLATILE
SET search_path = pg_catalog, pg_temp SET row_security = off SET lock_timeout = '3s' SET timezone = 'UTC' AS $$
DECLARE
    owned public.trips%ROWTYPE;
    state jsonb;
    replay jsonb;
    version uuid;
    day_id uuid;
    day_date date;
    day_index integer;
    day_record jsonb;
    visit jsonb;
    incoming jsonb;
    promotion jsonb;
    pos integer;
    start_min integer;
    end_min integer;
    travel_min integer;
    proposal jsonb := p_snapshot->'proposal';
    selected_id text;
    effective_id uuid;
    synced jsonb := '[]'::jsonb;
    used uuid[] := ARRAY[]::uuid[];
BEGIN
    SELECT t.* INTO owned FROM public.trips t WHERE t.id = p_trip_id AND t.user_id = p_user_id FOR UPDATE;
    IF NOT FOUND THEN RAISE EXCEPTION 'Owned trip not found' USING ERRCODE = '42501'; END IF;
    IF (p_review_sha256 IS NULL) <> (p_baseline IS NULL)
        OR (p_review_sha256 IS NOT NULL AND (
            p_review_sha256 !~ '^[a-f0-9]{64}$' OR jsonb_typeof(p_baseline) IS DISTINCT FROM 'object'
        ))
    THEN RAISE EXCEPTION 'Invalid server review binding' USING ERRCODE = '22023'; END IF;
    replay := travelmind_internal.planning_receipt_v2(p_trip_id, p_proposal_id, p_input_sha256, p_key, p_review_sha256);
    IF replay IS NOT NULL THEN RETURN replay; END IF;
    IF (owned.status NOT IN ('draft', 'planning') AND (owned.status <> 'active' OR p_baseline IS NULL))
        OR owned.start_date IS NULL OR owned.end_date IS NULL
        OR NOT isfinite(owned.start_date) OR NOT isfinite(owned.end_date)
    THEN RAISE EXCEPTION 'Trip unavailable for planning' USING ERRCODE = 'TM010'; END IF;

    IF jsonb_typeof(p_keys) IS DISTINCT FROM 'array' OR jsonb_array_length(p_keys) > 160
        OR jsonb_typeof(p_promotions) IS DISTINCT FROM 'array' OR jsonb_array_length(p_promotions) NOT BETWEEN 1 AND 60
        OR jsonb_typeof(proposal->'schedules') IS DISTINCT FROM 'array'
        OR jsonb_array_length(proposal->'schedules') NOT BETWEEN 1 AND 14
        OR proposal->>'trip_id' IS DISTINCT FROM p_trip_id::text
        OR proposal->>'proposal_id' IS DISTINCT FROM p_proposal_id::text
        OR proposal->>'input_sha256' IS DISTINCT FROM p_input_sha256
        OR proposal->>'outcome' IS NULL OR proposal->>'outcome' NOT IN ('feasible','feasible_under_assumptions','provisional')
        OR (p_baseline IS NOT NULL AND proposal->>'outcome' <> 'feasible'
            AND p_snapshot->'acknowledged_assumptions' IS DISTINCT FROM 'true'::jsonb)
        OR octet_length(p_snapshot::text) > 1048576
    THEN RAISE EXCEPTION 'Invalid server proposal' USING ERRCODE = '22023'; END IF;

    -- Same trip -> version -> day -> identity order as the manual writers.
    PERFORM v.id FROM public.itinerary_versions v WHERE v.trip_id = p_trip_id ORDER BY v.id FOR UPDATE;
    PERFORM d.id FROM public.trip_days d WHERE d.trip_id = p_trip_id ORDER BY d.id FOR UPDATE;
    PERFORM 1 FROM public.user_preferences u WHERE u.user_id = p_user_id FOR SHARE;
    PERFORM travelmind_internal.lock_poi_identity();
    -- Prevent observation inserts as well as updates to rows inspected by the fingerprint.
    LOCK TABLE public.poi_operational_observations IN SHARE MODE;
    LOCK TABLE public.trip_destinations IN SHARE MODE;
    IF p_baseline IS NOT NULL AND NOT EXISTS (
        SELECT FROM public.itinerary_versions v WHERE v.trip_id = p_trip_id AND v.status = 'active'
            AND v.id::text = p_baseline->>'version_id' AND v.version_number::text = p_baseline->>'version_number'
            AND v.plan_snapshot->'schema_version' = '1'::jsonb
            AND v.plan_snapshot->'proposal'->>'input_sha256' = p_baseline->>'input_sha256'
    ) THEN RAISE EXCEPTION 'Reviewed baseline is no longer active' USING ERRCODE = 'TM010'; END IF;
    state := travelmind_internal.planning_state_v1(p_user_id, p_trip_id, p_keys);
    IF state IS NULL OR state->>'fingerprint' IS DISTINCT FROM p_fingerprint
        OR (proposal->>'trip_revision')::timestamptz IS DISTINCT FROM owned.updated_at
        OR p_approve_before IS NULL OR clock_timestamp() >= p_approve_before
    THEN RAISE EXCEPTION 'Planning state changed' USING ERRCODE = 'TM010'; END IF;

    INSERT INTO public.itinerary_versions (trip_id, version_number, plan_snapshot)
    SELECT p_trip_id, coalesce(max(v.version_number)::bigint, 0) + 1, p_snapshot
    FROM public.itinerary_versions v WHERE v.trip_id = p_trip_id RETURNING id INTO version;

    FOR day_record IN SELECT value FROM jsonb_array_elements(proposal->'schedules') LOOP
        day_date := (day_record->>'date')::date;
        IF day_date IS NULL OR NOT isfinite(day_date) OR day_date NOT BETWEEN owned.start_date AND owned.end_date
            OR jsonb_typeof(day_record->'visits') IS DISTINCT FROM 'array'
            OR jsonb_array_length(day_record->'visits') > 12
        THEN RAISE EXCEPTION 'Invalid proposal day' USING ERRCODE = '22023'; END IF;
        day_index := day_date - owned.start_date + 1;
        SELECT d.id INTO day_id FROM public.trip_days d WHERE d.trip_id = p_trip_id AND d.trip_date = day_date;
        IF NOT FOUND THEN
            INSERT INTO public.trip_days (trip_id, day_number, trip_date)
            VALUES (p_trip_id, day_index, day_date) RETURNING id INTO day_id;
        END IF;

        FOR visit, pos IN SELECT value, ordinality::integer FROM jsonb_array_elements(day_record->'visits') WITH ORDINALITY LOOP
            selected_id := visit->>'poi_id';
            SELECT value INTO STRICT promotion FROM jsonb_array_elements(p_promotions) WHERE value->>'poi_id' = selected_id;
            start_min := (visit->'visit'->>'start')::integer;
            end_min := (visit->'visit'->>'end')::integer;
            incoming := day_record->'legs'->(pos - 1);
            travel_min := (incoming->>'arrive')::integer - (incoming->>'depart')::integer;
            IF NOT (start_min >= 0 AND end_min > start_min AND end_min < 1440) OR travel_min IS NULL OR travel_min < 0
                OR incoming->>'destination' IS DISTINCT FROM selected_id
                OR (visit->>'order')::integer IS DISTINCT FROM pos
            THEN RAISE EXCEPTION 'Invalid proposal visit' USING ERRCODE = '22023'; END IF;

            effective_id := public.promote_poi(
                (promotion->>'anchor_id')::uuid, promotion->>'name',
                (promotion->>'latitude')::double precision, (promotion->>'longitude')::double precision,
                'local', promotion->'sources'
            );
            IF effective_id IS DISTINCT FROM (promotion->>'effective_id')::uuid OR effective_id = ANY(used) THEN
                RAISE EXCEPTION 'Effective identity changed or repeated' USING ERRCODE = 'TM010';
            END IF;
            used := array_append(used, effective_id);
            synced := synced || jsonb_build_array(jsonb_build_object(
                'anchor_id', promotion->>'anchor_id', 'effective_id', effective_id,
                'source_name', promotion->'sources'->0->>'source_name',
                'source_record_id', promotion->'sources'->0->>'source_record_id'
            ));
            INSERT INTO public.itinerary_items (
                trip_id, version_id, day_id, poi_id, position, planned_start, planned_end,
                estimated_duration_minutes, estimated_travel_minutes
            ) VALUES (
                p_trip_id, version, day_id, effective_id, pos,
                make_time(start_min / 60, start_min % 60, 0), make_time(end_min / 60, end_min % 60, 0),
                end_min - start_min, travel_min
            );
        END LOOP;
    END LOOP;
    IF cardinality(used) IS DISTINCT FROM jsonb_array_length(p_promotions)
        OR cardinality(used) IS DISTINCT FROM (proposal->>'selected_visit_count')::integer
    THEN RAISE EXCEPTION 'Proposal membership mismatch' USING ERRCODE = '22023'; END IF;
    UPDATE public.itinerary_versions SET status = 'superseded' WHERE trip_id = p_trip_id AND status = 'active';
    UPDATE public.itinerary_versions SET status = 'active', activated_at = clock_timestamp() WHERE id = version;
    INSERT INTO travelmind_internal.planning_approval_receipts (
        trip_id, idempotency_key, proposal_id, input_sha256, version_id, identity_sync, review_sha256
    ) VALUES (p_trip_id, p_key, p_proposal_id, p_input_sha256, version, synced, p_review_sha256);
    RETURN jsonb_build_object('version_id', version, 'identities', synced, 'replayed', false);
END;
$$;

REVOKE ALL ON FUNCTION travelmind_internal.approve_planning_proposal_v2(
    uuid, uuid, uuid, text, uuid, text, timestamptz, jsonb, jsonb, jsonb, text, jsonb
) FROM PUBLIC, anon, authenticated, service_role;

CREATE OR REPLACE FUNCTION public.approve_planning_proposal_v1(
    p_user_id uuid, p_trip_id uuid, p_proposal_id uuid, p_input_sha256 text, p_key uuid,
    p_fingerprint text, p_approve_before timestamptz, p_keys jsonb, p_snapshot jsonb, p_promotions jsonb
) RETURNS jsonb LANGUAGE sql VOLATILE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp SET row_security = off SET lock_timeout = '3s' SET timezone = 'UTC' AS $$
    SELECT travelmind_internal.approve_planning_proposal_v2(
        p_user_id, p_trip_id, p_proposal_id, p_input_sha256, p_key, p_fingerprint, p_approve_before,
        p_keys, p_snapshot, p_promotions, NULL, NULL
    )
$$;

CREATE FUNCTION public.approve_replan_proposal_v2(
    p_user_id uuid, p_trip_id uuid, p_proposal_id uuid, p_input_sha256 text, p_key uuid,
    p_fingerprint text, p_approve_before timestamptz, p_keys jsonb, p_snapshot jsonb, p_promotions jsonb,
    p_review_sha256 text, p_baseline jsonb
) RETURNS jsonb LANGUAGE sql VOLATILE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp SET row_security = off SET lock_timeout = '3s' SET timezone = 'UTC' AS $$
    SELECT travelmind_internal.approve_planning_proposal_v2(
        p_user_id, p_trip_id, p_proposal_id, p_input_sha256, p_key, p_fingerprint, p_approve_before,
        p_keys, p_snapshot, p_promotions, p_review_sha256, p_baseline
    )
$$;

REVOKE ALL ON FUNCTION public.read_replan_receipt_v2(uuid, uuid, uuid, text, uuid, text),
    public.approve_replan_proposal_v2(uuid, uuid, uuid, text, uuid, text, timestamptz, jsonb, jsonb, jsonb, text, jsonb)
    FROM PUBLIC, anon, authenticated, service_role;
GRANT EXECUTE ON FUNCTION public.read_replan_receipt_v2(uuid, uuid, uuid, text, uuid, text),
    public.approve_replan_proposal_v2(uuid, uuid, uuid, text, uuid, text, timestamptz, jsonb, jsonb, jsonb, text, jsonb)
    TO service_role;

NOTIFY pgrst, 'reload schema';
COMMIT;
