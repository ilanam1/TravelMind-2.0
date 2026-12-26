BEGIN;

CREATE FUNCTION public.edit_draft_item(
    p_user_id uuid, p_trip_id uuid, p_version_id uuid, p_item_id uuid,
    p_day_id uuid, p_position integer, p_action text, p_to_date date
)
RETURNS boolean
LANGUAGE plpgsql VOLATILE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
SET row_security = off
SET lock_timeout = '3s'
AS $function$
DECLARE
    trip public.trips%ROWTYPE;
    version public.itinerary_versions%ROWTYPE;
    item public.itinerary_items%ROWTYPE;
    sibling public.itinerary_items%ROWTYPE;
    target uuid;
    spare integer;
BEGIN
    SELECT * INTO trip FROM public.trips WHERE id = p_trip_id AND user_id = p_user_id FOR UPDATE;
    IF NOT FOUND THEN RAISE EXCEPTION 'Owned trip not found' USING ERRCODE = '42501'; END IF;
    IF trip.status <> 'draft' THEN RAISE EXCEPTION 'Trip is not a draft' USING ERRCODE = 'TM001'; END IF;
    SELECT * INTO version FROM public.itinerary_versions
    WHERE trip_id = p_trip_id AND status = 'draft' ORDER BY version_number DESC LIMIT 1 FOR UPDATE;
    IF NOT FOUND OR version.id IS DISTINCT FROM p_version_id THEN
        RAISE EXCEPTION 'Draft version changed' USING ERRCODE = 'TM007';
    END IF;
    SELECT * INTO item FROM public.itinerary_items
    WHERE id = p_item_id AND trip_id = p_trip_id AND version_id = version.id FOR UPDATE;
    IF NOT FOUND OR item.is_locked OR item.day_id IS DISTINCT FROM p_day_id
        OR item.position IS DISTINCT FROM p_position THEN
        RAISE EXCEPTION 'Draft item changed or is locked' USING ERRCODE = 'TM007';
    END IF;

    IF p_action = 'remove' THEN
        DELETE FROM public.itinerary_items WHERE id = item.id;
    ELSIF p_action = 'move' THEN
        target := (public.initialize_draft_itinerary(p_user_id, p_trip_id, p_to_date) ->> 'day_id')::uuid;
        IF target = item.day_id THEN RETURN true; END IF;
        IF EXISTS (SELECT 1 FROM public.itinerary_items
                   WHERE version_id = version.id AND day_id = target AND poi_id = item.poi_id) THEN
            RAISE EXCEPTION 'Destination day already contains this attraction' USING ERRCODE = 'TM008';
        END IF;
        SELECT coalesce(max(position), 0)::bigint + 1 INTO spare
          FROM public.itinerary_items WHERE version_id = version.id AND day_id = target;
        UPDATE public.itinerary_items SET day_id = target, position = spare WHERE id = item.id;
    ELSIF p_action IN ('up', 'down') THEN
        SELECT * INTO sibling FROM public.itinerary_items
        WHERE version_id = version.id AND day_id = item.day_id
          AND ((p_action = 'up' AND position < p_position) OR (p_action = 'down' AND position > p_position))
        ORDER BY CASE WHEN p_action = 'up' THEN -position ELSE position END LIMIT 1 FOR UPDATE;
        IF NOT FOUND THEN RETURN true; END IF;
        IF sibling.is_locked THEN
            RAISE EXCEPTION 'Adjacent draft item is locked' USING ERRCODE = 'TM007';
        END IF;
        SELECT max(position)::bigint + 1 INTO spare
          FROM public.itinerary_items WHERE version_id = version.id AND day_id = item.day_id;
        UPDATE public.itinerary_items SET position = spare WHERE id = item.id;
        UPDATE public.itinerary_items SET position = item.position WHERE id = sibling.id;
        UPDATE public.itinerary_items SET position = sibling.position WHERE id = item.id;
    ELSE
        RAISE EXCEPTION 'Unsupported draft edit' USING ERRCODE = '22023';
    END IF;
    RETURN true;
END;
$function$;

REVOKE ALL ON FUNCTION public.edit_draft_item(uuid, uuid, uuid, uuid, uuid, integer, text, date)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.edit_draft_item(uuid, uuid, uuid, uuid, uuid, integer, text, date)
    TO service_role;
NOTIFY pgrst, 'reload schema';
COMMIT;
