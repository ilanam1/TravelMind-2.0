-- Depends on 20261122130703_remote_schema.sql (PostgreSQL 17).
-- The catalog UUID remains the canonical ID. This migration does not backfill rows.
BEGIN;

CREATE SCHEMA travelmind_internal;
REVOKE ALL ON SCHEMA travelmind_internal FROM PUBLIC, anon, authenticated, service_role;
GRANT USAGE ON SCHEMA travelmind_internal TO service_role;

ALTER TABLE public.poi_sources
    ADD COLUMN identity_key_version smallint,
    ADD CONSTRAINT poi_sources_managed_identity_key_check CHECK (
        (identity_key_version IS NULL AND source_name COLLATE "C" !~* '^[[:space:]]*tm:')
        OR (
            identity_key_version IS NOT NULL AND identity_key_version = 1
            AND source_name COLLATE "C" ~ '^tm:[a-z0-9][a-z0-9_-]*(:[a-z0-9][a-z0-9_-]*)+$'
            AND octet_length(source_name) <= 128
            AND octet_length(source_record_id) BETWEEN 1 AND 256
            AND source_record_id COLLATE "C" !~ '[[:space:]]'
            AND (
                source_name COLLATE "C" !~ '^tm:osm(:|$)'
                OR (
                    source_name IN ('tm:osm:node', 'tm:osm:way', 'tm:osm:relation')
                    AND source_record_id COLLATE "C" ~ '^[1-9][0-9]{0,18}$'
                    AND (length(source_record_id) < 19 OR source_record_id COLLATE "C" <= '9223372036854775807')
                )
            )
        )
    ) NOT VALID;

COMMENT ON COLUMN public.poi_sources.identity_key_version IS
    'NULL denotes a legacy row. Version 1 denotes a backend-managed accepted mapping. The existing (source_name, source_record_id) unique constraint is the promotion key.';

-- The existing permissive authenticated SELECT policy still serves legacy rows.
CREATE POLICY poi_sources_hide_managed_identity ON public.poi_sources
    AS RESTRICTIVE FOR SELECT TO anon, authenticated
    USING (identity_key_version IS NULL AND source_name COLLATE "C" !~* '^[[:space:]]*tm:');

CREATE TYPE public.poi_interest_key AS ENUM (
    'nature', 'beaches', 'history_culture', 'museums_art',
    'food', 'nightlife', 'adventure', 'shopping'
);

CREATE TABLE public.poi_feature_evidence (
    poi_id uuid NOT NULL REFERENCES public.poi_catalog(id),
    feature_key public.poi_interest_key NOT NULL,
    mapping_version text NOT NULL CHECK (btrim(mapping_version) <> ''),
    observation_ref text NOT NULL CHECK (btrim(observation_ref) <> ''),
    assertion_text text NOT NULL CHECK (btrim(assertion_text) <> ''),
    is_present boolean NOT NULL,
    observed_at timestamptz NOT NULL CHECK (isfinite(observed_at)),
    verified_at timestamptz CHECK (isfinite(verified_at)),
    verification_ref text,
    PRIMARY KEY (poi_id, feature_key, mapping_version, observation_ref),
    CONSTRAINT poi_feature_evidence_verification_check CHECK (
        (verified_at IS NULL AND verification_ref IS NULL)
        OR (
            verified_at IS NOT NULL AND verified_at >= observed_at
            AND verification_ref IS NOT NULL AND verification_ref ~ '[^[:space:]]'
        )
    )
);

COMMENT ON TABLE public.poi_feature_evidence IS
    'Explicit source assertions tied to a durable, source-qualified observation reference. A false polarity requires explicit negative evidence.';

CREATE TABLE public.poi_feature_scores (
    poi_id uuid NOT NULL REFERENCES public.poi_catalog(id),
    feature_key public.poi_interest_key NOT NULL,
    scoring_version text NOT NULL CHECK (btrim(scoring_version) <> ''),
    input_snapshot_id text NOT NULL CHECK (btrim(input_snapshot_id) <> ''),
    score double precision NOT NULL CHECK (score BETWEEN 0 AND 1),
    scored_at timestamptz NOT NULL DEFAULT now() CHECK (isfinite(scored_at)),
    PRIMARY KEY (poi_id, feature_key, scoring_version, input_snapshot_id)
);

COMMENT ON TABLE public.poi_feature_scores IS
    'Inferred relevance for a promoted POI and an immutable input snapshot. Missing scores are represented by absent rows.';

-- Keep the v1 contract stable. A new interpretation requires a new version.
CREATE FUNCTION travelmind_internal.valid_poi_fact_v1(fact text, payload jsonb)
RETURNS boolean
LANGUAGE plpgsql IMMUTABLE STRICT SECURITY INVOKER
SET search_path = pg_catalog, pg_temp
AS $function$
DECLARE
    interval_value jsonb;
BEGIN
    IF jsonb_typeof(payload) <> 'object' THEN
        RETURN false;
    END IF;

    CASE fact
        WHEN 'opening_hours' THEN
            IF payload = '{"status":"closed"}'::jsonb THEN
                RETURN true;
            END IF;
            IF payload ->> 'status' IS DISTINCT FROM 'open'
                OR payload - ARRAY['status', 'timezone', 'intervals'] <> '{}'::jsonb
                OR jsonb_typeof(payload -> 'timezone') IS DISTINCT FROM 'string'
                OR (payload ->> 'timezone') COLLATE "C" !~ '^(UTC|[A-Za-z][A-Za-z0-9_+\-]*(/[A-Za-z][A-Za-z0-9_+\-]*)+)$'
                OR jsonb_typeof(payload -> 'intervals') IS DISTINCT FROM 'array'
            THEN
                RETURN false;
            END IF;
            IF jsonb_array_length(payload -> 'intervals') NOT BETWEEN 1 AND 56 THEN
                RETURN false;
            END IF;
            FOR interval_value IN SELECT value FROM jsonb_array_elements(payload -> 'intervals') LOOP
                IF jsonb_typeof(interval_value) <> 'object' THEN
                    RETURN false;
                END IF;
                IF interval_value - ARRAY['day', 'opens', 'closes'] <> '{}'::jsonb
                    OR jsonb_typeof(interval_value -> 'day') IS DISTINCT FROM 'number'
                    OR (interval_value ->> 'day') COLLATE "C" !~ '^[1-7]$'
                    OR jsonb_typeof(interval_value -> 'opens') IS DISTINCT FROM 'string'
                    OR (interval_value ->> 'opens') COLLATE "C" !~ '^([01][0-9]|2[0-3]):[0-5][0-9]$'
                    OR jsonb_typeof(interval_value -> 'closes') IS DISTINCT FROM 'string'
                    OR (interval_value ->> 'closes') COLLATE "C" !~ '^(([01][0-9]|2[0-3]):[0-5][0-9]|24:00)$'
                    OR interval_value ->> 'opens' = interval_value ->> 'closes'
                THEN
                    RETURN false;
                END IF;
            END LOOP;
            RETURN true;
        WHEN 'accessibility' THEN
            RETURN payload - 'status' = '{}'::jsonb AND payload ->> 'status' IN ('yes', 'no', 'partial');
        WHEN 'price' THEN
            IF payload = '{"status":"free"}'::jsonb THEN
                RETURN true;
            END IF;
            IF jsonb_typeof(payload -> 'amount') IS DISTINCT FROM 'number' THEN
                RETURN false;
            END IF;
            RETURN payload - ARRAY['status', 'amount', 'currency'] = '{}'::jsonb
                AND payload ->> 'status' = 'paid'
                AND (payload ->> 'amount')::numeric > 0
                AND jsonb_typeof(payload -> 'currency') = 'string'
                AND (payload ->> 'currency') COLLATE "C" ~ '^[A-Z]{3}$';
        WHEN 'visit_duration' THEN
            IF jsonb_typeof(payload -> 'min_minutes') IS DISTINCT FROM 'number'
                OR jsonb_typeof(payload -> 'max_minutes') IS DISTINCT FROM 'number'
                OR (payload ->> 'min_minutes') COLLATE "C" !~ '^[1-9][0-9]{0,9}$'
                OR (payload ->> 'max_minutes') COLLATE "C" !~ '^[1-9][0-9]{0,9}$'
            THEN
                RETURN false;
            END IF;
            RETURN payload - ARRAY['min_minutes', 'max_minutes'] = '{}'::jsonb
                AND (payload ->> 'min_minutes')::bigint <= (payload ->> 'max_minutes')::bigint
                AND (payload ->> 'max_minutes')::bigint <= 2147483647;
        WHEN 'setting' THEN
            RETURN payload - 'setting' = '{}'::jsonb AND payload ->> 'setting' IN ('indoor', 'outdoor', 'mixed');
        WHEN 'effort' THEN
            RETURN payload - 'level' = '{}'::jsonb AND payload ->> 'level' IN ('low', 'moderate', 'high');
        WHEN 'official_website' THEN
            RETURN payload - ARRAY['url', 'is_official'] = '{}'::jsonb
                AND jsonb_typeof(payload -> 'is_official') = 'boolean'
                AND jsonb_typeof(payload -> 'url') = 'string'
                AND octet_length(payload ->> 'url') <= 2048
                AND (payload ->> 'url') COLLATE "C" ~ '^https?://[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?(:[0-9]{1,5})?([/?#][^[:space:]]*)?$';
        ELSE
            RETURN false;
    END CASE;
END;
$function$;

REVOKE ALL ON FUNCTION travelmind_internal.valid_poi_fact_v1(text, jsonb) FROM PUBLIC, anon, authenticated, service_role;
GRANT EXECUTE ON FUNCTION travelmind_internal.valid_poi_fact_v1(text, jsonb) TO service_role;

CREATE TABLE public.poi_operational_observations (
    poi_id uuid NOT NULL REFERENCES public.poi_catalog(id),
    fact_key text NOT NULL CHECK (fact_key IN (
        'opening_hours', 'accessibility', 'price', 'visit_duration',
        'setting', 'effort', 'official_website'
    )),
    scope_key text NOT NULL CHECK (btrim(scope_key) <> ''),
    source_ref text NOT NULL CHECK (btrim(source_ref) <> ''),
    observation_ref text NOT NULL CHECK (btrim(observation_ref) <> ''),
    observed_at timestamptz NOT NULL CHECK (isfinite(observed_at)),
    valid_from timestamptz CHECK (isfinite(valid_from)),
    valid_until timestamptz CHECK (isfinite(valid_until)),
    refresh_after timestamptz CHECK (isfinite(refresh_after)),
    raw_value text CHECK (raw_value ~ '[^[:space:]]'),
    value jsonb,
    value_schema_version integer,
    verification_status text NOT NULL DEFAULT 'unverified',
    verified_at timestamptz CHECK (isfinite(verified_at)),
    verification_ref text,
    PRIMARY KEY (poi_id, fact_key, scope_key, source_ref, observation_ref),
    CONSTRAINT poi_operational_observations_applicability_check CHECK (
        valid_from IS NULL OR valid_until IS NULL OR valid_from < valid_until
    ),
    CONSTRAINT poi_operational_observations_value_check CHECK (
        (value IS NULL AND value_schema_version IS NULL AND raw_value IS NOT NULL)
        OR (
            value IS NOT NULL AND value_schema_version IS NOT NULL AND value_schema_version = 1
            AND travelmind_internal.valid_poi_fact_v1(fact_key, value) IS TRUE
        )
    ),
    CONSTRAINT poi_operational_observations_verification_check CHECK (
        (verification_status = 'unverified' AND verified_at IS NULL AND verification_ref IS NULL)
        OR (
            (verification_status = 'rejected' OR (verification_status = 'verified' AND value IS NOT NULL))
            AND verified_at IS NOT NULL AND verified_at >= observed_at
            AND verification_ref IS NOT NULL AND verification_ref ~ '[^[:space:]]'
        )
    )
);

COMMENT ON TABLE public.poi_operational_observations IS
    'Source-scoped observations for seven planner facts. The backend assesses freshness and disagreements across applicable observations.';

CREATE TABLE public.poi_identity_redirects (
    from_poi_id uuid PRIMARY KEY REFERENCES public.poi_catalog(id),
    to_poi_id uuid NOT NULL REFERENCES public.poi_catalog(id),
    decided_at timestamptz NOT NULL DEFAULT now() CHECK (isfinite(decided_at)),
    decision_ref text NOT NULL CHECK (btrim(decision_ref) <> ''),
    reason text NOT NULL CHECK (btrim(reason) <> ''),
    CONSTRAINT poi_identity_redirects_distinct_ids_check CHECK (from_poi_id <> to_poi_id)
);

CREATE INDEX poi_identity_redirects_to_poi_id_idx ON public.poi_identity_redirects (to_poi_id);

-- A private singleton serializes promotion and redirect checks without a public advisory key.
CREATE TABLE travelmind_internal.poi_identity_lock (
    singleton boolean PRIMARY KEY CHECK (singleton)
);
INSERT INTO travelmind_internal.poi_identity_lock (singleton) VALUES (true);

REVOKE ALL ON TABLE travelmind_internal.poi_identity_lock FROM PUBLIC, anon, authenticated, service_role;
GRANT SELECT (singleton), UPDATE (singleton) ON travelmind_internal.poi_identity_lock TO service_role;

CREATE FUNCTION travelmind_internal.lock_poi_identity()
RETURNS void
LANGUAGE plpgsql VOLATILE SECURITY INVOKER
SET search_path = pg_catalog, pg_temp
SET lock_timeout = '3s'
AS $function$
BEGIN
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION 'POI identity writes require READ COMMITTED' USING ERRCODE = '0A000';
    END IF;

    PERFORM singleton FROM travelmind_internal.poi_identity_lock WHERE singleton FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'POI identity lock row is missing' USING ERRCODE = '55000';
    END IF;
END;
$function$;

REVOKE ALL ON FUNCTION travelmind_internal.lock_poi_identity() FROM PUBLIC, anon, authenticated, service_role;
GRANT EXECUTE ON FUNCTION travelmind_internal.lock_poi_identity() TO service_role;

CREATE FUNCTION public.check_poi_identity_redirect_cycle()
RETURNS trigger
LANGUAGE plpgsql VOLATILE SECURITY INVOKER
SET search_path = pg_catalog, pg_temp
AS $function$
BEGIN
    -- A separate query after the lock needs a fresh READ COMMITTED snapshot.
    PERFORM travelmind_internal.lock_poi_identity();

    IF EXISTS (
        WITH RECURSIVE reachable(poi_id) AS (
            SELECT NEW.to_poi_id
            UNION
            SELECT edge.to_poi_id
            FROM public.poi_identity_redirects AS edge
            JOIN reachable ON edge.from_poi_id = reachable.poi_id
        )
        SELECT 1 FROM reachable WHERE poi_id = NEW.from_poi_id
    ) THEN
        RAISE EXCEPTION 'POI redirect from % to % would create a cycle', NEW.from_poi_id, NEW.to_poi_id
            USING ERRCODE = '23514', CONSTRAINT = 'poi_identity_redirects_acyclic';
    END IF;

    RETURN NULL;
END;
$function$;

REVOKE ALL ON FUNCTION public.check_poi_identity_redirect_cycle() FROM PUBLIC, anon, authenticated, service_role;

CREATE TRIGGER poi_identity_redirects_check_cycle
    AFTER INSERT OR UPDATE ON public.poi_identity_redirects
    FOR EACH ROW EXECUTE FUNCTION public.check_poi_identity_redirect_cycle();

ALTER TABLE public.poi_feature_evidence ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.poi_feature_scores ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.poi_operational_observations ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.poi_identity_redirects ENABLE ROW LEVEL SECURITY;

REVOKE ALL ON TYPE public.poi_interest_key FROM PUBLIC, anon, authenticated, service_role;
GRANT USAGE ON TYPE public.poi_interest_key TO service_role;

-- The baseline grants default table privileges that include TRUNCATE and TRIGGER.
REVOKE ALL ON TABLE
    public.poi_feature_evidence,
    public.poi_feature_scores,
    public.poi_operational_observations,
    public.poi_identity_redirects
FROM PUBLIC, anon, authenticated, service_role;

GRANT SELECT, INSERT ON TABLE
    public.poi_feature_evidence,
    public.poi_feature_scores,
    public.poi_operational_observations,
    public.poi_identity_redirects
TO service_role;

GRANT UPDATE (verified_at, verification_ref) ON TABLE public.poi_feature_evidence TO service_role;
GRANT UPDATE (verification_status, verified_at, verification_ref, refresh_after)
    ON TABLE public.poi_operational_observations TO service_role;

CREATE POLICY poi_feature_evidence_backend ON public.poi_feature_evidence
    FOR ALL TO service_role USING (true) WITH CHECK (true);
CREATE POLICY poi_feature_scores_backend ON public.poi_feature_scores
    FOR ALL TO service_role USING (true) WITH CHECK (true);
CREATE POLICY poi_operational_observations_backend ON public.poi_operational_observations
    FOR ALL TO service_role USING (true) WITH CHECK (true);
CREATE POLICY poi_identity_redirects_backend ON public.poi_identity_redirects
    FOR ALL TO service_role USING (true) WITH CHECK (true);

-- Scope revocations to TravelMind tables and public-schema defaults from this baseline/deployer.
REVOKE TRUNCATE, TRIGGER, MAINTAIN ON TABLE
    public.attraction_ratings, public.change_proposals, public.chat_messages, public.chat_threads,
    public.itinerary_items, public.itinerary_versions, public.knowledge_chunks, public.knowledge_documents,
    public.learned_preferences, public.poi_catalog, public.poi_sources, public.profiles,
    public.trip_days, public.trip_destinations, public.trips, public.user_preferences, public.visit_records
FROM PUBLIC, anon, authenticated, service_role;

ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA public
    REVOKE TRUNCATE, TRIGGER, MAINTAIN ON TABLES FROM PUBLIC, anon, authenticated, service_role;
ALTER DEFAULT PRIVILEGES IN SCHEMA public
    REVOKE TRUNCATE, TRIGGER, MAINTAIN ON TABLES FROM PUBLIC, anon, authenticated, service_role;

CREATE FUNCTION travelmind_internal.effective_poi_id(poi_id uuid)
RETURNS uuid
LANGUAGE sql STABLE STRICT SECURITY INVOKER
SET search_path = pg_catalog, pg_temp
AS $function$
    WITH RECURSIVE chain(id) AS (
        SELECT poi_id
        UNION
        SELECT edge.to_poi_id
        FROM public.poi_identity_redirects AS edge
        JOIN chain ON edge.from_poi_id = chain.id
    )
    SELECT chain.id
    FROM chain
    WHERE NOT EXISTS (
        SELECT 1 FROM public.poi_identity_redirects AS edge WHERE edge.from_poi_id = chain.id
    );
$function$;

REVOKE ALL ON FUNCTION travelmind_internal.effective_poi_id(uuid) FROM PUBLIC, anon, authenticated, service_role;

-- FastAPI validates the user, trip ownership and registry decision before making this backend-only call.
CREATE FUNCTION public.promote_poi(
    p_poi_id uuid,
    p_name text,
    p_latitude double precision,
    p_longitude double precision,
    p_origin text,
    p_sources jsonb
)
RETURNS uuid
LANGUAGE plpgsql VOLATILE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
SET lock_timeout = '3s'
AS $function$
DECLARE
    effective_id uuid;
    mapped_id uuid;
    mapped_version smallint;
    created_poi boolean := false;
    found_existing_anchor boolean := false;
    source_item jsonb;
BEGIN
    IF p_poi_id IS NULL OR p_name IS NULL OR p_name !~ '[^[:space:]]' OR octet_length(p_name) > 1024
        OR p_latitude IS NULL OR p_latitude NOT BETWEEN -90 AND 90
        OR p_longitude IS NULL OR p_longitude NOT BETWEEN -180 AND 180
        OR p_origin IS NULL OR p_origin NOT IN ('local', 'external')
        OR jsonb_typeof(p_sources) IS DISTINCT FROM 'array'
    THEN
        RAISE EXCEPTION 'Invalid POI promotion input' USING ERRCODE = '22023';
    END IF;
    IF jsonb_array_length(p_sources) NOT BETWEEN 1 AND 32 OR octet_length(p_sources::text) > 65536 THEN
        RAISE EXCEPTION 'POI promotion requires 1 to 32 source objects within 65536 bytes' USING ERRCODE = '22023';
    END IF;

    FOR source_item IN SELECT value FROM jsonb_array_elements(p_sources) LOOP
        IF jsonb_typeof(source_item) <> 'object' THEN
            RAISE EXCEPTION 'Invalid POI promotion source object' USING ERRCODE = '22023';
        END IF;
        IF source_item - ARRAY['source_name', 'source_record_id', 'source_url', 'source_metadata'] <> '{}'::jsonb
            OR jsonb_typeof(source_item -> 'source_name') IS DISTINCT FROM 'string'
            OR jsonb_typeof(source_item -> 'source_record_id') IS DISTINCT FROM 'string'
            OR (source_item ? 'source_url' AND (
                jsonb_typeof(source_item -> 'source_url') IS DISTINCT FROM 'string'
                OR source_item ->> 'source_url' !~ '[^[:space:]]'
                OR octet_length(source_item ->> 'source_url') > 2048
            ))
            OR (source_item ? 'source_metadata' AND jsonb_typeof(source_item -> 'source_metadata') IS DISTINCT FROM 'object')
        THEN
            RAISE EXCEPTION 'Invalid POI promotion source fields' USING ERRCODE = '22023';
        END IF;
    END LOOP;

    -- Repeating a new key in one request could otherwise look like a preexisting identity anchor.
    IF EXISTS (
        SELECT 1 FROM jsonb_array_elements(p_sources) AS items(source)
        GROUP BY source ->> 'source_name', source ->> 'source_record_id'
        HAVING count(*) > 1
    ) THEN
        RAISE EXCEPTION 'Duplicate source key in POI promotion request' USING ERRCODE = '22023';
    END IF;

    PERFORM travelmind_internal.lock_poi_identity();
    effective_id := travelmind_internal.effective_poi_id(p_poi_id);
    IF effective_id IS NULL THEN
        RAISE EXCEPTION 'POI identity has no redirect survivor' USING ERRCODE = '55000';
    END IF;

    IF effective_id = p_poi_id THEN
        INSERT INTO public.poi_catalog (id, name, latitude, longitude, origin)
        VALUES (effective_id, p_name, p_latitude, p_longitude, p_origin)
        ON CONFLICT (id) DO NOTHING;
        created_poi := FOUND;
    END IF;

    FOR source_item IN
        SELECT source FROM jsonb_array_elements(p_sources) AS items(source)
        ORDER BY source ->> 'source_name', source ->> 'source_record_id'
    LOOP
        INSERT INTO public.poi_sources (
            poi_id, source_name, source_record_id, identity_key_version, source_url, source_metadata
        ) VALUES (
            effective_id, source_item ->> 'source_name', source_item ->> 'source_record_id', 1,
            source_item ->> 'source_url', coalesce(source_item -> 'source_metadata', '{}'::jsonb)
        ) ON CONFLICT (source_name, source_record_id) DO NOTHING;

        IF NOT FOUND THEN
            SELECT existing.poi_id, existing.identity_key_version INTO mapped_id, mapped_version
            FROM public.poi_sources AS existing
            WHERE existing.source_name = source_item ->> 'source_name'
                AND existing.source_record_id = source_item ->> 'source_record_id';

            IF mapped_version IS DISTINCT FROM 1
                OR travelmind_internal.effective_poi_id(mapped_id) IS DISTINCT FROM effective_id
            THEN
                RAISE EXCEPTION 'POI source key does not match the requested identity' USING ERRCODE = '23505';
            END IF;
            found_existing_anchor := true;
        END IF;
    END LOOP;

    IF NOT created_poi AND NOT found_existing_anchor THEN
        RAISE EXCEPTION 'Existing POI requires a matching managed source key' USING ERRCODE = '23505';
    END IF;
    RETURN effective_id;
END;
$function$;

COMMENT ON FUNCTION public.promote_poi(uuid, text, double precision, double precision, text, jsonb) IS
    'Backend-only atomic promotion. FastAPI authorizes the caller and trip before using its server credential.';

REVOKE ALL ON FUNCTION public.promote_poi(uuid, text, double precision, double precision, text, jsonb)
    FROM PUBLIC, anon, authenticated, service_role;
GRANT EXECUTE ON FUNCTION public.promote_poi(uuid, text, double precision, double precision, text, jsonb)
    TO service_role;

COMMIT;
