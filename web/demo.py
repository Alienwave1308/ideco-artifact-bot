"""Explicit loopback demo: private local PostgreSQL, synthetic identities and pricing.

Run: .venv/bin/python -m web.demo
Never reads existing DSNs, API tokens, bot configuration or libpq defaults.
"""

from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal
from hashlib import sha256
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from uuid import UUID, uuid5, NAMESPACE_URL
import psycopg
from psycopg.conninfo import make_conninfo
from core.billing.contracts import RateCard
from core.billing.ledger import Billing
from db.migrate import bootstrap_roles, apply_migrations
from db.postgres import Database
from db.repositories import PostgresPrincipalDirectory
from web.config import WebConfig, DemoIdentity
from web.service import Workspace

IDENTITIES = (
    DemoIdentity("employee", "Сотрудник Ideco", UUID(int=10), UUID(int=1)),
    DemoIdentity("partner-a", "Партнёр · Альфа", UUID(int=20), UUID(int=2)),
    DemoIdentity("partner-b", "Партнёр · Бета", UUID(int=30), UUID(int=3)),
    DemoIdentity("admin", "Администратор", UUID(int=12), UUID(int=1)),
)
RATE_ID = uuid5(NAMESPACE_URL, "ideco-isolated-demo-tariff-v1")


@contextmanager
def cluster(root):
    root = Path(root)
    if root.is_symlink():
        raise ValueError("Demo directory must not be a symlink")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    marker = root / ".ideco-demo-v1"
    if any(root.iterdir()) and (
        not marker.is_file() or marker.read_text() != "isolated-local-demo-v1"
    ):
        raise ValueError("Refusing to use a directory not owned by the demo")
    marker.write_text("isolated-local-demo-v1")
    root.chmod(0o700)
    candidates = [
        os.environ.get("IDECO_PG_BIN", ""),
        "/opt/homebrew/opt/postgresql@17/bin",
    ]
    executable = shutil.which("initdb")
    if executable:
        candidates.append(str(Path(executable).parent))
    candidates.extend(str(p) for p in Path("/usr/lib/postgresql").glob("*/bin"))
    bin_dir = next(
        (Path(p) for p in candidates if p and (Path(p) / "initdb").is_file()), None
    )
    if bin_dir is None:
        raise RuntimeError("Install PostgreSQL server tools or set IDECO_PG_BIN")
    env = {k: v for k, v in os.environ.items() if not k.startswith("PG")}
    env.update(LC_ALL="C", LANG="C")
    data = root / "postgres"
    if data.is_symlink():
        raise ValueError("Invalid demo data directory")
    if (data / "postmaster.pid").exists():
        raise RuntimeError(
            "The demo PostgreSQL is already running; stop the previous demo first"
        )
    if not (data / "PG_VERSION").exists():
        share = bin_dir.resolve().parent / "share" / "postgresql"
        share_args = ["-L", str(share)] if (share / "postgres.bki").is_file() else []
        subprocess.run(
            [
                str(bin_dir / "initdb"),
                "-D",
                str(data),
                "-U",
                "ideco_demo_admin",
                "--auth-local=trust",
                "--auth-host=scram-sha-256",
                "--encoding=UTF8",
                "--no-locale",
                *share_args,
            ],
            check=True,
            capture_output=True,
            env=env,
            timeout=60,
        )
    with tempfile.TemporaryDirectory(
        prefix="ideco-web-",
        dir="/private/tmp" if Path("/private/tmp").exists() else "/tmp",
    ) as tmp:
        Path(tmp).chmod(0o700)
        started = False
        try:
            subprocess.run(
                [
                    str(bin_dir / "pg_ctl"),
                    "-D",
                    str(data),
                    "-l",
                    str(root / "postgres.log"),
                    "-o",
                    f"-c listen_addresses='' -c unix_socket_directories='{tmp}' -c unix_socket_permissions=0700",
                    "-w",
                    "start",
                ],
                check=True,
                capture_output=True,
                env=env,
                timeout=60,
            )
            started = True
            passfile = root / "empty.pgpass"
            if passfile.is_symlink() or (passfile.exists() and passfile.stat().st_size):
                raise ValueError("Demo passfile must be an empty private file")
            passfile.touch(mode=0o600, exist_ok=True)
            passfile.chmod(0o600)
            params = {
                "host": tmp,
                "hostaddr": "",
                "port": 5432,
                "user": "ideco_demo_admin",
                "dbname": "postgres",
                "passfile": str(passfile),
                "connect_timeout": 3,
            }
            # Connection strings enumerate all routing fields; no implicit libpq network defaults.
            with psycopg.connect(**params, autocommit=True) as conn:
                if not conn.execute(
                    "SELECT 1 FROM pg_database WHERE datname='ideco_demo_local'"
                ).fetchone():
                    conn.execute("CREATE DATABASE ideco_demo_local")
            params["dbname"] = "ideco_demo_local"
            with psycopg.connect(**params, autocommit=True) as conn:
                bootstrap_roles(conn)
                apply_migrations(conn)
                seed(conn)
            core = Database(
                make_conninfo(**(params | {"user": "ideco_core"})), role="ideco_core"
            )
            app = Database(make_conninfo(**(params | {"user": "ideco_app"})))
            configure_budget(core, app)
            yield Workspace(core, app)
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
                    env=env,
                    timeout=30,
                )


def seed(conn):
    with conn.transaction():
        for org, kind in [(1, "ideco"), (2, "partner"), (3, "partner")]:
            conn.execute(
                "INSERT INTO ideco.organizations(id,kind) VALUES (%s,%s) ON CONFLICT DO NOTHING",
                (UUID(int=org), kind),
            )
        for profile in IDENTITIES:
            roles = (
                ["partner"]
                if profile.organization_id.int != 1
                else (["user", "admin"] if profile.key == "admin" else ["user"])
            )
            conn.execute(
                "INSERT INTO ideco.users(id) VALUES (%s) ON CONFLICT DO NOTHING",
                (profile.user_id,),
            )
            conn.execute(
                "INSERT INTO ideco.memberships(user_id,organization_id,roles) VALUES (%s,%s,%s) ON CONFLICT DO NOTHING",
                (profile.user_id, profile.organization_id, roles),
            )
        for ident, org, owner, visibility, title in [
            (100, 1, 10, "approved_external", "Обзор продукта · учебный источник"),
            (101, 1, 10, "internal_ideco", "Внутренний план · учебный источник"),
            (
                102,
                2,
                20,
                "private_organization",
                "Бриф партнёра Альфа · учебный источник",
            ),
            (
                103,
                3,
                30,
                "private_organization",
                "Бриф партнёра Бета · учебный источник",
            ),
        ]:
            if conn.execute(
                "SELECT 1 FROM ideco.materials WHERE id=%s", (UUID(int=ident),)
            ).fetchone():
                continue
            content = "Синтетический документ для демонстрации доступа. Реальных продуктовых утверждений не содержит."
            conn.execute(
                """INSERT INTO ideco.materials(id,organization_id,organization_kind,owner_id,visibility,status,kind,current_version)
                VALUES (%s,%s,%s,%s,%s,'approved','source',1)""",
                (
                    UUID(int=ident),
                    UUID(int=org),
                    "ideco" if org == 1 else "partner",
                    UUID(int=owner),
                    visibility,
                ),
            )
            conn.execute(
                "INSERT INTO ideco.source_versions(material_id,version,title,content_sha256) VALUES (%s,1,%s,%s)",
                (UUID(int=ident), title, sha256(content.encode()).hexdigest()),
            )
            conn.execute(
                "INSERT INTO ideco.document_contents(material_id,version,content) VALUES (%s,1,%s)",
                (UUID(int=ident), content),
            )


def configure_budget(core, app):
    ledger = Billing(core)
    admin = PostgresPrincipalDirectory(app, UUID(int=1)).get_principal(UUID(int=12))
    month = datetime.now(timezone.utc).date().replace(day=1)
    from core.coordination import transaction

    with transaction(core) as conn:
        period = conn.execute(
            "SELECT id FROM ideco.budget_periods WHERE month=%s AND timezone=%s",
            (month, "UTC"),
        ).fetchone()
    if period is None:
        period_id = ledger.create_period(
            admin,
            month,
            "UTC",
            parallel_global=10,
            parallel_user=2,
            parallel_organization=4,
        )
        for kind, key, amount in [
            ("global", "global", "100"),
            ("category", "ideco", "40"),
            ("category", "partner", "40"),
            ("category", "reserve", "20"),
            ("organization", str(UUID(int=2)), "20"),
            ("organization", str(UUID(int=3)), "20"),
        ]:
            ledger.set_limit(admin, period_id, kind, key, Decimal(amount))
        for profile in IDENTITIES:
            ledger.set_limit(
                admin,
                period_id,
                "user",
                f"{profile.organization_id}:{profile.user_id}",
                Decimal("10"),
            )
    ledger.register_rate(
        admin,
        RateCard(
            id=RATE_ID,
            provider="synthetic",
            model="demo-text-v1",
            input_usd=Decimal("0.000001"),
            output_usd=Decimal("0.000002"),
            cache_read_usd=Decimal("0.0000001"),
            cache_write_usd=Decimal("0.000001"),
        ),
    )


def main():
    # This dedicated CLI process must not inherit routing/SQL options from another project.
    for key in list(os.environ):
        if key.startswith("PG"):
            os.environ.pop(key)
    import uvicorn
    from web.app import create_app

    # Runtime state stays outside the public Git checkout, and persists across launches.
    root = Path(__file__).resolve().parents[2] / ".local-web"
    try:
        with cluster(root) as space:
            from core.pipeline.engine import PipelineConfig

            template = (
                Path(__file__).resolve().parents[2]
                / "brand/ideco-brand-style/assets/Ideco-blank-pisma.docx"
            )
            app = create_app(
                WebConfig(
                    allow_demo=True,
                    identities=IDENTITIES,
                    worker_enabled=True,
                    pipeline_enabled=True,
                    rate_id=RATE_ID,
                ),
                space,
                pipeline_config=PipelineConfig(
                    letter_template=template if template.is_file() else None
                ),
            )
            print("Ideco local demonstrator: http://127.0.0.1:8765", flush=True)
            uvicorn.run(
                app,
                host="127.0.0.1",
                port=8765,
                proxy_headers=False,
                access_log=False,
                log_level="warning",
            )
    except (subprocess.SubprocessError, psycopg.Error):
        raise SystemExit(
            "Local demo startup failed; no external database or provider was contacted."
        ) from None


if __name__ == "__main__":
    main()
