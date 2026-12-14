-- Coordinator credentials stay on the trusted core, never on an agent runtime.
GRANT USAGE ON SCHEMA ideco TO ideco_core;
GRANT SELECT ON ideco.users,ideco.organizations,ideco.memberships TO ideco_core;
CREATE POLICY core_identity ON ideco.users FOR SELECT TO ideco_core USING(true);
CREATE POLICY core_identity ON ideco.organizations FOR SELECT TO ideco_core USING(true);
CREATE POLICY core_identity ON ideco.memberships FOR SELECT TO ideco_core USING(true);
CREATE FUNCTION ideco.admin_context() RETURNS boolean LANGUAGE sql STABLE SET search_path=pg_catalog,ideco AS $$
    SELECT EXISTS(SELECT FROM ideco.memberships m JOIN ideco.users u ON u.id=m.user_id
        JOIN ideco.organizations o ON o.id=m.organization_id WHERE m.user_id=ideco.context_user()
        AND m.organization_id=ideco.context_org() AND m.authz_version=ideco.context_version()
        AND m.active AND u.active AND o.active AND o.kind='ideco' AND 'admin'=ANY(m.roles)) $$;
GRANT EXECUTE ON FUNCTION ideco.context_user(),ideco.context_org(),ideco.context_version(),
    ideco.content_membership_valid(),ideco.admin_context() TO ideco_core;
REVOKE ALL ON FUNCTION ideco.admin_context() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ideco.admin_context() TO ideco_app;

CREATE TABLE ideco.jobs (
    id uuid PRIMARY KEY, user_id uuid NOT NULL, organization_id uuid NOT NULL,
    authz_version bigint NOT NULL CHECK(authz_version>0), request jsonb NOT NULL,
    idempotency_key text NOT NULL CHECK(length(idempotency_key) BETWEEN 1 AND 128),
    request_hash text NOT NULL CHECK(request_hash ~ '^[0-9a-f]{64}$'),
    status text NOT NULL DEFAULT 'queued' CHECK(status IN ('queued','running','succeeded','failed','cancelled','needs_reconciliation')),
    cancel_requested boolean NOT NULL DEFAULT false,
    max_attempts integer NOT NULL CHECK(max_attempts BETWEEN 1 AND 20),
    max_api_calls integer NOT NULL CHECK(max_api_calls BETWEEN 1 AND 100),
    budget_category text NOT NULL CHECK(budget_category IN ('ideco','partner','reserve')),
    available_at timestamptz NOT NULL DEFAULT now(), created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE(user_id,organization_id,idempotency_key),
    FOREIGN KEY(user_id,organization_id) REFERENCES ideco.memberships(user_id,organization_id)
);
CREATE INDEX job_queue_idx ON ideco.jobs(status,available_at,created_at);
CREATE TABLE ideco.job_steps (
    id uuid PRIMARY KEY, job_id uuid NOT NULL REFERENCES ideco.jobs(id),
    step_key text NOT NULL CHECK(step_key ~ '^[a-z][a-z0-9_]{0,63}$'),
    ordinal integer NOT NULL CHECK(ordinal>0),
    status text NOT NULL DEFAULT 'queued' CHECK(status IN ('queued','running','succeeded','failed','cancelled','needs_reconciliation')),
    attempts integer NOT NULL DEFAULT 0 CHECK(attempts>=0), worker_id uuid, lease_token uuid, lease_until timestamptz,
    result_ref uuid, error_code text CHECK(error_code ~ '^[a-z0-9_]{1,64}$'),
    UNIQUE(job_id,step_key), UNIQUE(job_id,ordinal),
    CHECK((worker_id IS NULL AND lease_token IS NULL AND lease_until IS NULL)
        OR (worker_id IS NOT NULL AND lease_token IS NOT NULL AND lease_until IS NOT NULL))
);
CREATE TABLE ideco.budget_periods (
    id uuid PRIMARY KEY, month date NOT NULL CHECK(extract(day FROM month)=1), timezone text NOT NULL,
    starts_at timestamptz NOT NULL, ends_at timestamptz NOT NULL CHECK(ends_at>starts_at),
    parallel_global integer NOT NULL CHECK(parallel_global BETWEEN 1 AND 1000),
    parallel_user integer NOT NULL CHECK(parallel_user BETWEEN 1 AND 1000),
    parallel_organization integer NOT NULL CHECK(parallel_organization BETWEEN 1 AND 1000),
    UNIQUE(month,timezone), EXCLUDE USING gist(tstzrange(starts_at,ends_at,'[)') WITH &&)
);
CREATE TABLE ideco.budget_accounts (
    id uuid PRIMARY KEY, period_id uuid NOT NULL REFERENCES ideco.budget_periods(id),
    kind text NOT NULL CHECK(kind IN ('global','category','organization','user')), account_key text NOT NULL,
    limit_usd numeric(30,12) NOT NULL CHECK(limit_usd>=0),
    spent_usd numeric(30,12) NOT NULL DEFAULT 0 CHECK(spent_usd>=0),
    reserved_usd numeric(30,12) NOT NULL DEFAULT 0 CHECK(reserved_usd>=0),
    UNIQUE(period_id,kind,account_key)
);
CREATE TABLE ideco.rate_cards (
    id uuid PRIMARY KEY, provider text NOT NULL, model text NOT NULL, rates jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE ideco.budget_reservations (
    id uuid PRIMARY KEY, attempt_id uuid NOT NULL UNIQUE,
    job_id uuid NOT NULL REFERENCES ideco.jobs(id), step_id uuid NOT NULL REFERENCES ideco.job_steps(id),
    period_id uuid NOT NULL REFERENCES ideco.budget_periods(id), rate_id uuid NOT NULL REFERENCES ideco.rate_cards(id),
    request_hash text NOT NULL CHECK(request_hash ~ '^[0-9a-f]{64}$'),
    limits jsonb NOT NULL, amount_usd numeric(30,12) NOT NULL CHECK(amount_usd>=0),
    status text NOT NULL CHECK(status IN ('reserved','in_flight','pending_reconciliation','settled','released')),
    receipt_token uuid, error_code text CHECK(error_code ~ '^[a-z0-9_]{1,64}$'),
    reconciliation_reference text,
    created_at timestamptz NOT NULL DEFAULT now(), dispatched_at timestamptz, settled_at timestamptz
);
CREATE INDEX reservation_job_idx ON ideco.budget_reservations(job_id,status);
CREATE TABLE ideco.reservation_accounts (
    reservation_id uuid NOT NULL REFERENCES ideco.budget_reservations(id),
    account_id uuid NOT NULL REFERENCES ideco.budget_accounts(id),
    PRIMARY KEY(reservation_id,account_id)
);
CREATE TABLE ideco.provider_usage (
    reservation_id uuid PRIMARY KEY REFERENCES ideco.budget_reservations(id),
    provider text NOT NULL, provider_request_id text NOT NULL CHECK(length(provider_request_id) BETWEEN 1 AND 256),
    usage jsonb NOT NULL, cost_usd numeric(30,12) NOT NULL CHECK(cost_usd>=0),
    created_at timestamptz NOT NULL DEFAULT now(), UNIQUE(provider,provider_request_id)
);
CREATE TABLE ideco.provider_outputs (
    reservation_id uuid PRIMARY KEY REFERENCES ideco.provider_usage(reservation_id), content text NOT NULL
);
CREATE TABLE ideco.outbox_events (
    id uuid PRIMARY KEY, aggregate_id uuid NOT NULL, kind text NOT NULL,
    dedupe_key text NOT NULL UNIQUE, payload jsonb NOT NULL, created_at timestamptz NOT NULL DEFAULT now()
);
CREATE FUNCTION ideco.immutable_billing_record() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN RAISE EXCEPTION 'Billing history is immutable' USING ERRCODE='23514'; END $$;
CREATE TRIGGER immutable_rate BEFORE UPDATE OR DELETE ON ideco.rate_cards FOR EACH ROW EXECUTE FUNCTION ideco.immutable_billing_record();
CREATE TRIGGER immutable_usage BEFORE UPDATE OR DELETE ON ideco.provider_usage FOR EACH ROW EXECUTE FUNCTION ideco.immutable_billing_record();
CREATE TRIGGER immutable_output BEFORE UPDATE OR DELETE ON ideco.provider_outputs FOR EACH ROW EXECUTE FUNCTION ideco.immutable_billing_record();

DO $$ DECLARE t text; BEGIN
    FOREACH t IN ARRAY ARRAY['jobs','job_steps','budget_periods','budget_accounts','rate_cards','budget_reservations',
        'reservation_accounts','provider_usage','provider_outputs','outbox_events'] LOOP
        EXECUTE format('ALTER TABLE ideco.%I ENABLE ROW LEVEL SECURITY',t);
        EXECUTE format('ALTER TABLE ideco.%I FORCE ROW LEVEL SECURITY',t);
        EXECUTE format('CREATE POLICY coordinator ON ideco.%I TO ideco_core USING(true) WITH CHECK(true)',t);
        EXECUTE format('GRANT SELECT,INSERT,UPDATE ON ideco.%I TO ideco_core',t);
    END LOOP;
END $$;
CREATE POLICY job_owner ON ideco.jobs FOR SELECT TO ideco_app USING(
    user_id=ideco.context_user() AND organization_id=ideco.context_org() AND authz_version=ideco.context_version()
    AND ideco.content_membership_valid());
CREATE POLICY step_owner ON ideco.job_steps FOR SELECT TO ideco_app USING(EXISTS(SELECT FROM ideco.jobs j WHERE j.id=job_id));
CREATE POLICY period_read ON ideco.budget_periods FOR SELECT TO ideco_app USING(ideco.content_membership_valid() OR ideco.admin_context());
CREATE POLICY account_read ON ideco.budget_accounts FOR SELECT TO ideco_app USING(ideco.admin_context() OR
    (ideco.content_membership_valid() AND ((kind='organization' AND account_key=ideco.context_org()::text)
    OR (kind='user' AND account_key=ideco.context_org()::text || ':' || ideco.context_user()::text))));
CREATE POLICY reservation_read ON ideco.budget_reservations FOR SELECT TO ideco_app USING(EXISTS(SELECT FROM ideco.jobs j WHERE j.id=job_id));
CREATE POLICY usage_read ON ideco.provider_usage FOR SELECT TO ideco_app USING(EXISTS(SELECT FROM ideco.budget_reservations r WHERE r.id=reservation_id));
GRANT SELECT ON ideco.jobs,ideco.budget_periods,ideco.budget_accounts,ideco.provider_usage TO ideco_app;
GRANT SELECT(id,job_id,step_key,ordinal,status,attempts,result_ref,error_code) ON ideco.job_steps TO ideco_app;
GRANT SELECT(id,attempt_id,job_id,step_id,period_id,rate_id,amount_usd,status,error_code,
    created_at,dispatched_at,settled_at) ON ideco.budget_reservations TO ideco_app;
REVOKE ALL ON FUNCTION ideco.immutable_billing_record() FROM PUBLIC;
REVOKE ALL ON ideco.jobs,ideco.job_steps,ideco.budget_periods,ideco.budget_accounts,ideco.rate_cards,
    ideco.budget_reservations,ideco.reservation_accounts,ideco.provider_usage,ideco.provider_outputs,ideco.outbox_events FROM PUBLIC;
