SET local check_function_bodies = off;

ALTER DEFAULT PRIVILEGES FOR ROLE "postgres" IN SCHEMA "public" REVOKE ALL ON SEQUENCES FROM "anon";

ALTER DEFAULT PRIVILEGES FOR ROLE "postgres" IN SCHEMA "public" REVOKE ALL ON SEQUENCES FROM "authenticated";

ALTER DEFAULT PRIVILEGES FOR ROLE "postgres" IN SCHEMA "public" REVOKE ALL ON SEQUENCES FROM "service_role";

ALTER DEFAULT PRIVILEGES FOR ROLE "postgres" IN SCHEMA "public" REVOKE ALL ON FUNCTIONS FROM "anon";

ALTER DEFAULT PRIVILEGES FOR ROLE "postgres" IN SCHEMA "public" REVOKE ALL ON FUNCTIONS FROM "authenticated";

ALTER DEFAULT PRIVILEGES FOR ROLE "postgres" IN SCHEMA "public" REVOKE ALL ON FUNCTIONS FROM "service_role";

ALTER DEFAULT PRIVILEGES FOR ROLE "postgres" IN SCHEMA "public" REVOKE ALL ON TABLES FROM "anon";

ALTER DEFAULT PRIVILEGES FOR ROLE "postgres" IN SCHEMA "public" REVOKE ALL ON TABLES FROM "authenticated";

ALTER DEFAULT PRIVILEGES FOR ROLE "postgres" IN SCHEMA "public" REVOKE ALL ON TABLES FROM "service_role";

CREATE EXTENSION "vector" SCHEMA "extensions";

CREATE TABLE "public"."attraction_ratings" (
  "id"            uuid                     NOT NULL DEFAULT gen_random_uuid(),
  "visit_id"      uuid                     NOT NULL,
  "user_id"       uuid                     NOT NULL,
  "rating"        smallint                 NOT NULL,
  "feedback_text" text,
  "feedback_tags" text[]                   NOT NULL DEFAULT ARRAY[]::text[],
  "created_at"    timestamp with time zone NOT NULL DEFAULT now(),
  "updated_at"    timestamp with time zone NOT NULL DEFAULT now(),
  CONSTRAINT "attraction_ratings_feedback_text_check" CHECK (((feedback_text IS NULL) OR (length(feedback_text) <= 3000))),
  CONSTRAINT "attraction_ratings_pkey" PRIMARY KEY (id),
  CONSTRAINT "attraction_ratings_rating_check" CHECK (((rating >= 1) AND (rating <= 5))),
  CONSTRAINT "attraction_ratings_visit_id_key" UNIQUE (visit_id),
  CONSTRAINT "valid_feedback_tags" CHECK (((array_position(feedback_tags, NULL::text) IS NULL) AND (cardinality(feedback_tags) <= 20)))
);

ALTER TABLE "public"."attraction_ratings"
  ENABLE ROW LEVEL SECURITY;

REVOKE ALL ON TABLE "public"."attraction_ratings" FROM "anon";

CREATE TABLE "public"."change_proposals" (
  "id"                 uuid                     NOT NULL DEFAULT gen_random_uuid(),
  "trip_id"            uuid                     NOT NULL,
  "base_version_id"    uuid                     NOT NULL,
  "thread_id"          uuid,
  "source_message_id"  uuid,
  "target_day_id"      uuid,
  "proposed_payload"   jsonb                    NOT NULL,
  "change_summary"     text                     NOT NULL,
  "validation_report"  jsonb                    NOT NULL DEFAULT '{}'::jsonb,
  "status"             text                     NOT NULL DEFAULT 'pending'::text,
  "applied_version_id" uuid,
  "created_at"         timestamp with time zone NOT NULL DEFAULT now(),
  "reviewed_at"        timestamp with time zone,
  "expires_at"         timestamp with time zone,
  CONSTRAINT "change_proposals_change_summary_check" CHECK (((length(TRIM(BOTH FROM change_summary)) > 0) AND (length(change_summary) <= 5000))),
  CONSTRAINT "change_proposals_pkey" PRIMARY KEY (id),
  CONSTRAINT "change_proposals_proposed_payload_check" CHECK ((jsonb_typeof(proposed_payload) = 'object'::text)),
  CONSTRAINT "change_proposals_status_check" CHECK ((status = ANY (ARRAY['pending'::text, 'approved'::text, 'rejected'::text, 'stale'::text, 'failed'::text]))),
  CONSTRAINT "change_proposals_validation_report_check" CHECK ((jsonb_typeof(validation_report) = 'object'::text)),
  CONSTRAINT "proposal_message_requires_thread" CHECK (((source_message_id IS NULL) OR (thread_id IS NOT NULL))),
  CONSTRAINT "valid_applied_version" CHECK ((((status = 'approved'::text) AND (applied_version_id IS NOT NULL) AND (reviewed_at IS
    NOT NULL)) OR ((status <> 'approved'::text) AND (applied_version_id IS NULL)))),
  CONSTRAINT "valid_expiration" CHECK (((expires_at IS NULL) OR (expires_at > created_at)))
);

ALTER TABLE "public"."change_proposals"
  ENABLE ROW LEVEL SECURITY;

REVOKE ALL ON TABLE "public"."change_proposals" FROM "anon";

CREATE TABLE "public"."chat_messages" (
  "id"         uuid                     NOT NULL DEFAULT gen_random_uuid(),
  "trip_id"    uuid                     NOT NULL,
  "thread_id"  uuid                     NOT NULL,
  "role"       text                     NOT NULL,
  "content"    text                     NOT NULL,
  "metadata"   jsonb                    NOT NULL DEFAULT '{}'::jsonb,
  "created_at" timestamp with time zone NOT NULL DEFAULT now(),
  CONSTRAINT "chat_messages_content_check" CHECK (((length(TRIM(BOTH FROM content)) > 0) AND (length(content) <= 30000))),
  CONSTRAINT "chat_messages_metadata_check" CHECK ((jsonb_typeof(metadata) = 'object'::text)),
  CONSTRAINT "chat_messages_pkey" PRIMARY KEY (id),
  CONSTRAINT "chat_messages_role_check" CHECK ((role = ANY (ARRAY['user'::text, 'assistant'::text, 'tool'::text]))),
  CONSTRAINT "unique_message_thread_trip" UNIQUE (id, thread_id, trip_id),
  CONSTRAINT "unique_message_trip" UNIQUE (id, trip_id)
);

ALTER TABLE "public"."chat_messages"
  ENABLE ROW LEVEL SECURITY;

REVOKE ALL ON TABLE "public"."chat_messages" FROM "anon";

CREATE TABLE "public"."chat_threads" (
  "id"         uuid                     NOT NULL DEFAULT gen_random_uuid(),
  "trip_id"    uuid                     NOT NULL,
  "title"      text                     NOT NULL DEFAULT 'New conversation'::text,
  "status"     text                     NOT NULL DEFAULT 'active'::text,
  "created_at" timestamp with time zone NOT NULL DEFAULT now(),
  "updated_at" timestamp with time zone NOT NULL DEFAULT now(),
  CONSTRAINT "chat_threads_pkey" PRIMARY KEY (id),
  CONSTRAINT "chat_threads_status_check" CHECK ((status = ANY (ARRAY['active'::text, 'archived'::text]))),
  CONSTRAINT "chat_threads_title_check" CHECK (((length(TRIM(BOTH FROM title)) >= 1) AND (length(TRIM(BOTH FROM title)) <= 200))),
  CONSTRAINT "unique_thread_trip" UNIQUE (id, trip_id)
);

ALTER TABLE "public"."chat_threads"
  ENABLE ROW LEVEL SECURITY;

REVOKE ALL ON TABLE "public"."chat_threads" FROM "anon";

CREATE TABLE "public"."itinerary_items" (
  "id"                         uuid                     NOT NULL DEFAULT gen_random_uuid(),
  "trip_id"                    uuid                     NOT NULL,
  "version_id"                 uuid                     NOT NULL,
  "day_id"                     uuid                     NOT NULL,
  "poi_id"                     uuid                     NOT NULL,
  "position"                   integer                  NOT NULL,
  "planned_start"              time without time zone,
  "planned_end"                time without time zone,
  "estimated_duration_minutes" integer,
  "estimated_travel_minutes"   integer,
  "is_locked"                  boolean                  NOT NULL DEFAULT false,
  "planning_notes"             text,
  "created_at"                 timestamp with time zone NOT NULL DEFAULT now(),
  CONSTRAINT "itinerary_items_estimated_duration_minutes_check" CHECK ((estimated_duration_minutes > 0)),
  CONSTRAINT "itinerary_items_estimated_travel_minutes_check" CHECK ((estimated_travel_minutes >= 0)),
  CONSTRAINT "itinerary_items_pkey" PRIMARY KEY (id),
  CONSTRAINT "itinerary_items_position_check" CHECK (("position" > 0)),
  CONSTRAINT "unique_item_position" UNIQUE (version_id, day_id, "position"),
  CONSTRAINT "unique_item_trip_poi" UNIQUE (id, trip_id, poi_id),
  CONSTRAINT "valid_planned_times" CHECK (((planned_start IS NULL) OR (planned_end IS NULL) OR (planned_end > planned_start)))
);

ALTER TABLE "public"."itinerary_items"
  ENABLE ROW LEVEL SECURITY;

REVOKE ALL ON TABLE "public"."itinerary_items" FROM "anon";

CREATE TABLE "public"."itinerary_versions" (
  "id"             uuid                     NOT NULL DEFAULT gen_random_uuid(),
  "trip_id"        uuid                     NOT NULL,
  "version_number" integer                  NOT NULL,
  "status"         text                     NOT NULL DEFAULT 'draft'::text,
  "change_summary" text,
  "created_at"     timestamp with time zone NOT NULL DEFAULT now(),
  "activated_at"   timestamp with time zone,
  CONSTRAINT "itinerary_versions_pkey" PRIMARY KEY (id),
  CONSTRAINT "itinerary_versions_status_check" CHECK ((status = ANY (ARRAY['draft'::text, 'active'::text, 'superseded'::text]))),
  CONSTRAINT "itinerary_versions_version_number_check" CHECK ((version_number > 0)),
  CONSTRAINT "unique_trip_version" UNIQUE (trip_id, version_number),
  CONSTRAINT "unique_version_trip" UNIQUE (id, trip_id),
  CONSTRAINT "valid_activation" CHECK ((((status = 'draft'::text) AND (activated_at IS NULL)) OR ((status = ANY (ARRAY['active'::text, 'superseded'::text])) AND (activated_at IS
    NOT NULL))))
);

ALTER TABLE "public"."itinerary_versions"
  ENABLE ROW LEVEL SECURITY;

REVOKE ALL ON TABLE "public"."itinerary_versions" FROM "anon";

CREATE TABLE "public"."knowledge_chunks" (
  "id"              uuid                     NOT NULL DEFAULT gen_random_uuid(),
  "document_id"     uuid                     NOT NULL,
  "chunk_index"     integer                  NOT NULL,
  "section_title"   text,
  "content"         text                     NOT NULL,
  "token_count"     integer,
  "embedding"       extensions.vector(1536),
  "embedding_model" text                     NOT NULL DEFAULT 'text-embedding-3-small'::text,
  "metadata"        jsonb                    NOT NULL DEFAULT '{}'::jsonb,
  "created_at"      timestamp with time zone NOT NULL DEFAULT now(),
  CONSTRAINT "knowledge_chunks_chunk_index_check" CHECK ((chunk_index >= 0)),
  CONSTRAINT "knowledge_chunks_content_check" CHECK ((length(TRIM(BOTH FROM content)) > 0)),
  CONSTRAINT "knowledge_chunks_metadata_check" CHECK ((jsonb_typeof(metadata) = 'object'::text)),
  CONSTRAINT "knowledge_chunks_pkey" PRIMARY KEY (id),
  CONSTRAINT "knowledge_chunks_token_count_check" CHECK ((token_count > 0)),
  CONSTRAINT "unique_document_chunk" UNIQUE (document_id, chunk_index),
  CONSTRAINT "valid_embedding_model" CHECK (((embedding IS NULL) OR (embedding_model = 'text-embedding-3-small'::text)))
);

ALTER TABLE "public"."knowledge_chunks"
  ENABLE ROW LEVEL SECURITY;

REVOKE ALL ON TABLE "public"."knowledge_chunks" FROM "anon", "authenticated";

CREATE TABLE "public"."knowledge_documents" (
  "id"                 uuid                     NOT NULL DEFAULT gen_random_uuid(),
  "source_name"        text                     NOT NULL,
  "source_document_id" text                     NOT NULL,
  "title"              text                     NOT NULL,
  "source_url"         text,
  "language_code"      text                     NOT NULL DEFAULT 'en'::text,
  "country_code"       text,
  "destination_name"   text,
  "document_type"      text                     NOT NULL DEFAULT 'article'::text,
  "source_license"     text,
  "content_hash"       text,
  "metadata"           jsonb                    NOT NULL DEFAULT '{}'::jsonb,
  "ingestion_status"   text                     NOT NULL DEFAULT 'pending'::text,
  "created_at"         timestamp with time zone NOT NULL DEFAULT now(),
  "updated_at"         timestamp with time zone NOT NULL DEFAULT now(),
  CONSTRAINT "knowledge_documents_country_code_check" CHECK (((country_code IS NULL) OR (country_code ~ '^[A-Z]{2}$'::text))),
  CONSTRAINT "knowledge_documents_ingestion_status_check" CHECK ((ingestion_status = ANY (ARRAY['pending'::text, 'processing'::text, 'ready'::text, 'failed'::text]))),
  CONSTRAINT "knowledge_documents_metadata_check" CHECK ((jsonb_typeof(metadata) = 'object'::text)),
  CONSTRAINT "knowledge_documents_pkey" PRIMARY KEY (id),
  CONSTRAINT "knowledge_documents_source_document_id_check" CHECK ((length(TRIM(BOTH FROM source_document_id)) > 0)),
  CONSTRAINT "knowledge_documents_source_name_check" CHECK ((length(TRIM(BOTH FROM source_name)) > 0)),
  CONSTRAINT "knowledge_documents_title_check" CHECK ((length(TRIM(BOTH FROM title)) > 0)),
  CONSTRAINT "unique_knowledge_document" UNIQUE (source_name, source_document_id)
);

ALTER TABLE "public"."knowledge_documents"
  ENABLE ROW LEVEL SECURITY;

REVOKE ALL ON TABLE "public"."knowledge_documents" FROM "anon", "authenticated";

CREATE TABLE "public"."learned_preferences" (
  "id"                uuid                     NOT NULL DEFAULT gen_random_uuid(),
  "user_id"           uuid                     NOT NULL,
  "feature_key"       text                     NOT NULL,
  "preference_score"  numeric(6,5)             NOT NULL DEFAULT 0,
  "confidence"        numeric(6,5)             NOT NULL DEFAULT 0,
  "evidence_count"    integer                  NOT NULL DEFAULT 0,
  "algorithm_version" text                     NOT NULL DEFAULT 'v1'::text,
  "updated_at"        timestamp with time zone NOT NULL DEFAULT now(),
  CONSTRAINT "learned_preferences_confidence_check" CHECK (((confidence >= (0)::numeric) AND (confidence <= (1)::numeric))),
  CONSTRAINT "learned_preferences_evidence_count_check" CHECK ((evidence_count >= 0)),
  CONSTRAINT "learned_preferences_feature_key_check" CHECK ((length(TRIM(BOTH FROM feature_key)) > 0)),
  CONSTRAINT "learned_preferences_pkey" PRIMARY KEY (id),
  CONSTRAINT "learned_preferences_preference_score_check" CHECK (((preference_score >= ('-1'::integer)::numeric) AND (preference_score <= (1)::numeric))),
  CONSTRAINT "unique_learned_feature" UNIQUE (user_id, feature_key)
);

ALTER TABLE "public"."learned_preferences"
  ENABLE ROW LEVEL SECURITY;

REVOKE ALL ON TABLE "public"."learned_preferences" FROM "anon";

CREATE TABLE "public"."poi_catalog" (
  "id"                  uuid                     NOT NULL DEFAULT gen_random_uuid(),
  "name"                text                     NOT NULL,
  "country_code"        text,
  "city"                text,
  "latitude"            double precision         NOT NULL,
  "longitude"           double precision         NOT NULL,
  "category"            text,
  "description"         text,
  "origin"              text                     NOT NULL,
  "verification_status" text                     NOT NULL DEFAULT 'unverified'::text,
  "attributes"          jsonb                    NOT NULL DEFAULT '{}'::jsonb,
  "created_at"          timestamp with time zone NOT NULL DEFAULT now(),
  "updated_at"          timestamp with time zone NOT NULL DEFAULT now(),
  CONSTRAINT "poi_catalog_attributes_check" CHECK ((jsonb_typeof(attributes) = 'object'::text)),
  CONSTRAINT "poi_catalog_country_code_check" CHECK ((country_code ~ '^[A-Z]{2}$'::text)),
  CONSTRAINT "poi_catalog_latitude_check" CHECK (((latitude >= ('-90'::integer)::double precision) AND (latitude <= (90)::double precision))),
  CONSTRAINT "poi_catalog_longitude_check" CHECK (((longitude >= ('-180'::integer)::double precision) AND (longitude <= (180)::double precision))),
  CONSTRAINT "poi_catalog_name_check" CHECK ((length(TRIM(BOTH FROM name)) > 0)),
  CONSTRAINT "poi_catalog_origin_check" CHECK ((origin = ANY (ARRAY['local'::text, 'external'::text]))),
  CONSTRAINT "poi_catalog_pkey" PRIMARY KEY (id),
  CONSTRAINT "poi_catalog_verification_status_check" CHECK ((verification_status = ANY (ARRAY['unverified'::text, 'partially_verified'::text, 'verified'::text])))
);

ALTER TABLE "public"."poi_catalog"
  ENABLE ROW LEVEL SECURITY;

REVOKE ALL ON TABLE "public"."poi_catalog" FROM "anon";

CREATE TABLE "public"."poi_sources" (
  "id"               uuid                     NOT NULL DEFAULT gen_random_uuid(),
  "poi_id"           uuid                     NOT NULL,
  "source_name"      text                     NOT NULL,
  "source_record_id" text                     NOT NULL,
  "source_url"       text,
  "retrieved_at"     timestamp with time zone NOT NULL DEFAULT now(),
  "source_metadata"  jsonb                    NOT NULL DEFAULT '{}'::jsonb,
  CONSTRAINT "poi_sources_pkey" PRIMARY KEY (id),
  CONSTRAINT "poi_sources_source_metadata_check" CHECK ((jsonb_typeof(source_metadata) = 'object'::text)),
  CONSTRAINT "poi_sources_source_name_check" CHECK ((length(TRIM(BOTH FROM source_name)) > 0)),
  CONSTRAINT "poi_sources_source_record_id_check" CHECK ((length(TRIM(BOTH FROM source_record_id)) > 0)),
  CONSTRAINT "unique_poi_source" UNIQUE (source_name, source_record_id)
);

ALTER TABLE "public"."poi_sources"
  ENABLE ROW LEVEL SECURITY;

REVOKE ALL ON TABLE "public"."poi_sources" FROM "anon";

CREATE TABLE "public"."profiles" (
  "id"                 uuid                     NOT NULL,
  "display_name"       text,
  "preferred_language" text                     NOT NULL DEFAULT 'en'::text,
  "created_at"         timestamp with time zone NOT NULL DEFAULT now(),
  "updated_at"         timestamp with time zone NOT NULL DEFAULT now(),
  CONSTRAINT "profiles_pkey" PRIMARY KEY (id),
  CONSTRAINT "profiles_preferred_language_check" CHECK ((preferred_language = 'en'::text))
);

ALTER TABLE "public"."profiles"
  ENABLE ROW LEVEL SECURITY;

REVOKE ALL ON TABLE "public"."profiles" FROM "anon";

CREATE TABLE "public"."trip_days" (
  "id"             uuid                     NOT NULL DEFAULT gen_random_uuid(),
  "trip_id"        uuid                     NOT NULL,
  "destination_id" uuid,
  "day_number"     integer                  NOT NULL,
  "trip_date"      date                     NOT NULL,
  "notes"          text,
  "created_at"     timestamp with time zone NOT NULL DEFAULT now(),
  CONSTRAINT "trip_days_day_number_check" CHECK ((day_number > 0)),
  CONSTRAINT "trip_days_pkey" PRIMARY KEY (id),
  CONSTRAINT "unique_day_trip" UNIQUE (id, trip_id),
  CONSTRAINT "unique_trip_day_date" UNIQUE (trip_id, trip_date),
  CONSTRAINT "unique_trip_day_number" UNIQUE (trip_id, day_number)
);

ALTER TABLE "public"."trip_days"
  ENABLE ROW LEVEL SECURITY;

REVOKE ALL ON TABLE "public"."trip_days" FROM "anon";

CREATE TABLE "public"."trip_destinations" (
  "id"                uuid                     NOT NULL DEFAULT gen_random_uuid(),
  "trip_id"           uuid                     NOT NULL,
  "destination_name"  text                     NOT NULL,
  "country_code"      text,
  "latitude"          double precision,
  "longitude"         double precision,
  "timezone"          text,
  "destination_order" integer                  NOT NULL,
  "resolution_status" text                     NOT NULL DEFAULT 'pending'::text,
  "created_at"        timestamp with time zone NOT NULL DEFAULT now(),
  CONSTRAINT "destination_coordinates_pair" CHECK (((latitude IS NULL) = (longitude IS NULL))),
  CONSTRAINT "trip_destinations_country_code_check" CHECK ((country_code ~ '^[A-Z]{2}$'::text)),
  CONSTRAINT "trip_destinations_destination_name_check" CHECK ((length(TRIM(BOTH FROM destination_name)) > 0)),
  CONSTRAINT "trip_destinations_destination_order_check" CHECK ((destination_order > 0)),
  CONSTRAINT "trip_destinations_latitude_check" CHECK (((latitude >= ('-90'::integer)::double precision) AND (latitude <= (90)::double precision))),
  CONSTRAINT "trip_destinations_longitude_check" CHECK (((longitude >= ('-180'::integer)::double precision) AND (longitude <= (180)::double precision))),
  CONSTRAINT "trip_destinations_pkey" PRIMARY KEY (id),
  CONSTRAINT "trip_destinations_resolution_status_check" CHECK ((resolution_status = ANY (ARRAY['pending'::text, 'resolved'::text, 'unresolved'::text]))),
  CONSTRAINT "unique_destination_order" UNIQUE (trip_id, destination_order),
  CONSTRAINT "unique_destination_trip" UNIQUE (id, trip_id)
);

ALTER TABLE "public"."trip_destinations"
  ENABLE ROW LEVEL SECURITY;

REVOKE ALL ON TABLE "public"."trip_destinations" FROM "anon";

CREATE TABLE "public"."trips" (
  "id"               uuid                     NOT NULL DEFAULT gen_random_uuid(),
  "user_id"          uuid                     NOT NULL,
  "title"            text                     NOT NULL,
  "status"           text                     NOT NULL DEFAULT 'draft'::text,
  "start_date"       date,
  "end_date"         date,
  "travelers_count"  integer                  NOT NULL DEFAULT 1,
  "budget_amount"    numeric(12,2),
  "budget_currency"  text,
  "budget_scope"     text,
  "trip_preferences" jsonb                    NOT NULL DEFAULT '{}'::jsonb,
  "created_at"       timestamp with time zone NOT NULL DEFAULT now(),
  "updated_at"       timestamp with time zone NOT NULL DEFAULT now(),
  CONSTRAINT "trips_budget_amount_check" CHECK ((budget_amount >= (0)::numeric)),
  CONSTRAINT "trips_budget_scope_check" CHECK ((budget_scope = ANY (ARRAY['total'::text, 'per_person'::text]))),
  CONSTRAINT "trips_pkey" PRIMARY KEY (id),
  CONSTRAINT "trips_status_check" CHECK ((status = ANY (ARRAY['draft'::text, 'planning'::text, 'active'::text, 'completed'::text, 'archived'::text]))),
  CONSTRAINT "trips_title_check" CHECK ((length(TRIM(BOTH FROM title)) > 0)),
  CONSTRAINT "trips_travelers_count_check" CHECK ((travelers_count > 0)),
  CONSTRAINT "trips_trip_preferences_check" CHECK ((jsonb_typeof(trip_preferences) = 'object'::text)),
  CONSTRAINT "unique_trip_user" UNIQUE (id, user_id),
  CONSTRAINT "valid_budget" CHECK ((((budget_amount IS NULL) AND (budget_currency IS NULL) AND (budget_scope IS NULL)) OR ((budget_amount IS
    NOT NULL) AND (budget_currency ~ '^[A-Z]{3}$'::text) AND (budget_scope IS NOT NULL)))),
  CONSTRAINT "valid_trip_dates" CHECK (((start_date IS NULL) OR (end_date IS NULL) OR (end_date >= start_date)))
);

ALTER TABLE "public"."trips"
  ENABLE ROW LEVEL SECURITY;

REVOKE ALL ON TABLE "public"."trips" FROM "anon";

CREATE TABLE "public"."user_preferences" (
  "user_id"                uuid                     NOT NULL,
  "interests"              jsonb                    NOT NULL DEFAULT '{}'::jsonb,
  "preferred_pace"         text                     NOT NULL DEFAULT 'moderate'::text,
  "preferred_transport"    text                     NOT NULL DEFAULT 'mixed'::text,
  "additional_preferences" jsonb                    NOT NULL DEFAULT '{}'::jsonb,
  "created_at"             timestamp with time zone NOT NULL DEFAULT now(),
  "updated_at"             timestamp with time zone NOT NULL DEFAULT now(),
  CONSTRAINT "user_preferences_additional_preferences_check" CHECK ((jsonb_typeof(additional_preferences) = 'object'::text)),
  CONSTRAINT "user_preferences_interests_check" CHECK ((jsonb_typeof(interests) = 'object'::text)),
  CONSTRAINT "user_preferences_pkey" PRIMARY KEY (user_id),
  CONSTRAINT "user_preferences_preferred_pace_check" CHECK ((preferred_pace = ANY (ARRAY['relaxed'::text, 'moderate'::text, 'intensive'::text]))),
  CONSTRAINT "user_preferences_preferred_transport_check" CHECK ((preferred_transport = ANY (ARRAY['walking'::text, 'public_transit'::text, 'car'::text, 'mixed'::text])))
);

ALTER TABLE "public"."user_preferences"
  ENABLE ROW LEVEL SECURITY;

REVOKE ALL ON TABLE "public"."user_preferences" FROM "anon";

CREATE TABLE "public"."visit_records" (
  "id"                uuid                     NOT NULL DEFAULT gen_random_uuid(),
  "user_id"           uuid                     NOT NULL,
  "trip_id"           uuid                     NOT NULL,
  "poi_id"            uuid                     NOT NULL,
  "itinerary_item_id" uuid                     NOT NULL,
  "completed_at"      timestamp with time zone NOT NULL DEFAULT now(),
  "created_at"        timestamp with time zone NOT NULL DEFAULT now(),
  CONSTRAINT "unique_visit_owner" UNIQUE (id, user_id),
  CONSTRAINT "visit_records_pkey" PRIMARY KEY (id)
);

ALTER TABLE "public"."visit_records"
  ENABLE ROW LEVEL SECURITY;

REVOKE ALL ON TABLE "public"."visit_records" FROM "anon";

CREATE OR REPLACE FUNCTION public.handle_new_user()
  RETURNS TRIGGER
  LANGUAGE plpgsql
  SECURITY DEFINER
  SET search_path TO ''
  AS $function$
BEGIN
    INSERT INTO public.profiles (id, display_name)
    VALUES (
        NEW.id,
        NULLIF(
            trim(NEW.raw_user_meta_data ->> 'full_name'),
            ''
        )
    );

    INSERT INTO public.user_preferences (user_id)
    VALUES (NEW.id);

    RETURN NEW;
END;
$function$;

REVOKE ALL ON FUNCTION "public"."handle_new_user"() FROM PUBLIC, "anon", "authenticated", "service_role";

CREATE OR REPLACE FUNCTION public.protect_published_items()
  RETURNS TRIGGER
  LANGUAGE plpgsql
  SET search_path TO ''
  AS $function$
DECLARE
    old_status TEXT;
    new_status TEXT;
BEGIN

    IF TG_OP IN ('UPDATE', 'DELETE') THEN

        SELECT status INTO old_status
        FROM public.itinerary_versions
        WHERE id = OLD.version_id
        FOR UPDATE;

        IF old_status IS DISTINCT FROM 'draft' THEN
            RAISE EXCEPTION
                'Cannot modify published itinerary items';
        END IF;

    END IF;

    IF TG_OP IN ('INSERT', 'UPDATE') THEN

        SELECT status INTO new_status
        FROM public.itinerary_versions
        WHERE id = NEW.version_id
        FOR UPDATE;

        IF new_status IS DISTINCT FROM 'draft' THEN
            RAISE EXCEPTION
                'Items can only be modified in draft versions';
        END IF;

        RETURN NEW;
    END IF;

    RETURN OLD;
END;
$function$;

REVOKE ALL ON FUNCTION "public"."protect_published_items"() FROM PUBLIC, "anon", "authenticated", "service_role";

CREATE OR REPLACE FUNCTION public.rls_auto_enable()
  RETURNS event_trigger
  LANGUAGE plpgsql
  SECURITY DEFINER
  SET search_path TO 'pg_catalog'
  AS $function$
DECLARE
  cmd record;
  tbl name;
BEGIN
  FOR cmd IN
    SELECT *
    FROM pg_event_trigger_ddl_commands()
    WHERE command_tag IN ('CREATE TABLE', 'CREATE TABLE AS', 'SELECT INTO')
      AND object_type IN ('table','partitioned table')
  LOOP
     IF cmd.schema_name IS NOT NULL AND cmd.schema_name IN ('public') AND cmd.schema_name NOT IN ('pg_catalog','information_schema') AND cmd.schema_name NOT LIKE 'pg_toast%' AND cmd.schema_name NOT LIKE 'pg_temp%' THEN
      BEGIN
        SELECT c.relname INTO tbl FROM pg_catalog.pg_class c WHERE c.oid = cmd.objid;
        EXECUTE format('alter table if exists %I.%I enable row level security', cmd.schema_name, tbl);
        RAISE LOG 'rls_auto_enable: enabled RLS on %', cmd.object_identity;
      EXCEPTION
        WHEN OTHERS THEN
          RAISE LOG 'rls_auto_enable: failed to enable RLS on %', cmd.object_identity;
      END;
     ELSE
        RAISE LOG 'rls_auto_enable: skip % (either system schema or not in enforced list: %.)', cmd.object_identity, cmd.schema_name;
     END IF;
  END LOOP;
END;
$function$;

REVOKE ALL ON FUNCTION "public"."rls_auto_enable"() FROM "anon", "authenticated", "service_role";

CREATE OR REPLACE FUNCTION public.set_updated_at()
  RETURNS TRIGGER
  LANGUAGE plpgsql
  SET search_path TO ''
  AS $function$
BEGIN
    NEW.updated_at = now();
    RETURN NEW;
END;
$function$;

REVOKE ALL ON FUNCTION "public"."set_updated_at"() FROM PUBLIC, "anon", "authenticated", "service_role";

ALTER TABLE "public"."change_proposals"
  ADD CONSTRAINT "fk_proposal_message_thread" FOREIGN KEY (source_message_id, thread_id, trip_id) REFERENCES public.chat_messages(id, thread_id, trip_id);

ALTER TABLE "public"."change_proposals"
  ADD CONSTRAINT "fk_proposal_message" FOREIGN KEY (source_message_id, trip_id) REFERENCES public.chat_messages(id, trip_id);

ALTER TABLE "public"."change_proposals"
  ADD CONSTRAINT "fk_proposal_thread" FOREIGN KEY (thread_id, trip_id) REFERENCES public.chat_threads(id, trip_id);

ALTER TABLE "public"."chat_messages"
  ADD CONSTRAINT "fk_message_thread" FOREIGN KEY (thread_id, trip_id) REFERENCES public.chat_threads(id, trip_id) ON DELETE CASCADE;

ALTER TABLE "public"."change_proposals"
  ADD CONSTRAINT "fk_proposal_applied_version" FOREIGN KEY (applied_version_id, trip_id) REFERENCES public.itinerary_versions(id, trip_id);

ALTER TABLE "public"."change_proposals"
  ADD CONSTRAINT "fk_proposal_base_version" FOREIGN KEY (base_version_id, trip_id) REFERENCES public.itinerary_versions(id, trip_id);

ALTER TABLE "public"."itinerary_items"
  ADD CONSTRAINT "fk_item_version_trip" FOREIGN KEY (version_id, trip_id) REFERENCES public.itinerary_versions(id, trip_id) ON DELETE CASCADE;

ALTER TABLE "public"."knowledge_chunks"
  ADD CONSTRAINT "knowledge_chunks_document_id_fkey" FOREIGN KEY (document_id) REFERENCES public.knowledge_documents(id) ON DELETE CASCADE;

ALTER TABLE "public"."itinerary_items"
  ADD CONSTRAINT "itinerary_items_poi_id_fkey" FOREIGN KEY (poi_id) REFERENCES public.poi_catalog(id);

ALTER TABLE "public"."poi_sources"
  ADD CONSTRAINT "poi_sources_poi_id_fkey" FOREIGN KEY (poi_id) REFERENCES public.poi_catalog(id) ON DELETE CASCADE;

ALTER TABLE "public"."profiles"
  ADD CONSTRAINT "profiles_id_fkey" FOREIGN KEY (id) REFERENCES auth.users(id) ON DELETE CASCADE;

ALTER TABLE "public"."learned_preferences"
  ADD CONSTRAINT "learned_preferences_user_id_fkey" FOREIGN KEY (user_id) REFERENCES public.profiles(id) ON DELETE CASCADE;

ALTER TABLE "public"."change_proposals"
  ADD CONSTRAINT "fk_proposal_day" FOREIGN KEY (target_day_id, trip_id) REFERENCES public.trip_days(id, trip_id);

ALTER TABLE "public"."itinerary_items"
  ADD CONSTRAINT "fk_item_day_trip" FOREIGN KEY (day_id, trip_id) REFERENCES public.trip_days(id, trip_id);

ALTER TABLE "public"."trip_days"
  ADD CONSTRAINT "fk_day_destination" FOREIGN KEY (destination_id, trip_id) REFERENCES public.trip_destinations(id, trip_id);

ALTER TABLE "public"."change_proposals"
  ADD CONSTRAINT "change_proposals_trip_id_fkey" FOREIGN KEY (trip_id) REFERENCES public.trips(id) ON DELETE CASCADE;

ALTER TABLE "public"."chat_threads"
  ADD CONSTRAINT "chat_threads_trip_id_fkey" FOREIGN KEY (trip_id) REFERENCES public.trips(id) ON DELETE CASCADE;

ALTER TABLE "public"."itinerary_items"
  ADD CONSTRAINT "itinerary_items_trip_id_fkey" FOREIGN KEY (trip_id) REFERENCES public.trips(id) ON DELETE CASCADE;

ALTER TABLE "public"."itinerary_versions"
  ADD CONSTRAINT "itinerary_versions_trip_id_fkey" FOREIGN KEY (trip_id) REFERENCES public.trips(id) ON DELETE CASCADE;

ALTER TABLE "public"."trip_days"
  ADD CONSTRAINT "trip_days_trip_id_fkey" FOREIGN KEY (trip_id) REFERENCES public.trips(id) ON DELETE CASCADE;

ALTER TABLE "public"."trip_destinations"
  ADD CONSTRAINT "trip_destinations_trip_id_fkey" FOREIGN KEY (trip_id) REFERENCES public.trips(id) ON DELETE CASCADE;

ALTER TABLE "public"."trips"
  ADD CONSTRAINT "trips_user_id_fkey" FOREIGN KEY (user_id) REFERENCES public.profiles(id) ON DELETE CASCADE;

ALTER TABLE "public"."user_preferences"
  ADD CONSTRAINT "user_preferences_user_id_fkey" FOREIGN KEY (user_id) REFERENCES public.profiles(id) ON DELETE CASCADE;

ALTER TABLE "public"."visit_records"
  ADD CONSTRAINT "fk_visit_planned_item" FOREIGN KEY (itinerary_item_id, trip_id, poi_id) REFERENCES public.itinerary_items(id, trip_id, poi_id);

ALTER TABLE "public"."visit_records"
  ADD CONSTRAINT "fk_visit_trip_owner" FOREIGN KEY (trip_id, user_id) REFERENCES public.trips(id, user_id);

ALTER TABLE "public"."attraction_ratings"
  ADD CONSTRAINT "fk_rating_completed_visit" FOREIGN KEY (visit_id, user_id) REFERENCES public.visit_records(id, user_id) ON DELETE CASCADE;

ALTER TABLE "public"."visit_records"
  ADD CONSTRAINT "visit_records_poi_id_fkey" FOREIGN KEY (poi_id) REFERENCES public.poi_catalog(id);

ALTER TABLE "public"."visit_records"
  ADD CONSTRAINT "visit_records_user_id_fkey" FOREIGN KEY (user_id) REFERENCES public.profiles(id);

CREATE INDEX idx_attraction_ratings_user ON public.attraction_ratings USING btree (user_id, created_at DESC);

CREATE INDEX idx_change_proposals_base_version ON public.change_proposals USING btree (base_version_id);

CREATE INDEX idx_change_proposals_pending ON public.change_proposals USING btree (trip_id)
  WHERE (status = 'pending'::text);

CREATE INDEX idx_change_proposals_trip ON public.change_proposals USING btree (trip_id, created_at DESC);

CREATE INDEX idx_chat_messages_thread ON public.chat_messages USING btree (thread_id, created_at, id);

CREATE INDEX idx_chat_threads_trip ON public.chat_threads USING btree (trip_id, created_at DESC);

CREATE INDEX idx_itinerary_items_day ON public.itinerary_items USING btree (day_id);

CREATE INDEX idx_itinerary_items_poi ON public.itinerary_items USING btree (poi_id);

CREATE INDEX idx_itinerary_items_version ON public.itinerary_items USING btree (version_id);

CREATE INDEX idx_itinerary_versions_trip ON public.itinerary_versions USING btree (trip_id);

CREATE INDEX idx_knowledge_chunks_document ON public.knowledge_chunks USING btree (document_id);

CREATE INDEX idx_knowledge_documents_destination ON public.knowledge_documents USING btree (country_code, destination_name);

CREATE INDEX idx_knowledge_documents_status ON public.knowledge_documents USING btree (ingestion_status);

CREATE INDEX idx_learned_preferences_user ON public.learned_preferences USING btree (user_id);

CREATE UNIQUE INDEX idx_one_active_itinerary_per_trip ON public.itinerary_versions USING btree (trip_id)
  WHERE (status = 'active'::text);

CREATE INDEX idx_poi_category ON public.poi_catalog USING btree (category);

CREATE INDEX idx_poi_country_city ON public.poi_catalog USING btree (country_code, city);

CREATE INDEX idx_poi_sources_poi ON public.poi_sources USING btree (poi_id);

CREATE INDEX idx_trip_days_trip ON public.trip_days USING btree (trip_id);

CREATE INDEX idx_trip_destinations_trip ON public.trip_destinations USING btree (trip_id);

CREATE INDEX idx_trips_user_id ON public.trips USING btree (user_id);

CREATE INDEX idx_trips_user_status ON public.trips USING btree (user_id, status);

CREATE UNIQUE INDEX idx_unique_completed_item ON public.visit_records USING btree (itinerary_item_id)
  WHERE (itinerary_item_id IS NOT NULL);

CREATE INDEX idx_visit_records_poi ON public.visit_records USING btree (poi_id);

CREATE INDEX idx_visit_records_trip ON public.visit_records USING btree (trip_id);

CREATE INDEX idx_visit_records_user ON public.visit_records USING btree (user_id, completed_at DESC);

CREATE TRIGGER on_auth_user_created
  AFTER INSERT ON auth.users
  FOR EACH ROW
  EXECUTE FUNCTION public.handle_new_user();

CREATE TRIGGER attraction_ratings_updated_at
  BEFORE UPDATE ON public.attraction_ratings
  FOR EACH ROW
  EXECUTE FUNCTION public.set_updated_at();

CREATE TRIGGER chat_threads_updated_at
  BEFORE UPDATE ON public.chat_threads
  FOR EACH ROW
  EXECUTE FUNCTION public.set_updated_at();

CREATE TRIGGER protect_itinerary_items
  BEFORE INSERT OR DELETE OR UPDATE ON public.itinerary_items
  FOR EACH ROW
  EXECUTE FUNCTION public.protect_published_items();

CREATE TRIGGER knowledge_documents_updated_at
  BEFORE UPDATE ON public.knowledge_documents
  FOR EACH ROW
  EXECUTE FUNCTION public.set_updated_at();

CREATE TRIGGER learned_preferences_updated_at
  BEFORE UPDATE ON public.learned_preferences
  FOR EACH ROW
  EXECUTE FUNCTION public.set_updated_at();

CREATE TRIGGER poi_catalog_updated_at
  BEFORE UPDATE ON public.poi_catalog
  FOR EACH ROW
  EXECUTE FUNCTION public.set_updated_at();

CREATE TRIGGER profiles_updated_at
  BEFORE UPDATE ON public.profiles
  FOR EACH ROW
  EXECUTE FUNCTION public.set_updated_at();

CREATE TRIGGER trips_updated_at
  BEFORE UPDATE ON public.trips
  FOR EACH ROW
  EXECUTE FUNCTION public.set_updated_at();

CREATE TRIGGER user_preferences_updated_at
  BEFORE UPDATE ON public.user_preferences
  FOR EACH ROW
  EXECUTE FUNCTION public.set_updated_at();

CREATE POLICY "ratings_read_own" ON "public"."attraction_ratings"
  FOR SELECT
  TO "authenticated"
  USING ((user_id = ( SELECT auth.uid() AS uid)));

CREATE POLICY "change_proposals_read_own" ON "public"."change_proposals"
  FOR SELECT
  TO "authenticated"
  USING ((EXISTS ( SELECT 1
   FROM public.trips t
  WHERE ((t.id = change_proposals.trip_id) AND (t.user_id = ( SELECT auth.uid() AS uid))))));

CREATE POLICY "chat_messages_read_own" ON "public"."chat_messages"
  FOR SELECT
  TO "authenticated"
  USING ((EXISTS ( SELECT 1
   FROM public.trips t
  WHERE ((t.id = chat_messages.trip_id) AND (t.user_id = ( SELECT auth.uid() AS uid))))));

CREATE POLICY "chat_threads_read_own" ON "public"."chat_threads"
  FOR SELECT
  TO "authenticated"
  USING ((EXISTS ( SELECT 1
   FROM public.trips t
  WHERE ((t.id = chat_threads.trip_id) AND (t.user_id = ( SELECT auth.uid() AS uid))))));

CREATE POLICY "items_read_own" ON "public"."itinerary_items"
  FOR SELECT
  TO "authenticated"
  USING ((EXISTS ( SELECT 1
   FROM public.trips t
  WHERE ((t.id = itinerary_items.trip_id) AND (t.user_id = ( SELECT auth.uid() AS uid))))));

CREATE POLICY "versions_read_own" ON "public"."itinerary_versions"
  FOR SELECT
  TO "authenticated"
  USING ((EXISTS ( SELECT 1
   FROM public.trips t
  WHERE ((t.id = itinerary_versions.trip_id) AND (t.user_id = ( SELECT auth.uid() AS uid))))));

CREATE POLICY "learned_preferences_read_own" ON "public"."learned_preferences"
  FOR SELECT
  TO "authenticated"
  USING ((user_id = ( SELECT auth.uid() AS uid)));

CREATE POLICY "poi_catalog_read" ON "public"."poi_catalog"
  FOR SELECT
  TO "authenticated"
  USING (true);

CREATE POLICY "poi_sources_read" ON "public"."poi_sources"
  FOR SELECT
  TO "authenticated"
  USING (true);

CREATE POLICY "profiles_select_own" ON "public"."profiles"
  FOR SELECT
  TO "authenticated"
  USING ((( SELECT auth.uid() AS uid) = id));

CREATE POLICY "profiles_update_own" ON "public"."profiles"
  FOR UPDATE
  TO "authenticated"
  USING ((( SELECT auth.uid() AS uid) = id))
  WITH CHECK ((( SELECT auth.uid() AS uid) = id));

CREATE POLICY "days_read_own" ON "public"."trip_days"
  FOR SELECT
  TO "authenticated"
  USING ((EXISTS ( SELECT 1
   FROM public.trips t
  WHERE ((t.id = trip_days.trip_id) AND (t.user_id = ( SELECT auth.uid() AS uid))))));

CREATE POLICY "destinations_read_own" ON "public"."trip_destinations"
  FOR SELECT
  TO "authenticated"
  USING ((EXISTS ( SELECT 1
   FROM public.trips t
  WHERE ((t.id = trip_destinations.trip_id) AND (t.user_id = ( SELECT auth.uid() AS uid))))));

CREATE POLICY "trips_delete_own" ON "public"."trips"
  FOR DELETE
  TO "authenticated"
  USING ((( SELECT auth.uid() AS uid) = user_id));

CREATE POLICY "trips_insert_own" ON "public"."trips"
  FOR INSERT
  TO "authenticated"
  WITH CHECK ((( SELECT auth.uid() AS uid) = user_id));

CREATE POLICY "trips_select_own" ON "public"."trips"
  FOR SELECT
  TO "authenticated"
  USING ((( SELECT auth.uid() AS uid) = user_id));

CREATE POLICY "trips_update_own" ON "public"."trips"
  FOR UPDATE
  TO "authenticated"
  USING ((( SELECT auth.uid() AS uid) = user_id))
  WITH CHECK ((( SELECT auth.uid() AS uid) = user_id));

CREATE POLICY "preferences_select_own" ON "public"."user_preferences"
  FOR SELECT
  TO "authenticated"
  USING ((( SELECT auth.uid() AS uid) = user_id));

CREATE POLICY "preferences_update_own" ON "public"."user_preferences"
  FOR UPDATE
  TO "authenticated"
  USING ((( SELECT auth.uid() AS uid) = user_id))
  WITH CHECK ((( SELECT auth.uid() AS uid) = user_id));

CREATE POLICY "visits_read_own" ON "public"."visit_records"
  FOR SELECT
  TO "authenticated"
  USING ((user_id = ( SELECT auth.uid() AS uid)));

CREATE EVENT TRIGGER "ensure_rls"
  ON ddl_command_end
  WHEN TAG IN ('CREATE TABLE', 'CREATE TABLE AS', 'SELECT INTO')
  EXECUTE FUNCTION "public"."rls_auto_enable"();

COMMENT ON EXTENSION "vector" IS 'vector data type and ivfflat and hnsw access methods';

REVOKE ALL ON FUNCTION "public"."handle_new_user"() FROM "postgres";

GRANT EXECUTE ON FUNCTION "public"."handle_new_user"() TO "postgres";

REVOKE ALL ON FUNCTION "public"."protect_published_items"() FROM "postgres";

GRANT EXECUTE ON FUNCTION "public"."protect_published_items"() TO "postgres";

GRANT EXECUTE ON FUNCTION "public"."rls_auto_enable"() TO PUBLIC;

REVOKE ALL ON FUNCTION "public"."rls_auto_enable"() FROM "postgres";

GRANT EXECUTE ON FUNCTION "public"."rls_auto_enable"() TO "postgres";

REVOKE ALL ON FUNCTION "public"."set_updated_at"() FROM "postgres";

GRANT EXECUTE ON FUNCTION "public"."set_updated_at"() TO "postgres";

REVOKE ALL ON TABLE "public"."attraction_ratings" FROM "authenticated";

GRANT SELECT ON TABLE "public"."attraction_ratings" TO "authenticated";

REVOKE ALL ON TABLE "public"."attraction_ratings" FROM "postgres";

GRANT DELETE, INSERT, MAINTAIN, REFERENCES, SELECT, TRIGGER, TRUNCATE, UPDATE ON TABLE "public"."attraction_ratings" TO "postgres";

REVOKE ALL ON TABLE "public"."attraction_ratings" FROM "service_role";

GRANT MAINTAIN, REFERENCES, TRIGGER, TRUNCATE ON TABLE "public"."attraction_ratings" TO "service_role";

REVOKE ALL ON TABLE "public"."change_proposals" FROM "authenticated";

GRANT SELECT ON TABLE "public"."change_proposals" TO "authenticated";

REVOKE ALL ON TABLE "public"."change_proposals" FROM "postgres";

GRANT DELETE, INSERT, MAINTAIN, REFERENCES, SELECT, TRIGGER, TRUNCATE, UPDATE ON TABLE "public"."change_proposals" TO "postgres";

REVOKE ALL ON TABLE "public"."change_proposals" FROM "service_role";

GRANT MAINTAIN, REFERENCES, TRIGGER, TRUNCATE ON TABLE "public"."change_proposals" TO "service_role";

REVOKE ALL ON TABLE "public"."chat_messages" FROM "authenticated";

GRANT SELECT ON TABLE "public"."chat_messages" TO "authenticated";

REVOKE ALL ON TABLE "public"."chat_messages" FROM "postgres";

GRANT DELETE, INSERT, MAINTAIN, REFERENCES, SELECT, TRIGGER, TRUNCATE, UPDATE ON TABLE "public"."chat_messages" TO "postgres";

REVOKE ALL ON TABLE "public"."chat_messages" FROM "service_role";

GRANT MAINTAIN, REFERENCES, TRIGGER, TRUNCATE ON TABLE "public"."chat_messages" TO "service_role";

REVOKE ALL ON TABLE "public"."chat_threads" FROM "authenticated";

GRANT SELECT ON TABLE "public"."chat_threads" TO "authenticated";

REVOKE ALL ON TABLE "public"."chat_threads" FROM "postgres";

GRANT DELETE, INSERT, MAINTAIN, REFERENCES, SELECT, TRIGGER, TRUNCATE, UPDATE ON TABLE "public"."chat_threads" TO "postgres";

REVOKE ALL ON TABLE "public"."chat_threads" FROM "service_role";

GRANT MAINTAIN, REFERENCES, TRIGGER, TRUNCATE ON TABLE "public"."chat_threads" TO "service_role";

REVOKE ALL ON TABLE "public"."itinerary_items" FROM "authenticated";

GRANT SELECT ON TABLE "public"."itinerary_items" TO "authenticated";

REVOKE ALL ON TABLE "public"."itinerary_items" FROM "postgres";

GRANT DELETE, INSERT, MAINTAIN, REFERENCES, SELECT, TRIGGER, TRUNCATE, UPDATE ON TABLE "public"."itinerary_items" TO "postgres";

REVOKE ALL ON TABLE "public"."itinerary_items" FROM "service_role";

GRANT MAINTAIN, REFERENCES, TRIGGER, TRUNCATE ON TABLE "public"."itinerary_items" TO "service_role";

REVOKE ALL ON TABLE "public"."itinerary_versions" FROM "authenticated";

GRANT SELECT ON TABLE "public"."itinerary_versions" TO "authenticated";

REVOKE ALL ON TABLE "public"."itinerary_versions" FROM "postgres";

GRANT DELETE, INSERT, MAINTAIN, REFERENCES, SELECT, TRIGGER, TRUNCATE, UPDATE ON TABLE "public"."itinerary_versions" TO "postgres";

REVOKE ALL ON TABLE "public"."itinerary_versions" FROM "service_role";

GRANT MAINTAIN, REFERENCES, TRIGGER, TRUNCATE ON TABLE "public"."itinerary_versions" TO "service_role";

REVOKE ALL ON TABLE "public"."knowledge_chunks" FROM "postgres";

GRANT DELETE, INSERT, MAINTAIN, REFERENCES, SELECT, TRIGGER, TRUNCATE, UPDATE ON TABLE "public"."knowledge_chunks" TO "postgres";

REVOKE ALL ON TABLE "public"."knowledge_chunks" FROM "service_role";

GRANT MAINTAIN, REFERENCES, TRIGGER, TRUNCATE ON TABLE "public"."knowledge_chunks" TO "service_role";

REVOKE ALL ON TABLE "public"."knowledge_documents" FROM "postgres";

GRANT DELETE, INSERT, MAINTAIN, REFERENCES, SELECT, TRIGGER, TRUNCATE, UPDATE ON TABLE "public"."knowledge_documents" TO "postgres";

REVOKE ALL ON TABLE "public"."knowledge_documents" FROM "service_role";

GRANT MAINTAIN, REFERENCES, TRIGGER, TRUNCATE ON TABLE "public"."knowledge_documents" TO "service_role";

REVOKE ALL ON TABLE "public"."learned_preferences" FROM "authenticated";

GRANT SELECT ON TABLE "public"."learned_preferences" TO "authenticated";

REVOKE ALL ON TABLE "public"."learned_preferences" FROM "postgres";

GRANT DELETE, INSERT, MAINTAIN, REFERENCES, SELECT, TRIGGER, TRUNCATE, UPDATE ON TABLE "public"."learned_preferences" TO "postgres";

REVOKE ALL ON TABLE "public"."learned_preferences" FROM "service_role";

GRANT MAINTAIN, REFERENCES, TRIGGER, TRUNCATE ON TABLE "public"."learned_preferences" TO "service_role";

REVOKE ALL ON TABLE "public"."poi_catalog" FROM "authenticated";

GRANT SELECT ON TABLE "public"."poi_catalog" TO "authenticated";

REVOKE ALL ON TABLE "public"."poi_catalog" FROM "postgres";

GRANT DELETE, INSERT, MAINTAIN, REFERENCES, SELECT, TRIGGER, TRUNCATE, UPDATE ON TABLE "public"."poi_catalog" TO "postgres";

REVOKE ALL ON TABLE "public"."poi_catalog" FROM "service_role";

GRANT MAINTAIN, REFERENCES, TRIGGER, TRUNCATE ON TABLE "public"."poi_catalog" TO "service_role";

REVOKE ALL ON TABLE "public"."poi_sources" FROM "authenticated";

GRANT SELECT ON TABLE "public"."poi_sources" TO "authenticated";

REVOKE ALL ON TABLE "public"."poi_sources" FROM "postgres";

GRANT DELETE, INSERT, MAINTAIN, REFERENCES, SELECT, TRIGGER, TRUNCATE, UPDATE ON TABLE "public"."poi_sources" TO "postgres";

REVOKE ALL ON TABLE "public"."poi_sources" FROM "service_role";

GRANT MAINTAIN, REFERENCES, TRIGGER, TRUNCATE ON TABLE "public"."poi_sources" TO "service_role";

REVOKE ALL ON TABLE "public"."profiles" FROM "authenticated";

GRANT SELECT, UPDATE ON TABLE "public"."profiles" TO "authenticated";

REVOKE ALL ON TABLE "public"."profiles" FROM "postgres";

GRANT DELETE, INSERT, MAINTAIN, REFERENCES, SELECT, TRIGGER, TRUNCATE, UPDATE ON TABLE "public"."profiles" TO "postgres";

REVOKE ALL ON TABLE "public"."profiles" FROM "service_role";

GRANT MAINTAIN, REFERENCES, TRIGGER, TRUNCATE ON TABLE "public"."profiles" TO "service_role";

REVOKE ALL ON TABLE "public"."trip_days" FROM "authenticated";

GRANT SELECT ON TABLE "public"."trip_days" TO "authenticated";

REVOKE ALL ON TABLE "public"."trip_days" FROM "postgres";

GRANT DELETE, INSERT, MAINTAIN, REFERENCES, SELECT, TRIGGER, TRUNCATE, UPDATE ON TABLE "public"."trip_days" TO "postgres";

REVOKE ALL ON TABLE "public"."trip_days" FROM "service_role";

GRANT MAINTAIN, REFERENCES, TRIGGER, TRUNCATE ON TABLE "public"."trip_days" TO "service_role";

REVOKE ALL ON TABLE "public"."trip_destinations" FROM "authenticated";

GRANT SELECT ON TABLE "public"."trip_destinations" TO "authenticated";

REVOKE ALL ON TABLE "public"."trip_destinations" FROM "postgres";

GRANT DELETE, INSERT, MAINTAIN, REFERENCES, SELECT, TRIGGER, TRUNCATE, UPDATE ON TABLE "public"."trip_destinations" TO "postgres";

REVOKE ALL ON TABLE "public"."trip_destinations" FROM "service_role";

GRANT MAINTAIN, REFERENCES, TRIGGER, TRUNCATE ON TABLE "public"."trip_destinations" TO "service_role";

REVOKE ALL ON TABLE "public"."trips" FROM "authenticated";

GRANT DELETE, INSERT, SELECT, UPDATE ON TABLE "public"."trips" TO "authenticated";

REVOKE ALL ON TABLE "public"."trips" FROM "postgres";

GRANT DELETE, INSERT, MAINTAIN, REFERENCES, SELECT, TRIGGER, TRUNCATE, UPDATE ON TABLE "public"."trips" TO "postgres";

REVOKE ALL ON TABLE "public"."trips" FROM "service_role";

GRANT MAINTAIN, REFERENCES, TRIGGER, TRUNCATE ON TABLE "public"."trips" TO "service_role";

REVOKE ALL ON TABLE "public"."user_preferences" FROM "authenticated";

GRANT SELECT, UPDATE ON TABLE "public"."user_preferences" TO "authenticated";

REVOKE ALL ON TABLE "public"."user_preferences" FROM "postgres";

GRANT DELETE, INSERT, MAINTAIN, REFERENCES, SELECT, TRIGGER, TRUNCATE, UPDATE ON TABLE "public"."user_preferences" TO "postgres";

REVOKE ALL ON TABLE "public"."user_preferences" FROM "service_role";

GRANT MAINTAIN, REFERENCES, TRIGGER, TRUNCATE ON TABLE "public"."user_preferences" TO "service_role";

REVOKE ALL ON TABLE "public"."visit_records" FROM "authenticated";

GRANT SELECT ON TABLE "public"."visit_records" TO "authenticated";

REVOKE ALL ON TABLE "public"."visit_records" FROM "postgres";

GRANT DELETE, INSERT, MAINTAIN, REFERENCES, SELECT, TRIGGER, TRUNCATE, UPDATE ON TABLE "public"."visit_records" TO "postgres";

REVOKE ALL ON TABLE "public"."visit_records" FROM "service_role";

GRANT MAINTAIN, REFERENCES, TRIGGER, TRUNCATE ON TABLE "public"."visit_records" TO "service_role";

ALTER DEFAULT PRIVILEGES FOR ROLE "postgres" IN SCHEMA "public" GRANT MAINTAIN, REFERENCES, TRIGGER, TRUNCATE ON TABLES TO "anon";

ALTER DEFAULT PRIVILEGES FOR ROLE "postgres" IN SCHEMA "public" GRANT MAINTAIN, REFERENCES, TRIGGER, TRUNCATE ON TABLES TO "authenticated";

ALTER DEFAULT PRIVILEGES FOR ROLE "postgres" IN SCHEMA "public" GRANT MAINTAIN, REFERENCES, TRIGGER, TRUNCATE ON TABLES TO "service_role";

