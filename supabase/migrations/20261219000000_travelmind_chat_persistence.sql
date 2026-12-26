-- Stage 6.17: durable assistant conversations on the existing chat_threads / chat_messages tables.
-- Additive only. Reads stay on the existing owner-scoped SELECT policies. Writes go through two
-- SECURITY DEFINER functions that derive the owner from auth.uid() and verify trip ownership.
-- Rollback: DROP FUNCTION public.chat_begin_turn(uuid, uuid, uuid, text);
--           DROP FUNCTION public.chat_finish_turn(uuid, uuid, uuid, text, jsonb);
--           DROP INDEX public.chat_messages_request_role_key, public.chat_messages_thread_seq_idx;
--           ALTER TABLE public.chat_messages DROP COLUMN seq;   (no data outside the new column is touched)

ALTER TABLE public.chat_messages ADD COLUMN seq bigint GENERATED ALWAYS AS IDENTITY;
CREATE UNIQUE INDEX chat_messages_seq_key ON public.chat_messages (seq);
CREATE INDEX chat_messages_thread_seq_idx ON public.chat_messages (thread_id, seq);
-- One user message and one assistant message per request id and thread (duplicate-submission protection).
CREATE UNIQUE INDEX chat_messages_request_role_key
    ON public.chat_messages (thread_id, role, ((metadata ->> 'request_id')))
    WHERE metadata ? 'request_id';

CREATE FUNCTION public.chat_begin_turn(p_trip_id uuid, p_thread_id uuid, p_request_id uuid, p_content text)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    v_thread uuid := p_thread_id;
    v_created boolean := false;
    v_user public.chat_messages;
    v_reply public.chat_messages;
    v_title text;
BEGIN
    IF auth.uid() IS NULL THEN
        RAISE EXCEPTION USING ERRCODE = '42501', MESSAGE = 'Authentication required';
    END IF;
    IF p_request_id IS NULL OR p_content IS NULL OR length(btrim(p_content)) = 0 OR length(p_content) > 30000 THEN
        RAISE EXCEPTION USING ERRCODE = '22023', MESSAGE = 'Invalid message';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM public.trips t WHERE t.id = p_trip_id AND t.user_id = auth.uid()) THEN
        RAISE EXCEPTION USING ERRCODE = '42501', MESSAGE = 'Trip not found';
    END IF;
    IF v_thread IS NULL THEN
        v_title := left(btrim(regexp_replace(p_content, '\s+', ' ', 'g')), 60);
        INSERT INTO public.chat_threads (trip_id, title)
        VALUES (p_trip_id, CASE WHEN length(v_title) = 0 THEN 'New conversation' ELSE v_title END)
        RETURNING id INTO v_thread;
        v_created := true;
    ELSIF NOT EXISTS (SELECT 1 FROM public.chat_threads c
                      WHERE c.id = v_thread AND c.trip_id = p_trip_id AND c.status = 'active') THEN
        RAISE EXCEPTION USING ERRCODE = '42501', MESSAGE = 'Conversation not found';
    END IF;

    INSERT INTO public.chat_messages (trip_id, thread_id, role, content, metadata)
    VALUES (p_trip_id, v_thread, 'user', p_content, jsonb_build_object('request_id', p_request_id))
    ON CONFLICT (thread_id, role, ((metadata ->> 'request_id'))) WHERE metadata ? 'request_id' DO NOTHING
    RETURNING * INTO v_user;
    IF v_user.id IS NULL THEN
        SELECT * INTO v_user FROM public.chat_messages m
        WHERE m.thread_id = v_thread AND m.role = 'user' AND m.metadata ->> 'request_id' = p_request_id::text;
        SELECT * INTO v_reply FROM public.chat_messages m
        WHERE m.thread_id = v_thread AND m.role = 'assistant' AND m.metadata ->> 'request_id' = p_request_id::text;
    END IF;
    UPDATE public.chat_threads SET updated_at = now() WHERE id = v_thread;
    RETURN jsonb_build_object(
        'thread_id', v_thread, 'created_thread', v_created, 'user_message_id', v_user.id, 'user_seq', v_user.seq,
        'replay', v_reply.id IS NOT NULL,
        'reply', CASE WHEN v_reply.id IS NULL THEN NULL ELSE jsonb_build_object(
            'id', v_reply.id, 'seq', v_reply.seq, 'content', v_reply.content, 'metadata', v_reply.metadata) END);
END;
$$;

CREATE FUNCTION public.chat_finish_turn(p_trip_id uuid, p_thread_id uuid, p_request_id uuid, p_content text, p_metadata jsonb)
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
                             'knowledge_basis', 'model_calls', 'tool_calls']);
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

REVOKE ALL ON FUNCTION public.chat_begin_turn(uuid, uuid, uuid, text) FROM PUBLIC, anon, authenticated, service_role;
REVOKE ALL ON FUNCTION public.chat_finish_turn(uuid, uuid, uuid, text, jsonb) FROM PUBLIC, anon, authenticated, service_role;
GRANT EXECUTE ON FUNCTION public.chat_begin_turn(uuid, uuid, uuid, text) TO authenticated;
GRANT EXECUTE ON FUNCTION public.chat_finish_turn(uuid, uuid, uuid, text, jsonb) TO authenticated;
