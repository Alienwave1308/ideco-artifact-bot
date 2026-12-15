CREATE TABLE ideco.channel_challenges(
 token_hash text PRIMARY KEY,user_id uuid NOT NULL,organization_id uuid NOT NULL,authz_version bigint NOT NULL,
 channel text NOT NULL CHECK(channel IN ('telegram','max')),bot_id bigint NOT NULL CHECK(bot_id>0),external_user_id bigint NOT NULL CHECK(external_user_id>0),
 expires_at timestamptz NOT NULL,consumed boolean NOT NULL DEFAULT false,
 FOREIGN KEY(user_id,organization_id) REFERENCES ideco.memberships(user_id,organization_id)
);
CREATE TABLE ideco.channel_links(
 channel text NOT NULL CHECK(channel IN ('telegram','max')),bot_id bigint NOT NULL,external_user_id bigint NOT NULL,
 user_id uuid NOT NULL,organization_id uuid NOT NULL,authz_version bigint NOT NULL,active boolean NOT NULL DEFAULT true,
 PRIMARY KEY(channel,bot_id,external_user_id),FOREIGN KEY(user_id,organization_id) REFERENCES ideco.memberships(user_id,organization_id)
);
CREATE TABLE ideco.channel_requests(
 request_key text PRIMARY KEY,user_id uuid NOT NULL,organization_id uuid NOT NULL,authz_version bigint NOT NULL,
 fingerprint text NOT NULL,job_id uuid NOT NULL REFERENCES ideco.jobs(id),created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE ideco.methodology_versions(
 id uuid PRIMARY KEY,parent_id uuid REFERENCES ideco.methodology_versions(id),stage text NOT NULL,version text NOT NULL,
 instructions text NOT NULL,content_hash text NOT NULL,proposer_id uuid NOT NULL,organization_id uuid NOT NULL,
 approval_ref text,evaluation_ref text,approver_id uuid,approved_at timestamptz,
 FOREIGN KEY(proposer_id,organization_id) REFERENCES ideco.memberships(user_id,organization_id)
);
CREATE TABLE ideco.methodology_heads(organization_id uuid NOT NULL REFERENCES ideco.organizations(id),stage text NOT NULL,version_id uuid NOT NULL REFERENCES ideco.methodology_versions(id),PRIMARY KEY(organization_id,stage));
CREATE TABLE ideco.outline_snapshots(
 id uuid PRIMARY KEY,source_namespace text NOT NULL,organization_id uuid NOT NULL REFERENCES ideco.organizations(id),
 snapshot_hash text NOT NULL,documents jsonb NOT NULL,complete boolean NOT NULL,created_at timestamptz NOT NULL DEFAULT now(),UNIQUE(source_namespace,organization_id,snapshot_hash)
);
DO $$ DECLARE t text; BEGIN
 FOREACH t IN ARRAY ARRAY['channel_challenges','channel_links','channel_requests','methodology_versions','methodology_heads','outline_snapshots'] LOOP
  EXECUTE format('ALTER TABLE ideco.%I ENABLE ROW LEVEL SECURITY',t);
  EXECUTE format('ALTER TABLE ideco.%I FORCE ROW LEVEL SECURITY',t);
  EXECUTE format('CREATE POLICY coordinator ON ideco.%I TO ideco_core USING(true) WITH CHECK(true)',t);
  EXECUTE format('GRANT SELECT,INSERT,UPDATE ON ideco.%I TO ideco_core',t);
 END LOOP;
END $$;
CREATE POLICY own_link ON ideco.channel_links FOR SELECT TO ideco_app USING(user_id=ideco.context_user() AND organization_id=ideco.context_org() AND authz_version=ideco.context_version() AND ideco.content_membership_valid());
GRANT SELECT ON ideco.channel_links TO ideco_app;

CREATE FUNCTION ideco.immutable_methodology_content() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF (NEW.id,NEW.parent_id,NEW.stage,NEW.version,NEW.instructions,NEW.content_hash,NEW.proposer_id,NEW.organization_id) IS DISTINCT FROM (OLD.id,OLD.parent_id,OLD.stage,OLD.version,OLD.instructions,OLD.content_hash,OLD.proposer_id,OLD.organization_id) OR OLD.approved_at IS NOT NULL THEN
  RAISE EXCEPTION 'Methodology content and approvals are immutable' USING ERRCODE='23514';
 END IF;
 RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION ideco.immutable_methodology_content() FROM PUBLIC;
CREATE TRIGGER immutable_content BEFORE UPDATE ON ideco.methodology_versions FOR EACH ROW EXECUTE FUNCTION ideco.immutable_methodology_content();
