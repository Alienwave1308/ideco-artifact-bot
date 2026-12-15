from contextlib import closing
import sqlite3
from uuid import uuid4, uuid5
from pathlib import Path
import psycopg, pytest
from psycopg import sql
from operations.legacy_migration import build_plan, apply_plan, digest_file
from core.operations import Operations
from core.errors import AccessDenied
from web.service import Workspace

pytestmark = pytest.mark.postgres


@pytest.fixture
def operator(system):
    from psycopg.rows import dict_row

    with psycopg.connect(system[0], autocommit=True, row_factory=dict_row) as conn:
        yield conn


@pytest.fixture
def legacy(tmp_path):
    root = tmp_path / "files"
    root.mkdir()
    (root / "Учебный.txt").write_text("Содержимое файла")
    path = tmp_path / "legacy.sqlite"
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript(
            "CREATE TABLE artifacts(id INTEGER,version INTEGER,title TEXT,content TEXT,file_path TEXT,active INTEGER); CREATE TABLE knowledge_docs(id INTEGER,title TEXT,content TEXT);"
        )
        db.execute(
            "INSERT INTO artifacts VALUES(1,2,?,?,?,1)",
            ("Русское имя", "Текст каталога", "Учебный.txt"),
        )
        db.execute(
            "INSERT INTO knowledge_docs VALUES(1,?,?)", ("Знание", "Учебный продукт")
        )
    return path, root


def test_read_only_plan_and_idempotent_unclassified_import(system, legacy, operator):
    admin, core, app, actors = system
    path, root = legacy
    before = digest_file(path)
    plan = build_plan(path, root, uuid4())
    assert digest_file(path) == before and plan.report()["entries"] == 2
    assert apply_plan(operator, actors[12], plan, plan.digest)["inserted"] == 2
    assert apply_plan(operator, actors[12], plan, plan.digest)["skipped"] == 2
    with psycopg.connect(admin) as db:
        rows = db.execute(
            "SELECT visibility,status,current_version FROM ideco.materials"
        ).fetchall()
        assert set(rows) == {("unclassified", "draft", 2), ("unclassified", "draft", 1)}
        assert db.execute(
            "SELECT file_hash FROM ideco.legacy_imports WHERE kind='artifact'"
        ).fetchone()[0] == digest_file(root / "Учебный.txt")
        assert (
            db.execute("SELECT count(*) FROM ideco.source_versions").fetchone()[0] == 2
        )
    assert Workspace(core, app).sources(actors[20]) == []
    with pytest.raises(ValueError):
        apply_plan(operator, actors[12], plan, "0" * 64)
    with pytest.raises(AccessDenied):
        apply_plan(operator, actors[20], plan, plan.digest)


def test_path_escape_blocks_entire_import_without_partial_rows(
    system, legacy, tmp_path, operator
):
    admin, core, _, actors = system
    path, root = legacy
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE artifacts SET file_path='../escape.txt'")
    plan = build_plan(path, root, uuid4())
    assert plan.report()["issues"]
    with pytest.raises(ValueError):
        apply_plan(operator, actors[12], plan, plan.digest)
    with psycopg.connect(admin) as db:
        assert db.execute("SELECT count(*) FROM ideco.materials").fetchone()[0] == 0


def test_operations_are_admin_only_and_retention_defaults_to_dry_run(system):
    _, core, app, actors = system
    ops = Operations(Workspace(core, app))
    assert not ops.ready(worker_required=True)
    ops.heartbeat(uuid4())
    assert ops.ready(worker_required=True)
    assert ops.snapshot(actors[12])["fresh_workers"] == 1
    with pytest.raises(AccessDenied):
        ops.snapshot(actors[20])
    assert ops.retention(actors[12]) == {"expired": 0, "applied": False}


def test_actual_backup_restore_rehearsal_into_empty_disposable_database(
    system, pg_cluster, legacy, tmp_path, operator
):
    from operations.recovery import dump, restore
    from psycopg.conninfo import conninfo_to_dict

    admin, core, _, actors = system
    path, files = legacy
    plan = build_plan(path, files, uuid4())
    apply_plan(operator, actors[12], plan, plan.digest)
    binaries = Path("/opt/homebrew/opt/postgresql@17/bin")
    if not binaries.is_dir():
        import shutil

        executable = shutil.which("pg_dump")
        binaries = (
            Path(executable).parent
            if executable
            else next(Path("/usr/lib/postgresql").glob("*/bin"))
        )
    source = conninfo_to_dict(admin)
    backup = tmp_path / "backup.dump"
    manifest = dump(source, backup, binaries)
    target = "ideco_test_restore_" + uuid4().hex
    params = pg_cluster | {"dbname": target}
    with psycopg.connect(**pg_cluster, autocommit=True) as db:
        db.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(target)))
    try:
        result = restore(params, backup, manifest, binaries)
        assert (
            result["counts"]["materials"] == 2 and len(result["schema_versions"]) == 8
        )
        with psycopg.connect(**params) as db:
            hashes = db.execute(
                "SELECT content_sha256 FROM ideco.source_versions ORDER BY content_sha256"
            ).fetchall()
        with psycopg.connect(admin) as db:
            assert (
                hashes
                == db.execute(
                    "SELECT content_sha256 FROM ideco.source_versions ORDER BY content_sha256"
                ).fetchall()
            )
        with pytest.raises(ValueError, match="empty"):
            restore(params, backup, manifest, binaries)
        with pytest.raises(ValueError, match="integrity"):
            restore(params, backup, manifest | {"sha256": "0" * 64}, binaries)
    finally:
        with psycopg.connect(**pg_cluster, autocommit=True) as db:
            db.execute(
                sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(target))
            )


def test_runtime_core_cannot_be_used_as_migration_operator(system, legacy):
    _, core, _, actors = system
    plan = build_plan(*legacy, uuid4())
    with pytest.raises(ValueError, match="operator connection"):
        apply_plan(core, actors[12], plan, plan.digest)


def test_expired_worker_and_lease_are_visible_without_private_payloads(system):
    from core.contracts import JobRequest, TaskKind

    admin, core, app, actors = system
    space = Workspace(core, app)
    ops = Operations(space)
    job = space.queue.create(
        actors[20],
        JobRequest(task_kind=TaskKind.GENERATE, brief="Private prompt must not appear"),
        "stuck-operation",
    )
    lease = space.queue.lease(uuid4(), seconds=10)
    ops.heartbeat(lease.worker_id)
    with psycopg.connect(admin, autocommit=True) as db:
        db.execute(
            "UPDATE ideco.worker_heartbeats SET last_seen=clock_timestamp()-interval '121 seconds'"
        )
        db.execute(
            "UPDATE ideco.job_steps SET lease_until=clock_timestamp()-interval '1 second' WHERE id=%s",
            (lease.step_id,),
        )
    snapshot = ops.snapshot(actors[12])
    assert snapshot["expired_leases"] == 1 and snapshot["fresh_workers"] == 0
    assert "Private prompt" not in str(snapshot)
    assert space.queue.recover_expired() == 1
    assert space.queue.get(actors[20], job.id).status.value == "queued"
