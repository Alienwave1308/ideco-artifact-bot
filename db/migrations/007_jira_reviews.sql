ALTER TABLE ideco.pipeline_runs ADD COLUMN jira_review boolean NOT NULL DEFAULT false;
CREATE FUNCTION ideco.immutable_jira_requirement() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF NEW.jira_review IS DISTINCT FROM OLD.jira_review THEN
  RAISE EXCEPTION 'Review requirement is immutable' USING ERRCODE='23514';
 END IF;
 RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION ideco.immutable_jira_requirement() FROM PUBLIC;
CREATE TRIGGER jira_requirement BEFORE UPDATE ON ideco.pipeline_runs FOR EACH ROW EXECUTE FUNCTION ideco.immutable_jira_requirement();

CREATE TABLE ideco.jira_review_tasks(
 id uuid PRIMARY KEY,job_id uuid NOT NULL REFERENCES ideco.jobs(id),
 version_id uuid NOT NULL REFERENCES ideco.pipeline_versions(id),phase text NOT NULL CHECK(phase IN ('content','final')),
 request jsonb NOT NULL,policy_hash text NOT NULL CHECK(policy_hash ~ '^[0-9a-f]{64}$'),
 data bytea NOT NULL CHECK(octet_length(data)<=10000000),pdf bytea CHECK(octet_length(pdf)<=20000000),
 synthetic boolean NOT NULL,issue_id text UNIQUE,
 state text NOT NULL DEFAULT 'pending' CHECK(state IN ('pending','needs_input','needs_revision','approved','rejected','quarantined','expired','cancelled')),
 checked_at timestamptz,deadline timestamptz NOT NULL,created_at timestamptz NOT NULL DEFAULT now(),
 UNIQUE(job_id,version_id,phase)
);
CREATE TABLE ideco.jira_review_events(
 review_id uuid NOT NULL REFERENCES ideco.jira_review_tasks(id),sequence integer NOT NULL CHECK(sequence BETWEEN 1 AND 500),
 event_id text NOT NULL,payload jsonb NOT NULL,PRIMARY KEY(review_id,sequence),UNIQUE(review_id,event_id)
);
CREATE TRIGGER immutable_record BEFORE UPDATE OR DELETE ON ideco.jira_review_events FOR EACH ROW EXECUTE FUNCTION ideco.immutable_pipeline_record();
CREATE FUNCTION ideco.immutable_jira_request() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF (NEW.id,NEW.job_id,NEW.version_id,NEW.phase,NEW.request,NEW.policy_hash,NEW.data,NEW.pdf,NEW.synthetic)
 IS DISTINCT FROM (OLD.id,OLD.job_id,OLD.version_id,OLD.phase,OLD.request,OLD.policy_hash,OLD.data,OLD.pdf,OLD.synthetic)
 OR (OLD.issue_id IS NOT NULL AND NEW.issue_id IS DISTINCT FROM OLD.issue_id) THEN
  RAISE EXCEPTION 'Review binding is immutable' USING ERRCODE='23514';
 END IF;
 RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION ideco.immutable_jira_request() FROM PUBLIC;
CREATE TRIGGER immutable_binding BEFORE UPDATE ON ideco.jira_review_tasks FOR EACH ROW EXECUTE FUNCTION ideco.immutable_jira_request();
DO $$ DECLARE t text; BEGIN
 FOREACH t IN ARRAY ARRAY['jira_review_tasks','jira_review_events'] LOOP
  EXECUTE format('ALTER TABLE ideco.%I ENABLE ROW LEVEL SECURITY',t);
  EXECUTE format('ALTER TABLE ideco.%I FORCE ROW LEVEL SECURITY',t);
  EXECUTE format('CREATE POLICY coordinator ON ideco.%I TO ideco_core USING(true) WITH CHECK(true)',t);
  EXECUTE format('GRANT SELECT,INSERT,UPDATE ON ideco.%I TO ideco_core',t);
 END LOOP;
END $$;
