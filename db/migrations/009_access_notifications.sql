-- A narrow, audited mutation boundary; runtime roles gain no direct identity writes.
CREATE TABLE ideco.access_audit (
 id uuid PRIMARY KEY, actor_id uuid NOT NULL, actor_org uuid NOT NULL,
 target_id uuid NOT NULL, target_org uuid NOT NULL,
 old_state jsonb NOT NULL, new_state jsonb NOT NULL,
 reason text NOT NULL CHECK(length(btrim(reason)) BETWEEN 3 AND 300),
 action text NOT NULL CHECK(action IN ('change','revoke')),
 created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
ALTER TABLE ideco.access_audit ENABLE ROW LEVEL SECURITY;
ALTER TABLE ideco.access_audit FORCE ROW LEVEL SECURITY;
CREATE POLICY owner_access_audit ON ideco.access_audit TO ideco_owner USING(true) WITH CHECK(true);
CREATE POLICY core_access_audit ON ideco.access_audit FOR SELECT TO ideco_core USING(true);
GRANT SELECT ON ideco.access_audit TO ideco_core;
CREATE TRIGGER immutable_audit BEFORE UPDATE OR DELETE ON ideco.access_audit
 FOR EACH ROW EXECUTE FUNCTION ideco.immutable_billing_record();
-- ideco_owner is NOLOGIN/NOBYPASSRLS; these policies serve only the definer below.
CREATE POLICY owner_identity_function ON ideco.users TO ideco_owner USING(true) WITH CHECK(true);
CREATE POLICY owner_identity_function ON ideco.organizations TO ideco_owner USING(true) WITH CHECK(true);
CREATE POLICY owner_identity_function ON ideco.memberships TO ideco_owner USING(true) WITH CHECK(true);
CREATE FUNCTION ideco.change_membership(
 actor_user uuid,actor_org uuid,actor_version bigint,target_user uuid,target_org uuid,
 expected_version bigint,new_roles text[],new_active boolean,change_reason text,revoke_only boolean
) RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,ideco AS $$
DECLARE old_row ideco.memberships; changed ideco.memberships; org_kind text; audit_id uuid; before_state jsonb; after_state jsonb;
BEGIN
 PERFORM pg_advisory_xact_lock(480142010);
 IF NOT EXISTS(SELECT FROM ideco.memberships m JOIN ideco.users u ON u.id=m.user_id JOIN ideco.organizations o ON o.id=m.organization_id
  WHERE m.user_id=actor_user AND m.organization_id=actor_org AND m.authz_version=actor_version
  AND m.active AND u.active AND o.active AND o.kind='ideco' AND 'admin'=ANY(m.roles)) THEN
  RAISE EXCEPTION 'Not authorized' USING ERRCODE='42501';
 END IF;
 IF actor_user=target_user THEN RAISE EXCEPTION 'Self changes forbidden' USING ERRCODE='42501'; END IF;
 SELECT * INTO old_row FROM ideco.memberships WHERE user_id=target_user AND organization_id=target_org FOR UPDATE;
 IF NOT FOUND THEN RAISE EXCEPTION 'Not authorized' USING ERRCODE='42501'; END IF;
 IF expected_version IS NULL OR expected_version<1 OR old_row.authz_version<>expected_version THEN RAISE EXCEPTION 'Stale membership' USING ERRCODE='40001'; END IF;
 IF change_reason IS NULL OR length(btrim(change_reason)) NOT BETWEEN 3 AND 300 OR new_active IS NULL OR revoke_only IS NULL THEN
  RAISE EXCEPTION 'Invalid change' USING ERRCODE='23514';
 END IF;
 SELECT kind INTO org_kind FROM ideco.organizations WHERE id=target_org;
 IF new_roles IS NULL OR array_ndims(new_roles)<>1 OR cardinality(new_roles)=0 OR array_position(new_roles,NULL) IS NOT NULL
  OR NOT new_roles <@ ARRAY['user','partner','manager','admin','methodology_owner']::text[]
  OR (org_kind='partner' AND (new_roles<>ARRAY['partner']::text[]))
  OR (org_kind='ideco' AND ('partner'=ANY(new_roles) OR NOT 'user'=ANY(new_roles))) THEN
  RAISE EXCEPTION 'Invalid roles' USING ERRCODE='23514';
 END IF;
 IF cardinality(new_roles)<>(SELECT count(DISTINCT r) FROM unnest(new_roles) r) THEN
  RAISE EXCEPTION 'Duplicate roles' USING ERRCODE='23514';
 END IF;
 IF revoke_only AND (NOT (new_roles @> old_row.roles AND old_row.roles @> new_roles) OR new_active IS DISTINCT FROM old_row.active) THEN
  RAISE EXCEPTION 'Revoke cannot edit roles' USING ERRCODE='23514';
 END IF;
 IF revoke_only THEN new_roles=old_row.roles; END IF;
 before_state=jsonb_build_object('roles',old_row.roles,'active',old_row.active,'authz_version',old_row.authz_version);
 UPDATE ideco.memberships SET roles=new_roles,active=new_active WHERE user_id=target_user AND organization_id=target_org RETURNING * INTO changed;
 after_state=jsonb_build_object('roles',changed.roles,'active',changed.active,'authz_version',changed.authz_version);
 audit_id=gen_random_uuid();
 INSERT INTO ideco.access_audit(id,actor_id,actor_org,target_id,target_org,old_state,new_state,reason,action)
 VALUES(audit_id,actor_user,actor_org,target_user,target_org,before_state,after_state,btrim(change_reason),CASE WHEN revoke_only THEN 'revoke' ELSE 'change' END);
 RETURN after_state||jsonb_build_object('user_id',target_user,'organization_id',target_org,'organization_kind',org_kind,'audit_id',audit_id);
END $$;
REVOKE ALL ON FUNCTION ideco.change_membership(uuid,uuid,bigint,uuid,uuid,bigint,text[],boolean,text,boolean) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ideco.change_membership(uuid,uuid,bigint,uuid,uuid,bigint,text[],boolean,text,boolean) TO ideco_core;

CREATE TABLE ideco.notification_deliveries (
 id uuid PRIMARY KEY, event_id uuid NOT NULL UNIQUE REFERENCES ideco.outbox_events(id),
 status text NOT NULL DEFAULT 'queued' CHECK(status IN ('queued','running','retry_wait','delivered','failed')),
 attempts integer NOT NULL DEFAULT 0 CHECK(attempts BETWEEN 0 AND 20),
 redrives integer NOT NULL DEFAULT 0 CHECK(redrives BETWEEN 0 AND 3),
 available_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 lease_token uuid,lease_until timestamptz,last_code text,
 receipt_hash text CHECK(receipt_hash ~ '^[0-9a-f]{64}$'),
 created_at timestamptz NOT NULL DEFAULT clock_timestamp(),updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 CHECK((status='running' AND lease_token IS NOT NULL AND lease_until IS NOT NULL)
   OR (status<>'running' AND lease_token IS NULL AND lease_until IS NULL))
);
CREATE INDEX notification_ready ON ideco.notification_deliveries(status,available_at);
ALTER TABLE ideco.notification_deliveries ENABLE ROW LEVEL SECURITY;
ALTER TABLE ideco.notification_deliveries FORCE ROW LEVEL SECURITY;
CREATE POLICY coordinator ON ideco.notification_deliveries TO ideco_core USING(true) WITH CHECK(true);
GRANT SELECT,INSERT,UPDATE ON ideco.notification_deliveries TO ideco_core;
