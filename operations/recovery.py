"""Backup/restore rehearsal restricted to disposable or explicitly named staging DBs."""

from datetime import datetime, timezone
from pathlib import Path
import subprocess, os
import psycopg
from operations.legacy_migration import digest_file


def allowed(params):
    if not params.get("dbname", "").startswith(
        ("ideco_test_", "ideco_staging_", "ideco_demo_")
    ):
        raise ValueError("Only isolated staging databases allowed")
    if params.get("host", "").startswith("/") is False:
        raise ValueError("Rehearsal requires an explicit local Unix socket")


def run(tool, params, args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("PG")}
    # Pass no passwords through argv. Trusted test/staging Unix socket only.
    env.update(
        PGHOST=params["host"],
        PGDATABASE=params["dbname"],
        PGUSER=params["user"],
        PGPASSFILE="/dev/null",
        PGCONNECT_TIMEOUT="3",
        PGPORT=params.get("port", "5432"),
    )
    result = subprocess.run(
        [str(tool), *args],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=60,
    )
    if result.returncode:
        raise RuntimeError(
            "Recovery tool failed; inspect approved private operator logs"
        )


def dump(params, destination, pg_bin):
    allowed(params)
    path = Path(destination)
    if path.exists():
        raise ValueError("Backup destination must be new")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch(mode=0o600, exist_ok=False)
    try:
        run(Path(pg_bin) / "pg_dump", params, ["--format=custom", "--file", str(path)])
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return {
        "sha256": digest_file(path),
        "bytes": path.stat().st_size,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "source_database": params["dbname"],
    }


def restore(params, source, manifest, pg_bin):
    allowed(params)
    if (
        digest_file(source) != manifest["sha256"]
        or Path(source).stat().st_size != manifest["bytes"]
    ):
        raise ValueError("Backup integrity mismatch")
    with psycopg.connect(**params) as conn:
        if conn.execute(
            "SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname NOT IN ('pg_catalog','information_schema') AND n.nspname NOT LIKE 'pg_toast%' LIMIT 1"
        ).fetchone():
            raise ValueError("Restore target must be empty")
    run(
        Path(pg_bin) / "pg_restore",
        params,
        ["--exit-on-error", "--dbname", params["dbname"], str(source)],
    )
    with psycopg.connect(**params) as conn:
        versions = conn.execute(
            "SELECT version FROM ideco.schema_migrations ORDER BY version"
        ).fetchall()
        counts = {
            t: conn.execute("SELECT count(*) FROM ideco." + t).fetchone()[0]
            for t in [
                "materials",
                "source_versions",
                "document_contents",
                "jobs",
                "pipeline_versions",
                "user_uploads",
                "user_feedback",
                "user_preferences",
            ]
        }
    return {
        "schema_versions": [r[0] for r in versions],
        "counts": counts,
        "backup_hash": manifest["sha256"],
    }
