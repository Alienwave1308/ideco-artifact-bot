"""Read-side runtime connections with transaction-local, server-owned scope."""

from contextlib import contextmanager
from uuid import UUID

import psycopg
from psycopg.pq import TransactionStatus
from psycopg.rows import dict_row

from core.contracts import Principal


class UnsafeDatabaseRole(RuntimeError):
    pass


def _validate_role(connection: psycopg.Connection, role: str = "ideco_app") -> None:
    row = connection.execute(
        """SELECT current_user AS name, session_user AS login_name, rolsuper, rolbypassrls, rolcreatedb,
        rolcreaterole, rolreplication, pg_has_role(current_user,'ideco_owner','MEMBER') AS owns
        FROM pg_roles WHERE rolname=current_user"""
    ).fetchone()
    if (
        role not in {"ideco_app", "ideco_core"}
        or row["name"] != role
        or row["login_name"] != role
        or any(row[key] for key in row if key not in {"name", "login_name"})
    ):
        raise UnsafeDatabaseRole("Runtime requires the configured restricted login")
    if connection.execute(
        "SELECT pg_has_role(current_user,%s,'MEMBER') AS v",
        ("ideco_core" if role == "ideco_app" else "ideco_app",),
    ).fetchone()["v"]:
        raise UnsafeDatabaseRole(
            "Application and coordinator roles must remain separate"
        )
    privileged = connection.execute("""SELECT EXISTS(
        SELECT FROM pg_roles r WHERE (r.rolsuper OR r.rolbypassrls OR r.rolcreatedb OR r.rolcreaterole OR r.rolreplication)
            AND pg_has_role(current_user,r.oid,'MEMBER')
        ) OR EXISTS(
        SELECT FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='ideco'
            AND pg_has_role(current_user,c.relowner,'MEMBER')
        ) OR EXISTS(
        SELECT FROM pg_namespace n WHERE n.nspname='ideco' AND pg_has_role(current_user,n.nspowner,'MEMBER')
        ) AS privileged""").fetchone()["privileged"]
    if privileged:
        raise UnsafeDatabaseRole(
            "Runtime must not inherit privileged roles or own protected objects"
        )
    guard = connection.execute(
        """SELECT count(*) AS n,bool_and(c.relrowsecurity AND c.relforcerowsecurity) AS guarded
        FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname='ideco' AND c.relkind='r' AND c.relname IN
        ('organizations','users','memberships','materials','source_versions','document_contents','reviews',
         'jobs','job_steps','budget_periods','budget_accounts','rate_cards','budget_reservations',
         'reservation_accounts','provider_usage','provider_outputs','outbox_events','web_sessions','demo_results',
         'pipeline_documents','pipeline_runs','pipeline_versions','pipeline_stages','pipeline_artifacts','user_uploads','user_preferences','user_feedback','legacy_imports','worker_heartbeats','channel_challenges','channel_links','channel_requests','methodology_versions','methodology_heads','outline_snapshots','jira_review_tasks','jira_review_events','jira_corrections','expert_knowledge','access_audit','notification_deliveries')"""
    ).fetchone()
    if guard["n"] != 41 or guard["guarded"] is not True:
        raise UnsafeDatabaseRole(
            "Runtime requires enabled and forced RLS on all protected tables"
        )


@contextmanager
def scoped_transaction(
    connection: psycopg.Connection, principal: Principal, *, role: str = "ideco_app"
):
    if connection.info.transaction_status != TransactionStatus.IDLE:
        raise RuntimeError("Scope requires an idle connection and its own transaction")
    with connection.transaction():
        connection.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
        _validate_role(connection, role)
        _set_scope(
            connection,
            principal.user_id,
            principal.organization_id,
            principal.authz_version,
        )
        yield connection


def _set_scope(
    connection, user_id: UUID, organization_id: UUID, authz_version: int | None
) -> None:
    connection.execute(
        """SELECT set_config('ideco.user_id',%s,true),
        set_config('ideco.organization_id',%s,true),set_config('ideco.authz_version',%s,true)""",
        (
            str(user_id),
            str(organization_id),
            str(authz_version) if authz_version is not None else "",
        ),
    )


class Database:
    def __init__(self, dsn: str, *, role: str = "ideco_app") -> None:
        if role not in {"ideco_app", "ideco_core"}:
            raise UnsafeDatabaseRole("Unknown runtime role")
        self._dsn = dsn
        self.role = role

    @contextmanager
    def connect(self):
        with psycopg.connect(
            self._dsn, autocommit=True, row_factory=dict_row
        ) as connection:
            _validate_role(connection, self.role)
            yield connection

    @contextmanager
    def session(self, principal: Principal):
        with self.connect() as connection:
            with scoped_transaction(connection, principal, role=self.role):
                yield connection

    @contextmanager
    def identity_session(self, user_id: UUID, organization_id: UUID):
        """Resolve current membership after identity verification, without granting content access."""
        with self.connect() as connection:
            with connection.transaction():
                connection.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
                _set_scope(connection, user_id, organization_id, None)
                yield connection
