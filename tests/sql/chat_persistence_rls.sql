-- Disposable-database test for 20261219000000_travelmind_chat_persistence.sql.
-- Run against a schema-only copy (never the owner's database). Prints PASS/FAIL rows.
\set ON_ERROR_STOP off
CREATE TEMP TABLE results(name text, ok boolean);
SELECT set_config('request.jwt.claims', '{}', false);
-- Two synthetic users and trips (inserted as the table owner).
INSERT INTO auth.users (id, instance_id, aud, role, email) VALUES
  ('aaaaaaaa-0000-4000-8000-000000000001', '00000000-0000-0000-0000-000000000000', 'authenticated', 'authenticated', 'a@example.test'),
  ('bbbbbbbb-0000-4000-8000-000000000002', '00000000-0000-0000-0000-000000000000', 'authenticated', 'authenticated', 'b@example.test')
ON CONFLICT DO NOTHING;
INSERT INTO public.trips (id, user_id, title) VALUES
  ('a1a1a1a1-0000-4000-8000-000000000001', 'aaaaaaaa-0000-4000-8000-000000000001', 'A trip'),
  ('b2b2b2b2-0000-4000-8000-000000000002', 'bbbbbbbb-0000-4000-8000-000000000002', 'B trip');
GRANT INSERT, SELECT ON pg_temp.results TO authenticated, anon;

-- User A: start a turn (creates a thread), replay the same request id, finish the turn.
SET ROLE authenticated;
SELECT set_config('request.jwt.claims', '{"sub":"aaaaaaaa-0000-4000-8000-000000000001","role":"authenticated"}', false);
SELECT (public.chat_begin_turn('a1a1a1a1-0000-4000-8000-000000000001', NULL, 'c0000000-0000-4000-8000-000000000001', 'מה מזג האוויר היום?') ->> 'thread_id') AS thread \gset
INSERT INTO pg_temp.results SELECT 'begin creates thread', :'thread' IS NOT NULL;
SELECT public.chat_begin_turn('a1a1a1a1-0000-4000-8000-000000000001', :'thread', 'c0000000-0000-4000-8000-000000000001', 'מה מזג האוויר היום?') ->> 'user_message_id' AS first \gset
SELECT public.chat_begin_turn('a1a1a1a1-0000-4000-8000-000000000001', :'thread', 'c0000000-0000-4000-8000-000000000001', 'מה מזג האוויר היום?') ->> 'user_message_id' AS second \gset
INSERT INTO pg_temp.results SELECT 'duplicate request id is idempotent', :'first' = :'second';
INSERT INTO pg_temp.results SELECT 'only one user message stored', (SELECT count(*) FROM public.chat_messages WHERE thread_id = :'thread'::uuid) = 1;
SELECT public.chat_finish_turn('a1a1a1a1-0000-4000-8000-000000000001', :'thread', 'c0000000-0000-4000-8000-000000000001', 'תשובה', '{"outcome":"answered","secret":"x","language":"he"}') ->> 'id' AS reply1 \gset
SELECT public.chat_finish_turn('a1a1a1a1-0000-4000-8000-000000000001', :'thread', 'c0000000-0000-4000-8000-000000000001', 'other', '{}') ->> 'id' AS reply2 \gset
INSERT INTO pg_temp.results SELECT 'finish is idempotent', :'reply1' = :'reply2';
INSERT INTO pg_temp.results SELECT 'metadata allowlist drops unknown keys',
  (SELECT NOT (metadata ? 'secret') AND metadata ? 'outcome' FROM public.chat_messages WHERE id = :'reply1'::uuid);
INSERT INTO pg_temp.results SELECT 'replay returns stored reply',
  (public.chat_begin_turn('a1a1a1a1-0000-4000-8000-000000000001', :'thread', 'c0000000-0000-4000-8000-000000000001', 'x') ->> 'replay')::boolean;
INSERT INTO pg_temp.results SELECT 'owner can read own messages in order',
  (SELECT array_agg(role ORDER BY seq) = ARRAY['user','assistant'] FROM public.chat_messages WHERE thread_id = :'thread'::uuid);

SELECT set_config('app.athread', :'thread', false);
-- User B cannot read, append to, or finish in A's thread, nor attach to A's trip.
SELECT set_config('request.jwt.claims', '{"sub":"bbbbbbbb-0000-4000-8000-000000000002","role":"authenticated"}', false);
INSERT INTO pg_temp.results SELECT 'B cannot read A threads', (SELECT count(*) FROM public.chat_threads) = 0;
INSERT INTO pg_temp.results SELECT 'B cannot read A messages', (SELECT count(*) FROM public.chat_messages) = 0;
DO $$ BEGIN
  PERFORM public.chat_begin_turn('a1a1a1a1-0000-4000-8000-000000000001', NULL, 'c0000000-0000-4000-8000-000000000009', 'intrude');
  INSERT INTO pg_temp.results VALUES ('B cannot start a turn on A trip', false);
EXCEPTION WHEN insufficient_privilege THEN INSERT INTO pg_temp.results VALUES ('B cannot start a turn on A trip', true); END $$;
DO $$ BEGIN
  PERFORM public.chat_begin_turn('b2b2b2b2-0000-4000-8000-000000000002', current_setting('app.athread')::uuid, 'c0000000-0000-4000-8000-00000000000a', 'cross-trip thread');
  INSERT INTO pg_temp.results VALUES ('B cannot reuse A thread on own trip', false);
EXCEPTION WHEN OTHERS THEN INSERT INTO pg_temp.results VALUES ('B cannot reuse A thread on own trip', true); END $$;
DO $$ BEGIN
  INSERT INTO public.chat_messages (trip_id, thread_id, role, content) VALUES ('b2b2b2b2-0000-4000-8000-000000000002', gen_random_uuid(), 'user', 'direct');
  INSERT INTO pg_temp.results VALUES ('direct INSERT is denied', false);
EXCEPTION WHEN insufficient_privilege THEN INSERT INTO pg_temp.results VALUES ('direct INSERT is denied', true); END $$;
RESET ROLE;
SET ROLE anon;
DO $$ BEGIN
  PERFORM public.chat_begin_turn('a1a1a1a1-0000-4000-8000-000000000001', NULL, 'c0000000-0000-4000-8000-00000000000b', 'anon');
  INSERT INTO pg_temp.results VALUES ('anon cannot execute', false);
EXCEPTION WHEN insufficient_privilege THEN INSERT INTO pg_temp.results VALUES ('anon cannot execute', true); END $$;
RESET ROLE;
SELECT CASE WHEN ok THEN 'PASS' ELSE 'FAIL' END AS result, name FROM pg_temp.results ORDER BY 1 DESC, 2;
