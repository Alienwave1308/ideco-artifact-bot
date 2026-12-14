-- Local demonstrator only. No production identity provider is provisioned here.
CREATE TABLE ideco.web_sessions (
    token_hash text PRIMARY KEY CHECK(token_hash ~ '^[0-9a-f]{64}$'),
    user_id uuid NOT NULL, organization_id uuid NOT NULL, authz_version bigint NOT NULL,
    csrf_token text NOT NULL, expires_at timestamptz NOT NULL,
    FOREIGN KEY(user_id,organization_id) REFERENCES ideco.memberships(user_id,organization_id)
);
CREATE INDEX web_session_expiry ON ideco.web_sessions(expires_at);
CREATE TABLE ideco.demo_results (
    job_id uuid PRIMARY KEY REFERENCES ideco.jobs(id), step_id uuid NOT NULL REFERENCES ideco.job_steps(id),
    text text NOT NULL, source_snapshot jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TRIGGER immutable_demo_result BEFORE UPDATE OR DELETE ON ideco.demo_results
    FOR EACH ROW EXECUTE FUNCTION ideco.immutable_billing_record();
ALTER TABLE ideco.web_sessions ENABLE ROW LEVEL SECURITY;
ALTER TABLE ideco.web_sessions FORCE ROW LEVEL SECURITY;
ALTER TABLE ideco.demo_results ENABLE ROW LEVEL SECURITY;
ALTER TABLE ideco.demo_results FORCE ROW LEVEL SECURITY;
CREATE POLICY coordinator ON ideco.web_sessions TO ideco_core USING(true) WITH CHECK(true);
CREATE POLICY coordinator ON ideco.demo_results TO ideco_core USING(true) WITH CHECK(true);
GRANT SELECT,INSERT,UPDATE ON ideco.web_sessions TO ideco_core;
GRANT SELECT,INSERT ON ideco.demo_results TO ideco_core;
REVOKE ALL ON ideco.web_sessions,ideco.demo_results FROM PUBLIC,ideco_app;
