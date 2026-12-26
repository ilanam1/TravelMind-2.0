-- Stage 6.23F-R1: allow ONE additional, bounded metadata object (`evidence`) with an assistant message: the signed envelope of
-- read-only informational cards (attraction visitor information, weather, itinerary overview).
-- Additive and non-destructive: no table, column, index, policy or data is changed. Only the body of the existing
-- public.chat_finish_turn(uuid, uuid, uuid, text, jsonb) is replaced (same signature, SECURITY DEFINER, pinned search_path,
-- auth.uid() ownership checks, idempotency on (thread_id, role, request_id), same grants). Every other metadata key keeps its
-- exact previous behaviour. The new key is stored only when it is a JSON object of version 1 not larger than 24000 characters
-- (the message content limit is 30000); anything else is silently dropped, like any other non-allow-listed key. The application seals
-- the object with an HMAC (own key and purpose, bound to trip, thread and request) and verifies it on every read, so a caller cannot
-- make the application display a forged card.
-- Rollback (no data is touched): re-run the CREATE OR REPLACE of chat_finish_turn from
-- 20261221000000_travelmind_chat_evidence_metadata.sql (then delete the schema_migrations row for 20261222000000 if the migration
-- history must match). Stored `evidence` objects are then simply never returned to clients.

CREATE OR REPLACE FUNCTION public.chat_finish_turn(p_trip_id uuid, p_thread_id uuid, p_request_id uuid, p_content text, p_metadata jsonb)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    v_meta jsonb;
    v_msg public.chat_messages;
BEGIN
    IF auth.uid() IS NULL THEN
        RAISE EXCEPTION USING ERRCODE = '42501', MESSAGE = 'Authentication required';
    END IF;
    IF p_content IS NULL OR length(btrim(p_content)) = 0 OR length(p_content) > 30000
       OR jsonb_typeof(COALESCE(p_metadata, '{}'::jsonb)) <> 'object' THEN
        RAISE EXCEPTION USING ERRCODE = '22023', MESSAGE = 'Invalid message';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM public.trips t WHERE t.id = p_trip_id AND t.user_id = auth.uid())
       OR NOT EXISTS (SELECT 1 FROM public.chat_threads c WHERE c.id = p_thread_id AND c.trip_id = p_trip_id)
       OR NOT EXISTS (SELECT 1 FROM public.chat_messages m WHERE m.thread_id = p_thread_id AND m.role = 'user'
                      AND m.metadata ->> 'request_id' = p_request_id::text) THEN
        RAISE EXCEPTION USING ERRCODE = '42501', MESSAGE = 'Conversation not found';
    END IF;
    -- Only a small allowlist of operational references is stored with a message.
    SELECT COALESCE(jsonb_object_agg(e.key, e.value), '{}'::jsonb) INTO v_meta
    FROM jsonb_each(COALESCE(p_metadata, '{}'::jsonb)) e
    WHERE e.key = ANY (ARRAY['outcome', 'language', 'code', 'status', 'entities', 'tools', 'composed',
                             'knowledge_basis', 'model_calls', 'tool_calls'])
       OR (e.key = 'knowledge' AND jsonb_typeof(e.value) = 'object' AND e.value ->> 'v' = '1'
           AND length(e.value::text) <= 8000)
       OR (e.key = 'evidence' AND jsonb_typeof(e.value) = 'object' AND e.value ->> 'v' = '1'
           AND length(e.value::text) <= 24000);
    INSERT INTO public.chat_messages (trip_id, thread_id, role, content, metadata)
    VALUES (p_trip_id, p_thread_id, 'assistant', p_content, v_meta || jsonb_build_object('request_id', p_request_id))
    ON CONFLICT (thread_id, role, ((metadata ->> 'request_id'))) WHERE metadata ? 'request_id' DO NOTHING
    RETURNING * INTO v_msg;
    IF v_msg.id IS NULL THEN
        SELECT * INTO v_msg FROM public.chat_messages m
        WHERE m.thread_id = p_thread_id AND m.role = 'assistant' AND m.metadata ->> 'request_id' = p_request_id::text;
    END IF;
    UPDATE public.chat_threads SET updated_at = now() WHERE id = p_thread_id;
    RETURN jsonb_build_object('id', v_msg.id, 'seq', v_msg.seq, 'content', v_msg.content, 'metadata', v_msg.metadata);
END;
$$;

REVOKE ALL ON FUNCTION public.chat_finish_turn(uuid, uuid, uuid, text, jsonb) FROM PUBLIC, anon, authenticated, service_role;
GRANT EXECUTE ON FUNCTION public.chat_finish_turn(uuid, uuid, uuid, text, jsonb) TO authenticated;
