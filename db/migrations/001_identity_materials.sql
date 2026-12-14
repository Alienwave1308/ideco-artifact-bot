CREATE TABLE ideco.organizations (
    id uuid PRIMARY KEY,
    kind text NOT NULL CHECK (kind IN ('ideco','partner')),
    active boolean NOT NULL DEFAULT true,
    UNIQUE(id,kind)
);
CREATE TABLE ideco.users (
    id uuid PRIMARY KEY,
    active boolean NOT NULL DEFAULT true
);
CREATE TABLE ideco.memberships (
    user_id uuid NOT NULL REFERENCES ideco.users(id),
    organization_id uuid NOT NULL REFERENCES ideco.organizations(id),
    roles text[] NOT NULL DEFAULT '{}'
        CHECK (roles <@ ARRAY['user','partner','manager','admin','methodology_owner']::text[]),
    active boolean NOT NULL DEFAULT true,
    authz_version bigint NOT NULL DEFAULT 1 CHECK (authz_version > 0),
    PRIMARY KEY (user_id,organization_id)
);
CREATE FUNCTION ideco.validate_membership() RETURNS trigger LANGUAGE plpgsql SET search_path=pg_catalog,ideco AS $$
DECLARE org_kind text;
BEGIN
    SELECT kind INTO org_kind FROM ideco.organizations WHERE id=NEW.organization_id;
    IF (org_kind='partner' AND NOT NEW.roles <@ ARRAY['partner']::text[])
        OR (org_kind='ideco' AND 'partner'=ANY(NEW.roles)) THEN
        RAISE EXCEPTION 'Role is incompatible with organization' USING ERRCODE='23514';
    END IF;
    IF TG_OP='UPDATE' THEN
        IF (NEW.user_id,NEW.organization_id) IS DISTINCT FROM (OLD.user_id,OLD.organization_id) THEN
            RAISE EXCEPTION 'Membership identity is immutable' USING ERRCODE='23514';
        END IF;
        NEW.authz_version := OLD.authz_version + 1;
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER validate_membership BEFORE INSERT OR UPDATE ON ideco.memberships
    FOR EACH ROW EXECUTE FUNCTION ideco.validate_membership();
CREATE FUNCTION ideco.invalidate_memberships() RETURNS trigger LANGUAGE plpgsql SET search_path=pg_catalog,ideco AS $$
BEGIN
    IF TG_TABLE_NAME='users' THEN
        UPDATE ideco.memberships SET active=active WHERE user_id=NEW.id;
    ELSE
        UPDATE ideco.memberships SET active=active WHERE organization_id=NEW.id;
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER invalidate_user_memberships AFTER UPDATE OF active ON ideco.users
    FOR EACH ROW WHEN (OLD.active IS DISTINCT FROM NEW.active) EXECUTE FUNCTION ideco.invalidate_memberships();
CREATE TRIGGER invalidate_org_memberships AFTER UPDATE OF active ON ideco.organizations
    FOR EACH ROW WHEN (OLD.active IS DISTINCT FROM NEW.active) EXECUTE FUNCTION ideco.invalidate_memberships();

CREATE TABLE ideco.materials (
    id uuid PRIMARY KEY,
    organization_id uuid NOT NULL,
    organization_kind text NOT NULL,
    owner_id uuid NOT NULL,
    kind text NOT NULL DEFAULT 'source' CHECK (kind IN ('source','generated')),
    visibility text NOT NULL DEFAULT 'unclassified' CHECK (visibility IN
        ('unclassified','internal_ideco','approved_external','private_user','private_organization')),
    status text NOT NULL DEFAULT 'draft' CHECK (status IN ('draft','under_review','approved','rejected','archived')),
    current_version integer NOT NULL CHECK (current_version > 0),
    review_version integer,
    review_verdict text CHECK (review_verdict IN ('passed','failed')),
    review_blocking boolean,
    FOREIGN KEY(organization_id,organization_kind) REFERENCES ideco.organizations(id,kind),
    FOREIGN KEY(owner_id,organization_id) REFERENCES ideco.memberships(user_id,organization_id),
    CHECK ((review_version IS NULL AND review_verdict IS NULL AND review_blocking IS NULL)
        OR (review_version IS NOT NULL AND review_version > 0 AND review_verdict IS NOT NULL AND review_blocking IS NOT NULL)),
    CHECK (review_verdict IS DISTINCT FROM 'passed' OR NOT review_blocking)
);
CREATE INDEX materials_organization_idx ON ideco.materials(organization_id);
CREATE TABLE ideco.source_versions (
    material_id uuid NOT NULL REFERENCES ideco.materials(id),
    version integer NOT NULL CHECK(version > 0),
    title text NOT NULL CHECK(length(btrim(title)) > 0),
    content_sha256 text NOT NULL CHECK(content_sha256 ~ '^[0-9a-f]{64}$'),
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY(material_id,version)
);
ALTER TABLE ideco.materials ADD FOREIGN KEY(id,current_version) REFERENCES ideco.source_versions(material_id,version)
    DEFERRABLE INITIALLY DEFERRED;
CREATE TABLE ideco.document_contents (
    material_id uuid NOT NULL,
    version integer NOT NULL,
    content text NOT NULL,
    PRIMARY KEY(material_id,version),
    FOREIGN KEY(material_id,version) REFERENCES ideco.source_versions(material_id,version)
);
CREATE TABLE ideco.reviews (
    material_id uuid NOT NULL,
    material_version integer NOT NULL,
    verdict text NOT NULL CHECK(verdict IN ('passed','failed')),
    blocking boolean NOT NULL DEFAULT false,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY(material_id,material_version),
    FOREIGN KEY(material_id,material_version) REFERENCES ideco.source_versions(material_id,version),
    CHECK(verdict <> 'passed' OR NOT blocking)
);
ALTER TABLE ideco.materials ADD FOREIGN KEY(id,review_version) REFERENCES ideco.reviews(material_id,material_version)
    DEFERRABLE INITIALLY DEFERRED;

CREATE FUNCTION ideco.immutable_version() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN RAISE EXCEPTION 'Material versions and review records are immutable' USING ERRCODE='23514'; END $$;
CREATE TRIGGER immutable_source BEFORE UPDATE OR DELETE ON ideco.source_versions
    FOR EACH ROW EXECUTE FUNCTION ideco.immutable_version();
CREATE TRIGGER immutable_content BEFORE UPDATE OR DELETE ON ideco.document_contents
    FOR EACH ROW EXECUTE FUNCTION ideco.immutable_version();
CREATE TRIGGER immutable_review BEFORE UPDATE OR DELETE ON ideco.reviews
    FOR EACH ROW EXECUTE FUNCTION ideco.immutable_version();
CREATE FUNCTION ideco.check_content_hash() RETURNS trigger LANGUAGE plpgsql SET search_path=pg_catalog,ideco AS $$
DECLARE expected text;
BEGIN
    SELECT content_sha256 INTO expected FROM ideco.source_versions WHERE material_id=NEW.material_id AND version=NEW.version;
    IF expected IS NULL OR expected <> encode(sha256(convert_to(NEW.content,'UTF8')),'hex') THEN
        RAISE EXCEPTION 'Content hash does not match version metadata' USING ERRCODE='23514';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER check_content_hash BEFORE INSERT ON ideco.document_contents
    FOR EACH ROW EXECUTE FUNCTION ideco.check_content_hash();
CREATE FUNCTION ideco.check_review_snapshot() RETURNS trigger LANGUAGE plpgsql SET search_path=pg_catalog,ideco AS $$
BEGIN
    IF NEW.review_version IS NOT NULL AND NOT EXISTS (
        SELECT FROM ideco.reviews r WHERE r.material_id=NEW.id AND r.material_version=NEW.review_version
            AND r.verdict=NEW.review_verdict AND r.blocking=NEW.review_blocking
    ) THEN
        RAISE EXCEPTION 'Review snapshot requires a matching immutable review' USING ERRCODE='23514';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER check_review_snapshot BEFORE INSERT OR UPDATE ON ideco.materials
    FOR EACH ROW EXECUTE FUNCTION ideco.check_review_snapshot();
CREATE FUNCTION ideco.publish_review_snapshot() RETURNS trigger LANGUAGE plpgsql SET search_path=pg_catalog,ideco AS $$
BEGIN
    UPDATE ideco.materials SET review_version=NEW.material_version, review_verdict=NEW.verdict,
        review_blocking=NEW.blocking WHERE id=NEW.material_id AND current_version=NEW.material_version;
    RETURN NEW;
END $$;
CREATE TRIGGER publish_review_snapshot AFTER INSERT ON ideco.reviews
    FOR EACH ROW EXECUTE FUNCTION ideco.publish_review_snapshot();

-- These settings are supplied by trusted server code after authentication.
-- They are not authentication credentials and must never come from request SQL.
CREATE FUNCTION ideco.context_user() RETURNS uuid LANGUAGE sql STABLE SET search_path=pg_catalog AS $$
    SELECT nullif(current_setting('ideco.user_id',true),'')::uuid $$;
CREATE FUNCTION ideco.context_org() RETURNS uuid LANGUAGE sql STABLE SET search_path=pg_catalog AS $$
    SELECT nullif(current_setting('ideco.organization_id',true),'')::uuid $$;
CREATE FUNCTION ideco.context_version() RETURNS bigint LANGUAGE sql STABLE SET search_path=pg_catalog AS $$
    SELECT nullif(current_setting('ideco.authz_version',true),'')::bigint $$;

ALTER TABLE ideco.organizations ENABLE ROW LEVEL SECURITY;
ALTER TABLE ideco.organizations FORCE ROW LEVEL SECURITY;
ALTER TABLE ideco.users ENABLE ROW LEVEL SECURITY;
ALTER TABLE ideco.users FORCE ROW LEVEL SECURITY;
ALTER TABLE ideco.memberships ENABLE ROW LEVEL SECURITY;
ALTER TABLE ideco.memberships FORCE ROW LEVEL SECURITY;
CREATE POLICY organization_self ON ideco.organizations FOR SELECT TO ideco_app USING(id=ideco.context_org());
CREATE POLICY user_self ON ideco.users FOR SELECT TO ideco_app USING(id=ideco.context_user());
CREATE POLICY membership_self ON ideco.memberships FOR SELECT TO ideco_app
    USING(user_id=ideco.context_user() AND organization_id=ideco.context_org());

CREATE FUNCTION ideco.content_membership_valid() RETURNS boolean LANGUAGE sql STABLE SET search_path=pg_catalog,ideco AS $$
    SELECT EXISTS (
        SELECT FROM ideco.memberships m JOIN ideco.users u ON u.id=m.user_id
            JOIN ideco.organizations o ON o.id=m.organization_id
        WHERE m.user_id=ideco.context_user() AND m.organization_id=ideco.context_org()
            AND m.authz_version=ideco.context_version() AND m.active AND u.active AND o.active
            AND ((o.kind='ideco' AND 'user'=ANY(m.roles)) OR (o.kind='partner' AND 'partner'=ANY(m.roles)))
    ) $$;

ALTER TABLE ideco.materials ENABLE ROW LEVEL SECURITY;
ALTER TABLE ideco.materials FORCE ROW LEVEL SECURITY;
CREATE POLICY material_read ON ideco.materials FOR SELECT TO ideco_app USING (
    ideco.content_membership_valid() AND status <> 'archived'
    AND (
        (visibility='approved_external' AND organization_kind='ideco' AND status='approved')
        OR (organization_id=ideco.context_org() AND (
            (visibility='internal_ideco' AND organization_kind='ideco')
            OR visibility='private_organization'
            OR (visibility='private_user' AND owner_id=ideco.context_user())
        ))
    )
    AND (
        (SELECT kind FROM ideco.organizations WHERE id=ideco.context_org()) <> 'partner'
        OR kind <> 'generated'
        OR (review_version=current_version AND review_verdict='passed' AND NOT review_blocking)
    )
);
ALTER TABLE ideco.source_versions ENABLE ROW LEVEL SECURITY;
ALTER TABLE ideco.source_versions FORCE ROW LEVEL SECURITY;
CREATE POLICY source_read ON ideco.source_versions FOR SELECT TO ideco_app USING (
    EXISTS(SELECT FROM ideco.materials m WHERE m.id=material_id AND m.current_version=version)
);
ALTER TABLE ideco.document_contents ENABLE ROW LEVEL SECURITY;
ALTER TABLE ideco.document_contents FORCE ROW LEVEL SECURITY;
CREATE POLICY content_read ON ideco.document_contents FOR SELECT TO ideco_app USING (
    EXISTS(SELECT FROM ideco.materials m WHERE m.id=material_id AND m.current_version=version)
);
ALTER TABLE ideco.reviews ENABLE ROW LEVEL SECURITY;
ALTER TABLE ideco.reviews FORCE ROW LEVEL SECURITY;
CREATE POLICY review_read ON ideco.reviews FOR SELECT TO ideco_app USING (
    EXISTS(SELECT FROM ideco.materials m WHERE m.id=material_id AND m.current_version=material_version)
);

REVOKE ALL ON ALL TABLES IN SCHEMA ideco FROM PUBLIC;
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA ideco FROM PUBLIC;
GRANT USAGE ON SCHEMA ideco TO ideco_app;
GRANT SELECT ON ideco.organizations, ideco.users, ideco.memberships, ideco.materials,
    ideco.source_versions, ideco.document_contents, ideco.reviews TO ideco_app;
GRANT EXECUTE ON FUNCTION ideco.context_user(), ideco.context_org(), ideco.context_version(),
    ideco.content_membership_valid() TO ideco_app;
