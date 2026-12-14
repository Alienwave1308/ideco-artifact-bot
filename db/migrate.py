"""Explicit, transactional SQL migrations. Never run on application import."""

from hashlib import sha256
from pathlib import Path
import re

import psycopg
from psycopg.pq import TransactionStatus

MIGRATIONS = Path(__file__).with_name("migrations")


class MigrationError(RuntimeError):
    pass


def bootstrap_roles(connection: psycopg.Connection) -> None:
    """Provision dedicated roles on a new cluster; never repair or weaken existing roles.

    Production operators supply authentication/passwords separately. This helper
    does not modify pg_hba.conf or grant the runtime role membership in the owner.
    """
    with connection.transaction():
        connection.execute("""
            DO $$ BEGIN
                IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='ideco_owner') THEN
                    CREATE ROLE ideco_owner NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
                END IF;
                IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='ideco_app') THEN
                    CREATE ROLE ideco_app LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
                END IF;
                IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='ideco_core') THEN
                    CREATE ROLE ideco_core LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
                END IF;
            END $$;
        """)
        rows = connection.execute(
            """SELECT rolname, rolcanlogin, rolsuper, rolcreatedb, rolcreaterole,
            rolreplication, rolbypassrls FROM pg_roles WHERE rolname IN ('ideco_owner','ideco_app','ideco_core')"""
        ).fetchall()
        for name, login, *privileged in rows:
            if any(privileged) or login != (name != "ideco_owner"):
                raise MigrationError("Existing database role has unsafe attributes")
        if connection.execute(
            "SELECT pg_has_role('ideco_app','ideco_core','MEMBER') OR pg_has_role('ideco_core','ideco_app','MEMBER')"
        ).fetchone()[0]:
            raise MigrationError(
                "Application and coordinator roles must remain separate"
            )
        if connection.execute(
            "SELECT pg_has_role('ideco_app','ideco_owner','MEMBER') OR pg_has_role('ideco_core','ideco_owner','MEMBER')"
        ).fetchone()[0]:
            raise MigrationError("Application role must not inherit the schema owner")


def apply_migrations(
    connection: psycopg.Connection, directory: Path = MIGRATIONS
) -> list[str]:
    if connection.info.transaction_status != TransactionStatus.IDLE:
        raise MigrationError(
            "Migrations require an idle connection and their own transaction"
        )
    files = sorted(directory.glob("*.sql"))
    if not files or any(
        not re.fullmatch(r"\d{3}_[a-z0-9_]+\.sql", p.name) for p in files
    ):
        raise MigrationError("Expected numbered SQL migrations")
    applied = []
    with connection.transaction():
        connection.execute("SELECT pg_advisory_xact_lock(480142001)")
        connection.execute(
            "CREATE SCHEMA IF NOT EXISTS ideco AUTHORIZATION ideco_owner"
        )
        owner = connection.execute(
            "SELECT nspowner::regrole::text FROM pg_namespace WHERE nspname='ideco'"
        ).fetchone()[0]
        if owner != "ideco_owner":
            raise MigrationError("Unexpected schema owner")
        connection.execute("SET LOCAL ROLE ideco_owner")
        connection.execute("REVOKE ALL ON SCHEMA ideco FROM PUBLIC")
        connection.execute("""CREATE TABLE IF NOT EXISTS ideco.schema_migrations(
            version text PRIMARY KEY, checksum text NOT NULL,
            applied_at timestamptz NOT NULL DEFAULT now())""")
        existing = dict(
            connection.execute(
                "SELECT version, checksum FROM ideco.schema_migrations"
            ).fetchall()
        )
        for path in files:
            source = path.read_bytes()
            checksum = sha256(source).hexdigest()
            if path.name in existing:
                if existing[path.name] != checksum:
                    raise MigrationError(f"Migration checksum mismatch: {path.name}")
                continue
            connection.execute(source.decode("utf-8"))
            connection.execute(
                "INSERT INTO ideco.schema_migrations(version, checksum) VALUES (%s,%s)",
                (path.name, checksum),
            )
            applied.append(path.name)
    return applied
