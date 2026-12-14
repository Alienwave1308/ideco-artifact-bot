ALTER TABLE ideco.jobs DROP CONSTRAINT jobs_status_check;
ALTER TABLE ideco.jobs ADD CHECK(status IN ('queued','running','succeeded','failed','cancelled','needs_reconciliation','blocked'));
ALTER TABLE ideco.job_steps DROP CONSTRAINT job_steps_status_check;
ALTER TABLE ideco.job_steps ADD CHECK(status IN ('queued','running','succeeded','failed','cancelled','needs_reconciliation','blocked'));
CREATE TABLE ideco.pipeline_documents (
 id uuid PRIMARY KEY,user_id uuid NOT NULL,organization_id uuid NOT NULL,authz_version bigint NOT NULL,
 current_version integer NOT NULL DEFAULT 0,created_at timestamptz NOT NULL DEFAULT now(),
 FOREIGN KEY(user_id,organization_id) REFERENCES ideco.memberships(user_id,organization_id)
);
CREATE TABLE ideco.pipeline_runs (
 job_id uuid PRIMARY KEY REFERENCES ideco.jobs(id),document_id uuid NOT NULL REFERENCES ideco.pipeline_documents(id),
 brief jsonb NOT NULL,base_version integer NOT NULL DEFAULT 0,seed jsonb,snapshot jsonb,candidate_id uuid,ready_round integer,
 created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE ideco.pipeline_versions (
 id uuid PRIMARY KEY,document_id uuid NOT NULL REFERENCES ideco.pipeline_documents(id),
 number integer NOT NULL CHECK(number>0),job_id uuid NOT NULL REFERENCES ideco.jobs(id),
 draft jsonb NOT NULL,body_hash text NOT NULL CHECK(body_hash ~ '^[0-9a-f]{64}$'),
 created_at timestamptz NOT NULL DEFAULT now(),UNIQUE(document_id,number)
);
ALTER TABLE ideco.pipeline_runs ADD FOREIGN KEY(candidate_id) REFERENCES ideco.pipeline_versions(id);
CREATE TABLE ideco.pipeline_stages (
 job_id uuid NOT NULL REFERENCES ideco.jobs(id),step_key text NOT NULL,
 version_id uuid REFERENCES ideco.pipeline_versions(id),agent_id text NOT NULL,agent_version text NOT NULL,
 manifest_hash text NOT NULL,synthetic boolean NOT NULL,passed boolean,payload jsonb NOT NULL,
 created_at timestamptz NOT NULL DEFAULT now(),PRIMARY KEY(job_id,step_key)
);
CREATE TABLE ideco.pipeline_artifacts (
 version_id uuid PRIMARY KEY REFERENCES ideco.pipeline_versions(id),format text NOT NULL CHECK(format IN ('docx','pptx')),
 data bytea NOT NULL CHECK(octet_length(data)<=10000000),pdf bytea NOT NULL CHECK(octet_length(pdf)<=20000000),
 artifact_hash text NOT NULL CHECK(artifact_hash ~ '^[0-9a-f]{64}$'),design jsonb NOT NULL,
 created_at timestamptz NOT NULL DEFAULT now()
);
CREATE FUNCTION ideco.immutable_pipeline_record() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN RAISE EXCEPTION 'Pipeline evidence is immutable' USING ERRCODE='23514'; END $$;
REVOKE ALL ON FUNCTION ideco.immutable_pipeline_record() FROM PUBLIC;
DO $$ DECLARE t text; BEGIN
 FOREACH t IN ARRAY ARRAY['pipeline_documents','pipeline_runs','pipeline_versions','pipeline_stages','pipeline_artifacts'] LOOP
  EXECUTE format('ALTER TABLE ideco.%I ENABLE ROW LEVEL SECURITY',t);
  EXECUTE format('ALTER TABLE ideco.%I FORCE ROW LEVEL SECURITY',t);
  EXECUTE format('CREATE POLICY coordinator ON ideco.%I TO ideco_core USING(true) WITH CHECK(true)',t);
  EXECUTE format('GRANT SELECT,INSERT,UPDATE ON ideco.%I TO ideco_core',t);
 END LOOP;
 FOREACH t IN ARRAY ARRAY['pipeline_versions','pipeline_stages','pipeline_artifacts'] LOOP
  EXECUTE format('CREATE TRIGGER immutable_record BEFORE UPDATE OR DELETE ON ideco.%I FOR EACH ROW EXECUTE FUNCTION ideco.immutable_pipeline_record()',t);
 END LOOP;
END $$;
CREATE POLICY own_document ON ideco.pipeline_documents FOR SELECT TO ideco_app USING(
 user_id=ideco.context_user() AND organization_id=ideco.context_org() AND authz_version=ideco.context_version()
 AND ideco.content_membership_valid());
CREATE POLICY own_version ON ideco.pipeline_versions FOR SELECT TO ideco_app USING(
 EXISTS(SELECT FROM ideco.pipeline_documents d WHERE d.id=document_id));
CREATE POLICY own_run ON ideco.pipeline_runs FOR SELECT TO ideco_app USING(EXISTS(SELECT FROM ideco.jobs j WHERE j.id=job_id));
CREATE POLICY own_stage ON ideco.pipeline_stages FOR SELECT TO ideco_app USING(EXISTS(SELECT FROM ideco.jobs j WHERE j.id=job_id));
GRANT SELECT ON ideco.pipeline_documents TO ideco_app;
GRANT SELECT(id,document_id,number,job_id,body_hash,created_at) ON ideco.pipeline_versions TO ideco_app;
GRANT SELECT(job_id,document_id,candidate_id,ready_round,created_at) ON ideco.pipeline_runs TO ideco_app;
GRANT SELECT(job_id,step_key,version_id,agent_id,agent_version,manifest_hash,synthetic,passed,created_at) ON ideco.pipeline_stages TO ideco_app;
