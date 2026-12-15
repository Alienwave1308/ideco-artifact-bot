ALTER TABLE ideco.jira_review_tasks
 ADD COLUMN next_poll_at timestamptz NOT NULL DEFAULT now(),
 ADD COLUMN poll_token uuid,
 ADD COLUMN poll_until timestamptz,
 ADD COLUMN poll_failures integer NOT NULL DEFAULT 0 CHECK(poll_failures>=0),
 ADD COLUMN transport_error boolean NOT NULL DEFAULT false;
CREATE INDEX jira_poll_due ON ideco.jira_review_tasks(next_poll_at);

CREATE TABLE ideco.jira_corrections(
 id uuid PRIMARY KEY,review_id uuid NOT NULL REFERENCES ideco.jira_review_tasks(id),
 event_id text NOT NULL,upload_id uuid NOT NULL,job_id uuid REFERENCES ideco.jobs(id),
 created_at timestamptz NOT NULL DEFAULT now(),UNIQUE(review_id,event_id)
);
CREATE TABLE ideco.expert_knowledge(
 id uuid PRIMARY KEY,review_id uuid NOT NULL REFERENCES ideco.jira_review_tasks(id),event_id text NOT NULL,
 user_id uuid NOT NULL,organization_id uuid NOT NULL,authz_version bigint NOT NULL,
 payload jsonb NOT NULL,content_hash text NOT NULL CHECK(content_hash ~ '^[0-9a-f]{64}$'),
 approver_id uuid,approval_ref text,approved_at timestamptz,revoked_at timestamptz,revoke_ref text,
 created_at timestamptz NOT NULL DEFAULT now(),UNIQUE(review_id,event_id),
 FOREIGN KEY(user_id,organization_id) REFERENCES ideco.memberships(user_id,organization_id)
);
CREATE FUNCTION ideco.immutable_expert_knowledge() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF (NEW.id,NEW.review_id,NEW.event_id,NEW.user_id,NEW.organization_id,NEW.authz_version,NEW.payload,NEW.content_hash)
 IS DISTINCT FROM (OLD.id,OLD.review_id,OLD.event_id,OLD.user_id,OLD.organization_id,OLD.authz_version,OLD.payload,OLD.content_hash)
 OR (OLD.approved_at IS NOT NULL AND (NEW.approved_at,NEW.approver_id,NEW.approval_ref) IS DISTINCT FROM (OLD.approved_at,OLD.approver_id,OLD.approval_ref))
 OR (OLD.revoked_at IS NOT NULL AND (NEW.revoked_at,NEW.revoke_ref) IS DISTINCT FROM (OLD.revoked_at,OLD.revoke_ref)) THEN
  RAISE EXCEPTION 'Expert evidence is immutable' USING ERRCODE='23514';
 END IF;
 RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION ideco.immutable_expert_knowledge() FROM PUBLIC;
CREATE TRIGGER immutable_content BEFORE UPDATE ON ideco.expert_knowledge FOR EACH ROW EXECUTE FUNCTION ideco.immutable_expert_knowledge();
CREATE FUNCTION ideco.immutable_correction() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF (NEW.id,NEW.review_id,NEW.event_id,NEW.upload_id) IS DISTINCT FROM (OLD.id,OLD.review_id,OLD.event_id,OLD.upload_id)
 OR (OLD.job_id IS NOT NULL AND NEW.job_id IS DISTINCT FROM OLD.job_id) THEN
  RAISE EXCEPTION 'Correction provenance is immutable' USING ERRCODE='23514';
 END IF;
 RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION ideco.immutable_correction() FROM PUBLIC;
CREATE TRIGGER immutable_binding BEFORE UPDATE ON ideco.jira_corrections FOR EACH ROW EXECUTE FUNCTION ideco.immutable_correction();
DO $$ DECLARE t text; BEGIN
 FOREACH t IN ARRAY ARRAY['jira_corrections','expert_knowledge'] LOOP
  EXECUTE format('ALTER TABLE ideco.%I ENABLE ROW LEVEL SECURITY',t);
  EXECUTE format('ALTER TABLE ideco.%I FORCE ROW LEVEL SECURITY',t);
  EXECUTE format('CREATE POLICY coordinator ON ideco.%I TO ideco_core USING(true) WITH CHECK(true)',t);
  EXECUTE format('GRANT SELECT,INSERT,UPDATE ON ideco.%I TO ideco_core',t);
 END LOOP;
END $$;
