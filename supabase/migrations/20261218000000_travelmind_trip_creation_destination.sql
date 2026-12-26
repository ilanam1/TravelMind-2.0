BEGIN;

-- A GeoNames ID marks the authoritative destination captured at trip creation.
-- Existing rows keep their previous semantics and remain eligible for legacy itinerary context.
ALTER TABLE public.trip_destinations
    ADD COLUMN geonameid text,
    ADD COLUMN admin1_code text,
    ADD COLUMN admin2_code text,
    ADD CONSTRAINT trip_destinations_geonames_check CHECK (
        geonameid IS NULL OR (
            geonameid ~ '^[0-9]{1,12}$'
            AND destination_order = 1
            AND resolution_status = 'resolved'
            AND country_code IS NOT NULL
            AND latitude IS NOT NULL AND longitude IS NOT NULL
            AND (timezone IS NULL OR length(btrim(timezone)) > 0)
        )
    );

CREATE FUNCTION public.create_trip_with_destination(
    p_user_id uuid,
    p_title text,
    p_start_date date,
    p_end_date date,
    p_travelers_count integer,
    p_geonameid text,
    p_name text,
    p_country_code text,
    p_admin1_code text,
    p_admin2_code text,
    p_latitude double precision,
    p_longitude double precision,
    p_timezone text
)
RETURNS jsonb
LANGUAGE plpgsql VOLATILE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
SET row_security = off
SET lock_timeout = '3s'
AS $function$
DECLARE
    trip public.trips%ROWTYPE;
    destination public.trip_destinations%ROWTYPE;
BEGIN
    -- Only the backend can invoke this function, after verifying the owner
    -- and resolving the destination through the trusted GeoNames catalog.
    IF p_geonameid IS NULL THEN
        RAISE EXCEPTION 'GeoNames destination identity is required' USING ERRCODE = '22023';
    END IF;

    INSERT INTO public.trips (user_id, title, start_date, end_date, travelers_count)
    VALUES (p_user_id, p_title, p_start_date, p_end_date, p_travelers_count)
    RETURNING * INTO trip;

    INSERT INTO public.trip_destinations (
        trip_id, geonameid, destination_name, country_code, admin1_code, admin2_code,
        latitude, longitude, timezone, destination_order, resolution_status
    ) VALUES (
        trip.id, p_geonameid, p_name, p_country_code, p_admin1_code, p_admin2_code,
        p_latitude, p_longitude, p_timezone, 1, 'resolved'
    )
    RETURNING * INTO destination;

    RETURN to_jsonb(trip) || jsonb_build_object(
        'destination', to_jsonb(destination) || jsonb_build_object('name', destination.destination_name)
    );
END;
$function$;

REVOKE ALL ON FUNCTION public.create_trip_with_destination(
    uuid, text, date, date, integer, text, text, text, text, text, double precision, double precision, text
) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.create_trip_with_destination(
    uuid, text, date, date, integer, text, text, text, text, text, double precision, double precision, text
) TO service_role;

NOTIFY pgrst, 'reload schema';
COMMIT;
