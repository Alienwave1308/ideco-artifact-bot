"""Trusted-core transaction helpers. Never exposed as agent/database credentials."""

from contextlib import contextmanager
import json
from uuid import uuid4

from psycopg.types.json import Jsonb

from core.contracts import OrganizationKind, Principal, Role
from core.errors import AccessDenied


@contextmanager
def transaction(database):
    if database.role != "ideco_core":
        raise ValueError("Coordinator operations require ideco_core")
    with database.connect() as conn:
        with conn.transaction():
            conn.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
            conn.execute("SET LOCAL lock_timeout='10s'")
            conn.execute("SET LOCAL statement_timeout='30s'")
            yield conn


def current_principal(conn, user_id, organization_id):
    row = conn.execute(
        """SELECT m.user_id,m.organization_id,o.kind,m.roles,m.authz_version,
        (m.active AND u.active AND o.active) AS active FROM ideco.memberships m
        JOIN ideco.users u ON u.id=m.user_id JOIN ideco.organizations o ON o.id=m.organization_id
        WHERE m.user_id=%s AND m.organization_id=%s""",
        (user_id, organization_id),
    ).fetchone()
    if row is None:
        return None
    return Principal(
        user_id=row["user_id"],
        organization_id=row["organization_id"],
        organization_kind=OrganizationKind(row["kind"]),
        roles=frozenset(Role(r) for r in row["roles"]),
        authz_version=row["authz_version"],
        active=row["active"],
    )


def require_actor(conn, actor, *, admin=False):
    if not isinstance(actor, Principal) or not actor.active:
        raise AccessDenied()
    current = current_principal(conn, actor.user_id, actor.organization_id)
    if current != actor or not current.active:
        raise AccessDenied()
    needed = (
        Role.ADMIN
        if admin
        else (
            Role.PARTNER
            if current.organization_kind is OrganizationKind.PARTNER
            else Role.USER
        )
    )
    if needed not in current.roles or (
        admin and current.organization_kind is not OrganizationKind.IDECO
    ):
        raise AccessDenied()
    return current


def job_principal(conn, job):
    actor = current_principal(conn, job["user_id"], job["organization_id"])
    if actor is None or actor.authz_version != job["authz_version"]:
        raise AccessDenied()
    return require_actor(conn, actor)


def event(conn, aggregate_id, kind, key, payload=None):
    conn.execute(
        """INSERT INTO ideco.outbox_events(id,aggregate_id,kind,dedupe_key,payload)
        VALUES (%s,%s,%s,%s,%s) ON CONFLICT(dedupe_key) DO NOTHING""",
        (uuid4(), aggregate_id, kind, key, Jsonb(payload or {})),
    )


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
