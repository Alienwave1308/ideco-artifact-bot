from pathlib import Path

import psycopg
import pytest

from db.migrate import apply_migrations, bootstrap_roles, MigrationError

pytestmark = pytest.mark.postgres


def test_migrations_are_idempotent_and_record_checksums(pg_database):
    admin, _ = pg_database
    with psycopg.connect(admin, autocommit=True) as conn:
        bootstrap_roles(conn)
        assert apply_migrations(conn) == [
            "001_identity_materials.sql",
            "002_budget_jobs.sql",
            "003_local_web.sql",
            "004_material_pipeline.sql",
            "005_uploads_userdata_operations.sql",
            "006_channels_methodology_outline.sql",
            "007_jira_reviews.sql",
            "008_review_followup.sql",
            "009_access_notifications.sql",
        ]
        assert apply_migrations(conn) == []
        row = conn.execute(
            "SELECT version, length(checksum) FROM ideco.schema_migrations"
        ).fetchone()
        assert row == ("001_identity_materials.sql", 64)


def test_changed_applied_migration_is_rejected(pg_database, tmp_path):
    admin, _ = pg_database
    migration_dir = Path(__file__).resolve().parents[2] / "db" / "migrations"
    with psycopg.connect(admin, autocommit=True) as conn:
        bootstrap_roles(conn)
        apply_migrations(conn)
        for source in migration_dir.glob("*.sql"):
            (tmp_path / source.name).write_text(source.read_text() + "\n-- changed\n")
        with pytest.raises(MigrationError, match="checksum"):
            apply_migrations(conn, tmp_path)


def test_failed_migration_rolls_back_ddl_and_version_record(pg_database, tmp_path):
    admin, _ = pg_database
    with psycopg.connect(admin, autocommit=True) as conn:
        bootstrap_roles(conn)
        apply_migrations(conn)
        (tmp_path / "010_broken.sql").write_text(
            "CREATE TABLE ideco.must_not_survive(id int); SELECT 1/0;"
        )
        with pytest.raises(psycopg.errors.DivisionByZero):
            apply_migrations(conn, tmp_path)
        assert (
            conn.execute("SELECT to_regclass('ideco.must_not_survive')").fetchone()[0]
            is None
        )
        assert (
            conn.execute("SELECT count(*) FROM ideco.schema_migrations").fetchone()[0]
            == 9
        )


def test_runtime_role_cannot_migrate_or_read_without_scope(pg_database):
    admin, app = pg_database
    with psycopg.connect(admin, autocommit=True) as conn:
        bootstrap_roles(conn)
        apply_migrations(conn)
    with psycopg.connect(app, autocommit=True) as conn:
        assert conn.execute("SELECT count(*) FROM ideco.materials").fetchone()[0] == 0
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("CREATE TABLE ideco.forbidden(id int)")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("SELECT * FROM ideco.schema_migrations")


def test_migration_refuses_outer_transaction_instead_of_leaking_owner_role(pg_database):
    admin, _ = pg_database
    with psycopg.connect(admin, autocommit=True) as conn:
        bootstrap_roles(conn)
        with conn.transaction():
            with pytest.raises(MigrationError, match="idle"):
                apply_migrations(conn)


def test_upgrade_from_published_first_migration_preserves_existing_data(
    pg_database, tmp_path
):
    from uuid import uuid4

    admin, _ = pg_database
    migration_dir = Path(__file__).resolve().parents[2] / "db" / "migrations"
    original = migration_dir / "001_identity_materials.sql"
    (tmp_path / original.name).write_bytes(original.read_bytes())
    user = uuid4()
    with psycopg.connect(admin, autocommit=True) as conn:
        bootstrap_roles(conn)
        assert apply_migrations(conn, tmp_path) == ["001_identity_materials.sql"]
        conn.execute("INSERT INTO ideco.users(id) VALUES (%s)", (user,))
        assert apply_migrations(conn) == [
            "002_budget_jobs.sql",
            "003_local_web.sql",
            "004_material_pipeline.sql",
            "005_uploads_userdata_operations.sql",
            "006_channels_methodology_outline.sql",
            "007_jira_reviews.sql",
            "008_review_followup.sql",
            "009_access_notifications.sql",
        ]
        assert (
            conn.execute("SELECT id FROM ideco.users WHERE id=%s", (user,)).fetchone()[
                0
            ]
            == user
        )
