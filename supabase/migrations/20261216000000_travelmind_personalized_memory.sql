CREATE TABLE travelmind_internal.personalized_memory_settings (
    user_id uuid PRIMARY KEY REFERENCES auth.users(id) ON DELETE CASCADE,
    enabled boolean NOT NULL DEFAULT true,
    revision uuid NOT NULL DEFAULT '00000000-0000-0000-0000-000000000000'
);

CREATE TABLE travelmind_internal.poi_preference_feedback (
    user_id uuid NOT NULL REFERENCES auth.users(id) ON DELETE CASCADE,
    poi_id uuid NOT NULL,
    trip_id uuid REFERENCES public.trips(id) ON DELETE SET NULL,
    catalog_id text NOT NULL CHECK (length(catalog_id) BETWEEN 1 AND 256),
    poi_name text NOT NULL CHECK (length(poi_name) BETWEEN 1 AND 1024),
    snapshot_sha256 text NOT NULL CHECK (snapshot_sha256 ~ '^[0-9a-f]{64}$'),
    rating smallint NOT NULL CHECK (rating BETWEEN 1 AND 5),
    feature_profile jsonb NOT NULL CHECK (jsonb_typeof(feature_profile) = 'object'),
    provenance text NOT NULL DEFAULT 'catalog_rating' CHECK (provenance = 'catalog_rating'),
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL,
    PRIMARY KEY (user_id, poi_id)
);

CREATE INDEX poi_preference_feedback_trip_idx ON travelmind_internal.poi_preference_feedback(trip_id);
ALTER TABLE travelmind_internal.personalized_memory_settings ENABLE ROW LEVEL SECURITY;
ALTER TABLE travelmind_internal.poi_preference_feedback ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON travelmind_internal.personalized_memory_settings, travelmind_internal.poi_preference_feedback
    FROM PUBLIC, anon, authenticated, service_role;

CREATE FUNCTION travelmind_internal.personalized_memory_snapshot(p_user_id uuid)
RETURNS jsonb LANGUAGE sql STABLE SECURITY INVOKER
SET search_path = pg_catalog, pg_temp
AS $$
    WITH resolved AS (
        SELECT f.*, travelmind_internal.effective_poi_id(f.poi_id) AS effective_id
        FROM travelmind_internal.poi_preference_feedback f WHERE f.user_id = p_user_id
    ), latest AS (
        SELECT DISTINCT ON (effective_id) * FROM resolved WHERE effective_id IS NOT NULL
        ORDER BY effective_id, updated_at DESC, poi_id
    )
    SELECT jsonb_build_object(
        'enabled', COALESCE((SELECT enabled FROM travelmind_internal.personalized_memory_settings
                             WHERE user_id = p_user_id), true),
        'revision', COALESCE((SELECT revision FROM travelmind_internal.personalized_memory_settings
                              WHERE user_id = p_user_id), '00000000-0000-0000-0000-000000000000'::uuid),
        'feedback', COALESCE((SELECT jsonb_agg(
            (to_jsonb(latest) - ARRAY['effective_id', 'user_id']) || jsonb_build_object('poi_id', effective_id)
            ORDER BY updated_at DESC, effective_id) FROM latest), '[]'::jsonb)
    );
$$;
REVOKE ALL ON FUNCTION travelmind_internal.personalized_memory_snapshot(uuid)
    FROM PUBLIC, anon, authenticated, service_role;

CREATE FUNCTION public.read_personalized_memory()
RETURNS jsonb LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    IF auth.uid() IS NULL THEN
        RAISE EXCEPTION USING ERRCODE = '42501', MESSAGE = 'Authentication required';
    END IF;
    RETURN travelmind_internal.personalized_memory_snapshot(auth.uid());
END;
$$;
REVOKE ALL ON FUNCTION public.read_personalized_memory() FROM PUBLIC, anon, authenticated, service_role;
GRANT EXECUTE ON FUNCTION public.read_personalized_memory() TO authenticated;

CREATE FUNCTION public.update_personalized_memory(p_user_id uuid, p_revision uuid, p_action text, p_data jsonb)
RETURNS jsonb LANGUAGE plpgsql VOLATILE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
SET lock_timeout = '3s'
AS $$
DECLARE
    state travelmind_internal.personalized_memory_settings%ROWTYPE;
    previous travelmind_internal.poi_preference_feedback%ROWTYPE;
    target uuid;
    trip uuid;
    value smallint;
    new_enabled boolean;
    recorded_at timestamptz;
BEGIN
    INSERT INTO travelmind_internal.personalized_memory_settings (user_id)
    VALUES (p_user_id) ON CONFLICT (user_id) DO NOTHING;
    SELECT * INTO STRICT state FROM travelmind_internal.personalized_memory_settings
    WHERE user_id = p_user_id FOR UPDATE;
    IF state.revision IS DISTINCT FROM p_revision THEN
        RAISE EXCEPTION USING ERRCODE = 'TM030', MESSAGE = 'Personalized memory revision changed';
    END IF;

    CASE p_action
        WHEN 'record' THEN
            trip := (p_data ->> 'trip_id')::uuid;
            PERFORM 1 FROM public.trips WHERE id = trip AND user_id = p_user_id FOR KEY SHARE;
            IF NOT FOUND THEN
                RAISE EXCEPTION USING ERRCODE = '42501', MESSAGE = 'Trip not found';
            END IF;
            target := travelmind_internal.effective_poi_id((p_data ->> 'anchor_id')::uuid);
            IF target IS NULL THEN
                RAISE EXCEPTION USING ERRCODE = 'TM031', MESSAGE = 'POI identity could not be resolved';
            END IF;
            value := (p_data ->> 'rating')::smallint;
            SELECT * INTO previous FROM travelmind_internal.poi_preference_feedback
            WHERE user_id = p_user_id AND travelmind_internal.effective_poi_id(poi_id) = target
            ORDER BY updated_at DESC, poi_id LIMIT 1;
            IF previous.rating = value THEN
                RETURN travelmind_internal.personalized_memory_snapshot(p_user_id);
            END IF;
            DELETE FROM travelmind_internal.poi_preference_feedback
            WHERE user_id = p_user_id AND travelmind_internal.effective_poi_id(poi_id) = target;
            recorded_at := clock_timestamp();
            INSERT INTO travelmind_internal.poi_preference_feedback
                (user_id, poi_id, trip_id, catalog_id, poi_name, snapshot_sha256, rating, feature_profile, created_at, updated_at)
            VALUES (p_user_id, target, trip, p_data ->> 'catalog_id', p_data ->> 'poi_name',
                    p_data ->> 'snapshot_sha256', value, p_data -> 'feature_profile',
                    COALESCE(previous.created_at, recorded_at), recorded_at);
        WHEN 'enabled' THEN
            new_enabled := (p_data ->> 'enabled')::boolean;
            IF state.enabled = new_enabled THEN
                RETURN travelmind_internal.personalized_memory_snapshot(p_user_id);
            END IF;
            state.enabled := new_enabled;
        WHEN 'reset' THEN
            DELETE FROM travelmind_internal.poi_preference_feedback WHERE user_id = p_user_id;
        ELSE
            RAISE EXCEPTION USING ERRCODE = '22023', MESSAGE = 'Unsupported memory action';
    END CASE;

    UPDATE travelmind_internal.personalized_memory_settings
    SET enabled = state.enabled, revision = gen_random_uuid() WHERE user_id = p_user_id;
    RETURN travelmind_internal.personalized_memory_snapshot(p_user_id);
END;
$$;
REVOKE ALL ON FUNCTION public.update_personalized_memory(uuid, uuid, text, jsonb)
    FROM PUBLIC, anon, authenticated, service_role;
GRANT EXECUTE ON FUNCTION public.update_personalized_memory(uuid, uuid, text, jsonb) TO service_role;
