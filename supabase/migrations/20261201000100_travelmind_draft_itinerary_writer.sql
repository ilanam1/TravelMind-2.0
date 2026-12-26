-- Depends on 20261201000000_travelmind_mvp_data_extensions.sql.
-- Run with the itinerary table owner's authority and access to the Migration 006 identity functions.
BEGIN;

DO $migration$
BEGIN
    IF NOT pg_catalog.has_schema_privilege(current_user, 'travelmind_internal', 'USAGE')
        OR NOT pg_catalog.has_function_privilege(current_user, 'travelmind_internal.effective_poi_id(uuid)', 'EXECUTE')
        OR NOT pg_catalog.has_function_privilege(current_user,
            'public.promote_poi(uuid,text,double precision,double precision,text,jsonb)', 'EXECUTE')
    THEN
        RAISE EXCEPTION 'Draft writers require the Migration 006 identity function privileges';
    END IF;
END;
$migration$;

CREATE FUNCTION public.initialize_draft_itinerary(
    p_user_id uuid,
    p_trip_id uuid,
    p_trip_date date
)
RETURNS jsonb
LANGUAGE plpgsql VOLATILE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
SET row_security = off
SET lock_timeout = '3s'
AS $function$
DECLARE
    trip public.trips%ROWTYPE;
    draft public.itinerary_versions%ROWTYPE;
    day public.trip_days%ROWTYPE;
BEGIN
    -- Both writers lock the trip first, then the version, then the day.
    SELECT t.* INTO trip FROM public.trips AS t
    WHERE t.id = p_trip_id AND t.user_id = p_user_id
    FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Owned trip not found' USING ERRCODE = '42501';
    END IF;
    IF trip.status <> 'draft' THEN
        RAISE EXCEPTION 'Trip is not a draft' USING ERRCODE = 'TM001';
    END IF;
    IF trip.start_date IS NULL OR trip.end_date IS NULL
        OR NOT isfinite(trip.start_date) OR NOT isfinite(trip.end_date)
    THEN
        RAISE EXCEPTION 'Trip requires a finite start and end date' USING ERRCODE = 'TM002';
    END IF;
    IF p_trip_date IS NULL OR NOT isfinite(p_trip_date)
        OR p_trip_date NOT BETWEEN trip.start_date AND trip.end_date
    THEN
        RAISE EXCEPTION 'Day date is outside the trip date range' USING ERRCODE = 'TM003';
    END IF;

    SELECT v.* INTO draft FROM public.itinerary_versions AS v
    WHERE v.trip_id = p_trip_id AND v.status = 'draft'
    ORDER BY v.version_number DESC LIMIT 1
    FOR UPDATE;
    IF NOT FOUND THEN
        INSERT INTO public.itinerary_versions (trip_id, version_number)
        SELECT p_trip_id, coalesce(max(v.version_number)::bigint, 0) + 1
        FROM public.itinerary_versions AS v WHERE v.trip_id = p_trip_id
        RETURNING * INTO draft;
    END IF;

    SELECT d.* INTO day FROM public.trip_days AS d
    WHERE d.trip_id = p_trip_id AND d.trip_date = p_trip_date
    FOR UPDATE;
    IF NOT FOUND THEN
        INSERT INTO public.trip_days (trip_id, day_number, trip_date)
        VALUES (p_trip_id, (p_trip_date - trip.start_date)::bigint + 1, p_trip_date)
        RETURNING * INTO day;
    END IF;

    RETURN jsonb_build_object(
        'trip_id', p_trip_id, 'version_id', draft.id, 'version_number', draft.version_number,
        'day_id', day.id, 'day_number', day.day_number, 'trip_date', day.trip_date
    );
END;
$function$;

CREATE FUNCTION public.select_draft_poi(
    p_user_id uuid,
    p_trip_id uuid,
    p_version_id uuid,
    p_day_id uuid,
    p_poi_id uuid,
    p_name text,
    p_latitude double precision,
    p_longitude double precision,
    p_sources jsonb
)
RETURNS jsonb
LANGUAGE plpgsql VOLATILE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
SET row_security = off
SET lock_timeout = '3s'
AS $function$
DECLARE
    trip public.trips%ROWTYPE;
    draft public.itinerary_versions%ROWTYPE;
    day public.trip_days%ROWTYPE;
    saved public.itinerary_items%ROWTYPE;
    effective_id uuid;
BEGIN
    SELECT t.* INTO trip FROM public.trips AS t
    WHERE t.id = p_trip_id AND t.user_id = p_user_id
    FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Owned trip not found' USING ERRCODE = '42501';
    END IF;
    IF trip.status <> 'draft' THEN
        RAISE EXCEPTION 'Trip is not a draft' USING ERRCODE = 'TM001';
    END IF;
    IF trip.start_date IS NULL OR trip.end_date IS NULL
        OR NOT isfinite(trip.start_date) OR NOT isfinite(trip.end_date)
    THEN
        RAISE EXCEPTION 'Trip requires a finite start and end date' USING ERRCODE = 'TM002';
    END IF;

    SELECT v.* INTO draft FROM public.itinerary_versions AS v
    WHERE v.id = p_version_id AND v.trip_id = p_trip_id
    FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Version does not belong to the trip' USING ERRCODE = 'TM004';
    END IF;
    IF draft.status <> 'draft' THEN
        RAISE EXCEPTION 'Version is not a draft' USING ERRCODE = 'TM005';
    END IF;

    SELECT d.* INTO day FROM public.trip_days AS d
    WHERE d.id = p_day_id AND d.trip_id = p_trip_id
    FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Day does not belong to the trip' USING ERRCODE = 'TM006';
    END IF;
    IF NOT isfinite(day.trip_date) OR day.trip_date NOT BETWEEN trip.start_date AND trip.end_date THEN
        RAISE EXCEPTION 'Day date is outside the trip date range' USING ERRCODE = 'TM003';
    END IF;

    -- Promotion takes the Migration 006 identity lock after the itinerary locks, in this same transaction.
    effective_id := public.promote_poi(p_poi_id, p_name, p_latitude, p_longitude, 'local', p_sources);

    SELECT i.* INTO saved FROM public.itinerary_items AS i
    WHERE i.trip_id = p_trip_id AND i.version_id = p_version_id AND i.day_id = p_day_id
      AND travelmind_internal.effective_poi_id(i.poi_id) = effective_id
    ORDER BY i.position, i.id LIMIT 1;
    IF NOT FOUND THEN
        INSERT INTO public.itinerary_items (trip_id, version_id, day_id, poi_id, position)
        SELECT p_trip_id, p_version_id, p_day_id, effective_id, coalesce(max(i.position)::bigint, 0) + 1
        FROM public.itinerary_items AS i WHERE i.version_id = p_version_id AND i.day_id = p_day_id
        RETURNING * INTO saved;
    END IF;

    RETURN jsonb_build_object(
        'effective_poi_id', effective_id,
        'item', jsonb_build_object(
            'id', saved.id, 'trip_id', saved.trip_id, 'version_id', saved.version_id, 'day_id', saved.day_id,
            'poi_id', saved.poi_id, 'position', saved.position, 'is_locked', saved.is_locked, 'created_at', saved.created_at
        )
    );
END;
$function$;

COMMENT ON FUNCTION public.initialize_draft_itinerary(uuid, uuid, date) IS
    'Trusted FastAPI only. Caller supplies the verified Auth user and one explicit trip date.';
COMMENT ON FUNCTION public.select_draft_poi(uuid, uuid, uuid, uuid, uuid, text, double precision, double precision, jsonb) IS
    'Trusted FastAPI only. Ownership is checked again; promotion and append commit or roll back together.';

REVOKE ALL ON FUNCTION public.initialize_draft_itinerary(uuid, uuid, date)
    FROM PUBLIC, anon, authenticated, service_role;
REVOKE ALL ON FUNCTION public.select_draft_poi(uuid, uuid, uuid, uuid, uuid, text, double precision, double precision, jsonb)
    FROM PUBLIC, anon, authenticated, service_role;
GRANT EXECUTE ON FUNCTION public.initialize_draft_itinerary(uuid, uuid, date) TO service_role;
GRANT EXECUTE ON FUNCTION public.select_draft_poi(uuid, uuid, uuid, uuid, uuid, text, double precision, double precision, jsonb)
    TO service_role;

NOTIFY pgrst, 'reload schema';
COMMIT;
