CREATE TABLE ideco.user_uploads(
 id uuid PRIMARY KEY,user_id uuid NOT NULL,organization_id uuid NOT NULL,authz_version bigint NOT NULL,
 filename text NOT NULL,mime text NOT NULL,sha256 text NOT NULL CHECK(sha256 ~ '^[0-9a-f]{64}$'),
 data bytea CHECK(octet_length(data)<=5000000),extracted_text text CHECK(length(extracted_text)<=50000),
 state text NOT NULL CHECK(state IN ('ready','quarantined','rejected','approved','expired')),
 reasons jsonb NOT NULL,approval_ref text,created_at timestamptz NOT NULL DEFAULT now(),expires_at timestamptz NOT NULL,
 FOREIGN KEY(user_id,organization_id) REFERENCES ideco.memberships(user_id,organization_id)
);
CREATE INDEX uploads_owner ON ideco.user_uploads(user_id,organization_id,authz_version,expires_at);
CREATE TABLE ideco.user_preferences(
 user_id uuid NOT NULL,organization_id uuid NOT NULL,authz_version bigint NOT NULL,revision integer NOT NULL CHECK(revision>0),settings jsonb NOT NULL,
 PRIMARY KEY(user_id,organization_id,authz_version),FOREIGN KEY(user_id,organization_id) REFERENCES ideco.memberships(user_id,organization_id)
);
CREATE TABLE ideco.user_feedback(
 id uuid PRIMARY KEY,user_id uuid NOT NULL,organization_id uuid NOT NULL,authz_version bigint NOT NULL,job_id uuid NOT NULL REFERENCES ideco.jobs(id),
 version_id uuid REFERENCES ideco.pipeline_versions(id),payload jsonb NOT NULL,idempotency_key text NOT NULL,fingerprint text NOT NULL,
 created_at timestamptz NOT NULL DEFAULT now(),UNIQUE(user_id,organization_id,authz_version,idempotency_key),
 FOREIGN KEY(user_id,organization_id) REFERENCES ideco.memberships(user_id,organization_id)
);
CREATE TABLE ideco.legacy_imports(
 dataset_id uuid NOT NULL,kind text NOT NULL,legacy_id bigint NOT NULL,material_id uuid NOT NULL REFERENCES ideco.materials(id),
 entry_hash text NOT NULL,file_hash text,file_data bytea CHECK(octet_length(file_data)<=5000000),
 created_at timestamptz NOT NULL DEFAULT now(),PRIMARY KEY(dataset_id,kind,legacy_id)
);
CREATE TABLE ideco.worker_heartbeats(worker_id uuid PRIMARY KEY,last_seen timestamptz NOT NULL DEFAULT now());
DO $$ DECLARE t text; BEGIN
 FOREACH t IN ARRAY ARRAY['user_uploads','user_preferences','user_feedback','legacy_imports','worker_heartbeats'] LOOP
  EXECUTE format('ALTER TABLE ideco.%I ENABLE ROW LEVEL SECURITY',t);
  EXECUTE format('ALTER TABLE ideco.%I FORCE ROW LEVEL SECURITY',t);
  EXECUTE format('CREATE POLICY coordinator ON ideco.%I TO ideco_core USING(true) WITH CHECK(true)',t);
  EXECUTE format('GRANT SELECT,INSERT,UPDATE ON ideco.%I TO ideco_core',t);
 END LOOP;
 FOREACH t IN ARRAY ARRAY['user_uploads','user_preferences','user_feedback'] LOOP
  EXECUTE format('CREATE POLICY owned_metadata ON ideco.%I FOR SELECT TO ideco_app USING(user_id=ideco.context_user() AND organization_id=ideco.context_org() AND authz_version=ideco.context_version() AND ideco.content_membership_valid())',t);
 END LOOP;
END $$;
GRANT SELECT(id,user_id,organization_id,authz_version,filename,mime,sha256,state,reasons,created_at,expires_at) ON ideco.user_uploads TO ideco_app;
GRANT SELECT ON ideco.user_preferences,ideco.user_feedback TO ideco_app;
