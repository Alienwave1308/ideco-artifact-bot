from hashlib import sha256
from uuid import UUID

import psycopg
from psycopg.rows import dict_row
import pytest

from core.auth.policies import AuthorizationService
from core.contracts import Action, Principal, Role
from core.errors import AccessDenied
from core.knowledge.service import ScopedKnowledgeService
from db.migrate import apply_migrations, bootstrap_roles
from db.postgres import Database, scoped_transaction, UnsafeDatabaseRole
from db.repositories import PostgresPrincipalDirectory, PostgresKnowledgeRepository

pytestmark = pytest.mark.postgres


def uid(value):
    return UUID(int=value)


@pytest.fixture
def populated(pg_database):
    admin, app = pg_database
    with psycopg.connect(admin, autocommit=True) as conn:
        bootstrap_roles(conn)
        apply_migrations(conn)
        with conn.transaction():
            for org_id, kind in [(1, "ideco"), (2, "partner"), (3, "partner")]:
                conn.execute("INSERT INTO ideco.organizations(id, kind) VALUES (%s,%s)", (uid(org_id), kind))
            for user_id, org_id, roles in [(10, 1, ["user"]), (12, 1, ["user", "admin"]),
                                            (20, 2, ["partner"]), (21, 2, ["partner"]), (30, 3, ["partner"])]:
                conn.execute("INSERT INTO ideco.users(id) VALUES (%s)", (uid(user_id),))
                conn.execute("INSERT INTO ideco.memberships(user_id, organization_id, roles) VALUES (%s,%s,%s)",
                             (uid(user_id), uid(org_id), roles))
            rows = [
                (100, 1, 10, "approved_external", "approved", "source", 1),
                (101, 1, 10, "internal_ideco", "approved", "source", 1),
                (102, 2, 20, "private_organization", "approved", "source", 1),
                (103, 3, 30, "private_organization", "approved", "source", 1),
                (104, 2, 21, "private_user", "draft", "source", 1),
                (105, 1, 10, "unclassified", "approved", "source", 1),
                (106, 1, 10, "approved_external", "draft", "source", 1),
                (107, 2, 20, "private_organization", "approved", "generated", 1),
                (108, 2, 20, "private_organization", "approved", "generated", 1),
                (109, 2, 20, "private_organization", "approved", "generated", 2),
                (110, 1, 10, "approved_external", "archived", "source", 1),
            ]
            for material_id, org_id, owner, visibility, status, kind, version in rows:
                conn.execute("""INSERT INTO ideco.materials
                    (id, organization_id, organization_kind, owner_id, visibility, status, kind, current_version)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
                    (uid(material_id), uid(org_id), "ideco" if org_id == 1 else "partner", uid(owner), visibility, status, kind, version))
                for number in range(1, version + 1):
                    content = f"Synthetic document {material_id} version {number}"
                    conn.execute("""INSERT INTO ideco.source_versions(material_id, version, title, content_sha256)
                        VALUES (%s,%s,%s,%s)""", (uid(material_id), number, f"Material {material_id}", sha256(content.encode()).hexdigest()))
                    conn.execute("INSERT INTO ideco.document_contents(material_id, version, content) VALUES (%s,%s,%s)",
                                 (uid(material_id), number, content))
            for material_id in [108, 109]:
                conn.execute("""INSERT INTO ideco.reviews(material_id, material_version, verdict, blocking)
                    VALUES (%s,1,'passed',false)""", (uid(material_id),))
    return admin, Database(app)


def actor(database, user=20, org=2):
    directory = PostgresPrincipalDirectory(database, uid(org))
    principal = directory.get_principal(uid(user))
    assert principal is not None
    return principal, directory


def service(database, user=20, org=2):
    principal, directory = actor(database, user, org)
    repository = PostgresKnowledgeRepository(database, principal)
    return principal, ScopedKnowledgeService(repository, AuthorizationService(directory))


def test_real_repository_and_rls_hide_internal_and_foreign_documents(populated):
    _, database = populated
    principal, knowledge = service(database)
    assert [row.title for row in knowledge.search(principal, "Material")] == ["Material 100", "Material 102", "Material 108"]
    assert knowledge.get(principal, uid(100)).content == "Synthetic document 100 version 1"
    for denied in [101, 103, 104, 105, 106, 107, 109, 110, 999]:
        with pytest.raises(AccessDenied):
            knowledge.get(principal, uid(denied))


def test_raw_sql_is_scoped_in_metadata_and_content_tables(populated):
    _, database = populated
    principal, _ = actor(database)
    with database.session(principal) as conn:
        for table in ["materials", "source_versions", "document_contents"]:
            column = "id" if table == "materials" else "material_id"
            rows = conn.execute(f"SELECT {column} AS id FROM ideco.{table} ORDER BY {column}").fetchall()
            assert [row["id"] for row in rows] == [uid(100), uid(102), uid(108)]


def test_unscoped_connection_cannot_read_any_tenant(populated):
    _, database = populated
    with database.connect() as conn:
        for table in ["memberships", "materials", "source_versions", "document_contents", "reviews"]:
            assert conn.execute(f"SELECT count(*) AS n FROM ideco.{table}").fetchone()["n"] == 0


@pytest.mark.parametrize("rollback", [False, True])
def test_scope_does_not_leak_when_connection_is_reused(populated, rollback):
    _, database = populated
    principal, _ = actor(database)
    with database.connect() as conn:
        try:
            with scoped_transaction(conn, principal):
                assert conn.execute("SELECT count(*) AS n FROM ideco.materials").fetchone()["n"] == 3
                if rollback:
                    raise ValueError("synthetic rollback")
        except ValueError:
            assert rollback
        assert conn.execute("SELECT count(*) AS n FROM ideco.materials").fetchone()["n"] == 0
        assert conn.execute("SELECT nullif(current_setting('ideco.user_id', true),'') AS v").fetchone()["v"] is None
        other, _ = actor(database, 30, 3)
        with scoped_transaction(conn, other):
            ids = conn.execute("SELECT id FROM ideco.materials ORDER BY id").fetchall()
            assert [r["id"] for r in ids] == [uid(100), uid(103)]


def test_nested_scope_is_rejected_instead_of_polluting_outer_transaction(populated):
    _, database = populated
    principal, _ = actor(database)
    with database.connect() as conn:
        with conn.transaction():
            with pytest.raises(RuntimeError, match="idle"):
                with scoped_transaction(conn, principal):
                    pass


def test_privileged_database_credentials_are_rejected(populated):
    admin, _ = populated
    with pytest.raises(UnsafeDatabaseRole):
        with Database(admin).connect():
            pass


def test_set_role_does_not_hide_privileged_login(populated):
    admin, database = populated
    principal, _ = actor(database)
    with psycopg.connect(admin, autocommit=True, row_factory=dict_row) as conn:
        conn.execute("SET ROLE ideco_app")
        with pytest.raises(UnsafeDatabaseRole):
            with scoped_transaction(conn, principal):
                pass


def test_runtime_rejects_application_role_with_privileged_membership(populated):
    admin, database = populated
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute("CREATE ROLE unexpected_super NOLOGIN SUPERUSER")
        conn.execute("GRANT unexpected_super TO ideco_app")
        try:
            with pytest.raises(UnsafeDatabaseRole):
                with database.connect():
                    pass
        finally:
            conn.execute("REVOKE unexpected_super FROM ideco_app")
            conn.execute("DROP ROLE unexpected_super")


def test_runtime_rejects_application_role_that_owns_protected_table(populated):
    admin, database = populated
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute("ALTER TABLE ideco.materials OWNER TO ideco_app")
        with pytest.raises(UnsafeDatabaseRole):
            with database.connect():
                pass


def test_runtime_rejects_application_role_that_owns_schema(populated):
    admin, database = populated
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute("ALTER SCHEMA ideco OWNER TO ideco_app")
        with pytest.raises(UnsafeDatabaseRole):
            with database.connect():
                pass


@pytest.mark.parametrize("setting", ["DISABLE ROW LEVEL SECURITY", "NO FORCE ROW LEVEL SECURITY"])
def test_runtime_fails_closed_when_rls_is_disabled_or_not_forced(populated, setting):
    admin, database = populated
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute("ALTER TABLE ideco.source_versions " + setting)
        with pytest.raises(UnsafeDatabaseRole):
            with database.connect():
                pass


def test_identity_lookup_scope_cannot_read_materials(populated):
    _, database = populated
    with database.identity_session(uid(20), uid(2)) as conn:
        assert conn.execute("SELECT count(*) AS n FROM ideco.memberships").fetchone()["n"] == 1
        assert conn.execute("SELECT count(*) AS n FROM ideco.document_contents").fetchone()["n"] == 0


def test_scope_forces_read_committed_even_if_session_default_is_weaker_for_revocation(populated):
    _, database = populated
    principal, _ = actor(database)
    with database.connect() as conn:
        conn.execute("SET default_transaction_isolation='repeatable read'")
        with scoped_transaction(conn, principal):
            assert conn.execute("SHOW transaction_isolation").fetchone()["transaction_isolation"] == "read committed"


@pytest.mark.parametrize("mutation", ["membership", "user", "organization"])
def test_stale_scopes_and_principals_are_denied_after_revocation(populated, mutation):
    admin, database = populated
    principal, knowledge = service(database)
    assert knowledge.get(principal, uid(100))
    with psycopg.connect(admin, autocommit=True) as conn:
        if mutation == "membership":
            conn.execute("UPDATE ideco.memberships SET active=false WHERE user_id=%s", (uid(20),))
        elif mutation == "user":
            conn.execute("UPDATE ideco.users SET active=false WHERE id=%s", (uid(20),))
        else:
            conn.execute("UPDATE ideco.organizations SET active=false WHERE id=%s", (uid(2),))
    with pytest.raises(AccessDenied):
        knowledge.get(principal, uid(100))
    with database.session(principal) as conn:
        assert conn.execute("SELECT count(*) AS n FROM ideco.materials").fetchone()["n"] == 0


def test_reactivation_does_not_revive_old_scope(populated):
    admin, database = populated
    original, _ = actor(database)
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute("UPDATE ideco.users SET active=false WHERE id=%s", (uid(20),))
        conn.execute("UPDATE ideco.users SET active=true WHERE id=%s", (uid(20),))
    renewed, _ = actor(database)
    assert renewed.authz_version > original.authz_version
    with database.session(original) as conn:
        assert conn.execute("SELECT count(*) AS n FROM ideco.materials").fetchone()["n"] == 0


def test_admin_role_does_not_read_private_partner_content(populated):
    _, database = populated
    principal, knowledge = service(database, 12, 1)
    assert Role.ADMIN in principal.roles
    with pytest.raises(AccessDenied):
        knowledge.get(principal, uid(102))


def test_partner_roles_are_validated_in_database_not_only_python(populated):
    admin, _ = populated
    with psycopg.connect(admin, autocommit=True) as conn:
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute("UPDATE ideco.memberships SET roles=ARRAY['admin'] WHERE user_id=%s", (uid(20),))


def test_versions_are_immutable_even_for_data_operator(populated):
    admin, _ = populated
    with psycopg.connect(admin, autocommit=True) as conn:
        for query in ["UPDATE ideco.source_versions SET title='changed'", "UPDATE ideco.document_contents SET content='changed'",
                      "DELETE FROM ideco.reviews"]:
            with pytest.raises(psycopg.errors.CheckViolation):
                conn.execute(query)


def test_runtime_cannot_publish_or_insert_review(populated):
    _, database = populated
    principal, _ = actor(database)
    with database.session(principal) as conn:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("UPDATE ideco.materials SET visibility='approved_external'")
    with database.session(principal) as conn:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("INSERT INTO ideco.reviews(material_id, material_version, verdict) VALUES (%s,1,'passed')", (uid(107),))


def test_forged_review_snapshot_cannot_unlock_generated_material(populated):
    admin, database = populated
    with psycopg.connect(admin, autocommit=True) as conn:
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute("""UPDATE ideco.materials SET review_version=1, review_verdict='passed', review_blocking=false
                WHERE id=%s""", (uid(107),))
    principal, knowledge = service(database)
    with pytest.raises(AccessDenied):
        knowledge.get(principal, uid(107))


def test_partial_review_snapshot_is_rejected_by_schema(populated):
    admin, _ = populated
    with psycopg.connect(admin, autocommit=True) as conn:
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute("UPDATE ideco.materials SET review_verdict='passed',review_blocking=false WHERE id=%s", (uid(107),))


def test_content_hash_is_checked_when_operator_inserts_version(populated):
    admin, _ = populated
    with psycopg.connect(admin, autocommit=True) as conn:
        with conn.transaction():
            conn.execute("INSERT INTO ideco.source_versions(material_id,version,title,content_sha256) VALUES (%s,2,'Next',%s)",
                         (uid(100), "0" * 64))
            with pytest.raises(psycopg.errors.CheckViolation):
                conn.execute("INSERT INTO ideco.document_contents(material_id,version,content) VALUES (%s,2,'Bad hash')", (uid(100),))


def test_repository_cannot_reuse_another_principals_scope(populated):
    _, database = populated
    principal, directory = actor(database)
    repository = PostgresKnowledgeRepository(database, principal)
    other, _ = actor(database, 30, 3)
    with pytest.raises(AccessDenied):
        repository.iter_metadata(other)
    row = repository.get_metadata(uid(100))
    wrong = AuthorizationService(PostgresPrincipalDirectory(database, uid(3))).authorize(other, Action.USE_AS_SOURCE, row.resource)
    with pytest.raises(AccessDenied):
        repository.load_document(wrong)
