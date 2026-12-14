"""Disposable PostgreSQL, private Unix socket, no TCP or existing databases."""

from pathlib import Path
import os
import shutil
import subprocess
import tempfile

import psycopg
from psycopg.conninfo import make_conninfo
import pytest


@pytest.fixture(scope="session")
def pg_cluster(request):
    # libpq environment defaults must not redirect tests to a developer's DB.
    with pytest.MonkeyPatch.context() as environment:
        for key in list(os.environ):
            if key.startswith("PG"):
                environment.delenv(key)
        yield from _temporary_cluster(request)


def _temporary_cluster(request):
    candidates = [os.getenv("IDECO_PG_BIN", ""), "/opt/homebrew/opt/postgresql@17/bin"]
    executable = shutil.which("initdb")
    if executable:
        candidates.append(str(Path(executable).parent))
    candidates.extend(str(p) for p in Path("/usr/lib/postgresql").glob("*/bin"))
    bin_dir = next(
        (Path(p) for p in candidates if p and (Path(p) / "initdb").is_file()), None
    )
    if bin_dir is None:
        if request.config.getoption("--require-postgres"):
            pytest.fail("PostgreSQL binaries not found; set IDECO_PG_BIN")
        pytest.skip("PostgreSQL binaries not found; use --require-postgres in CI")

    # /tmp keeps Unix socket names below the platform path-length limit.
    with tempfile.TemporaryDirectory(
        prefix="ideco-pg-",
        dir="/private/tmp" if Path("/private/tmp").exists() else "/tmp",
    ) as temp:
        root = Path(temp)
        root.chmod(0o700)
        data, sockets = root / "data", root / "sockets"
        sockets.mkdir(mode=0o700)
        env = os.environ | {"LC_ALL": "C", "LANG": "C"}
        share = bin_dir.resolve().parent / "share" / "postgresql"
        share_args = ["-L", str(share)] if (share / "postgres.bki").is_file() else []
        initialized = subprocess.run(
            [
                str(bin_dir / "initdb"),
                "-D",
                str(data),
                "-U",
                "postgres",
                "--auth-local=trust",
                "--auth-host=scram-sha-256",
                "--encoding=UTF8",
                "--no-locale",
                *share_args,
            ],
            capture_output=True,
            text=True,
            env=env,
            timeout=60,
        )
        if initialized.returncode:
            pytest.fail(
                "PostgreSQL initdb failed: " + initialized.stderr, pytrace=False
            )
        with (data / "postgresql.conf").open("a") as out:
            out.write(
                f"\nlisten_addresses = ''\nunix_socket_directories = '{sockets}'\nunix_socket_permissions = 0700\n"
            )
        started = False
        try:
            subprocess.run(
                [
                    str(bin_dir / "pg_ctl"),
                    "-D",
                    str(data),
                    "-l",
                    str(root / "postgres.log"),
                    "-w",
                    "start",
                ],
                check=True,
                capture_output=True,
                text=True,
                timeout=60,
            )
            started = True
            yield dict(
                host=str(sockets),
                user="postgres",
                dbname="postgres",
                passfile="/dev/null",
                connect_timeout=3,
            )
        finally:
            if started or (data / "postmaster.pid").exists():
                subprocess.run(
                    [
                        str(bin_dir / "pg_ctl"),
                        "-D",
                        str(data),
                        "-m",
                        "fast",
                        "-w",
                        "stop",
                    ],
                    check=True,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )


@pytest.fixture
def pg_database(pg_cluster):
    from uuid import uuid4
    from psycopg import sql

    name = "ideco_test_" + uuid4().hex
    with psycopg.connect(**pg_cluster, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    admin = make_conninfo(**(pg_cluster | {"dbname": name}))
    app = make_conninfo(**(pg_cluster | {"dbname": name, "user": "ideco_app"}))
    try:
        yield admin, app
    finally:
        with psycopg.connect(**pg_cluster, autocommit=True) as conn:
            conn.execute(
                sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name))
            )


@pytest.fixture
def system(pg_database):
    from uuid import UUID
    from db.migrate import apply_migrations, bootstrap_roles
    from db.postgres import Database
    from db.repositories import PostgresPrincipalDirectory

    admin, app = pg_database
    with psycopg.connect(admin, autocommit=True) as conn:
        bootstrap_roles(conn)
        apply_migrations(conn)
        for org, kind in [(1, "ideco"), (2, "partner"), (3, "partner")]:
            conn.execute(
                "INSERT INTO ideco.organizations(id,kind) VALUES (%s,%s)",
                (UUID(int=org), kind),
            )
        for user, org, roles in [
            (10, 1, ["user"]),
            (12, 1, ["user", "admin"]),
            (20, 2, ["partner"]),
            (21, 2, ["partner"]),
            (30, 3, ["partner"]),
        ]:
            conn.execute("INSERT INTO ideco.users(id) VALUES (%s)", (UUID(int=user),))
            conn.execute(
                "INSERT INTO ideco.memberships(user_id,organization_id,roles) VALUES (%s,%s,%s)",
                (UUID(int=user), UUID(int=org), roles),
            )
    app_db = Database(app)
    actors = {
        u: PostgresPrincipalDirectory(app_db, UUID(int=o)).get_principal(UUID(int=u))
        for u, o in [(10, 1), (12, 1), (20, 2), (21, 2), (30, 3)]
    }
    core = Database(make_conninfo(app, user="ideco_core"), role="ideco_core")
    return admin, core, app_db, actors
