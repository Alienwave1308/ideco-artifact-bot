"""Read-side runtime connections with transaction-local, server-owned scope."""

from contextlib import contextmanager
from uuid import UUID

import psycopg
from psycopg.pq import TransactionStatus
from psycopg.rows import dict_row

from core.contracts import Principal


class UnsafeDatabaseRole(RuntimeError):
    pass


def _validate_role(connection: psycopg.Connection) -> None:
    row = connection.execute("""SELECT current_user AS name, session_user AS login_name, rolsuper, rolbypassrls, rolcreatedb,
        rolcreaterole, rolreplication, pg_has_role(current_user,'ideco_owner','MEMBER') AS owns
        FROM pg_roles WHERE rolname=current_user""").fetchone()
    if (row["name"] != "ideco_app" or row["login_name"] != "ideco_app"
            or any(row[key] for key in row if key not in {"name", "login_name"})):
        raise UnsafeDatabaseRole("Runtime requires the restricted ideco_app role")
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
        raise UnsafeDatabaseRole("Runtime must not inherit privileged roles or own protected objects")
    guard = connection.execute("""SELECT count(*) AS n,bool_and(c.relrowsecurity AND c.relforcerowsecurity) AS guarded
        FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname='ideco' AND c.relkind='r' AND c.relname IN
        ('organizations','users','memberships','materials','source_versions','document_contents','reviews')""").fetchone()
    if guard["n"] != 7 or guard["guarded"] is not True:
        raise UnsafeDatabaseRole("Runtime requires enabled and forced RLS on all protected tables")


@contextmanager
def scoped_transaction(connection: psycopg.Connection, principal: Principal):
    if connection.info.transaction_status != TransactionStatus.IDLE:
        raise RuntimeError("Scope requires an idle connection and its own transaction")
    with connection.transaction():
        connection.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
        _validate_role(connection)
        _set_scope(connection, principal.user_id, principal.organization_id, principal.authz_version)
        yield connection


def _set_scope(connection, user_id: UUID, organization_id: UUID, authz_version: int | None) -> None:
    connection.execute("""SELECT set_config('ideco.user_id',%s,true),
        set_config('ideco.organization_id',%s,true),set_config('ideco.authz_version',%s,true)""",
        (str(user_id), str(organization_id), str(authz_version) if authz_version is not None else ""))


class Database:
    def __init__(self, dsn: str) -> None:
        self._dsn = dsn

    @contextmanager
    def connect(self):
        with psycopg.connect(self._dsn, autocommit=True, row_factory=dict_row) as connection:
            _validate_role(connection)
            yield connection

    @contextmanager
    def session(self, principal: Principal):
        with self.connect() as connection:
            with scoped_transaction(connection, principal):
                yield connection

    @contextmanager
    def identity_session(self, user_id: UUID, organization_id: UUID):
        """Resolve current membership after identity verification, without granting content access."""
        with self.connect() as connection:
            with connection.transaction():
                connection.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
                _set_scope(connection, user_id, organization_id, None)
                yield connection
