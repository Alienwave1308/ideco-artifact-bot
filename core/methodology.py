"""Human-governed proposals. Nothing here automatically changes a running agent."""

from hashlib import sha256
from typing import Literal
from uuid import UUID, uuid4
from pydantic import Field
from core.contracts import Contract, Role, OrganizationKind
from core.coordination import transaction, require_actor, event
from core.errors import AccessDenied
from core.jobs.runtime import JobConflict


class Proposal(Contract):
    stage: Literal["generate", "cobrand", "fact", "review", "revise"]
    version: str = Field(min_length=1, max_length=64)
    instructions: str = Field(min_length=1, max_length=20000)
    parent_id: UUID | None = None


class Methodology:
    def __init__(self, space):
        self.space = space

    @staticmethod
    def authorize(conn, actor, *, approve=False):
        require_actor(conn, actor)
        if (
            actor.organization_kind is not OrganizationKind.IDECO
            or approve
            and Role.METHODOLOGY_OWNER not in actor.roles
        ):
            raise AccessDenied()

    def propose(self, actor, proposal):
        if not isinstance(proposal, Proposal):
            raise ValueError("Validated proposal required")
        ident = uuid4()
        digest = sha256(proposal.instructions.encode()).hexdigest()
        with transaction(self.space.core) as conn:
            self.authorize(conn, actor)
            if (
                proposal.parent_id
                and not conn.execute(
                    "SELECT 1 FROM ideco.methodology_versions WHERE id=%s AND organization_id=%s AND stage=%s",
                    (proposal.parent_id, actor.organization_id, proposal.stage),
                ).fetchone()
            ):
                raise AccessDenied()
            conn.execute(
                "INSERT INTO ideco.methodology_versions(id,parent_id,stage,version,instructions,content_hash,proposer_id,organization_id) VALUES(%s,%s,%s,%s,%s,%s,%s,%s)",
                (
                    ident,
                    proposal.parent_id,
                    proposal.stage,
                    proposal.version,
                    proposal.instructions,
                    digest,
                    actor.user_id,
                    actor.organization_id,
                ),
            )
            event(
                conn,
                ident,
                "methodology_proposed",
                f"proposal:{ident}",
                {"content_hash": digest},
            )
        return {"id": str(ident), "content_hash": digest}

    def list(self, actor):
        with transaction(self.space.core) as conn:
            self.authorize(conn, actor)
            rows = conn.execute(
                "SELECT v.id,v.stage,v.version,v.content_hash,v.approved_at,(h.version_id=v.id) AS active FROM ideco.methodology_versions v LEFT JOIN ideco.methodology_heads h ON h.organization_id=v.organization_id AND h.stage=v.stage WHERE v.organization_id=%s AND (v.proposer_id=%s OR %s) ORDER BY v.id LIMIT 100",
                (
                    actor.organization_id,
                    actor.user_id,
                    Role.METHODOLOGY_OWNER in actor.roles,
                ),
            ).fetchall()
            return [
                {
                    k: str(v) if k in {"id", "approved_at"} and v is not None else v
                    for k, v in row.items()
                }
                for row in rows
            ]

    def get(self, actor, ident):
        with transaction(self.space.core) as conn:
            self.authorize(conn, actor)
            row = conn.execute(
                "SELECT * FROM ideco.methodology_versions WHERE id=%s AND organization_id=%s",
                (ident, actor.organization_id),
            ).fetchone()
            if (
                row is None
                or actor.user_id != row["proposer_id"]
                and Role.METHODOLOGY_OWNER not in actor.roles
            ):
                raise AccessDenied()
            return {
                k: (
                    str(v)
                    if isinstance(v, UUID) or k == "approved_at" and v is not None
                    else v
                )
                for k, v in row.items()
            }

    def approve(self, actor, ident, expected_hash, approval_ref, evaluation_ref):
        if not all(
            isinstance(s, str) and 1 <= len(s.strip()) <= 1000
            for s in [approval_ref, evaluation_ref]
        ):
            raise ValueError("Owner and evaluation references required")
        with transaction(self.space.core) as conn:
            self.authorize(conn, actor, approve=True)
            row = conn.execute(
                "SELECT * FROM ideco.methodology_versions WHERE id=%s AND organization_id=%s FOR UPDATE",
                (ident, actor.organization_id),
            ).fetchone()
            if row is None or row["proposer_id"] == actor.user_id:
                raise AccessDenied()
            if (
                row["approved_at"] is not None
                or row["content_hash"] != expected_hash
                or sha256(row["instructions"].encode()).hexdigest() != expected_hash
            ):
                raise JobConflict("Stale or approved proposal")
            conn.execute(
                "UPDATE ideco.methodology_versions SET approval_ref=%s,evaluation_ref=%s,approver_id=%s,approved_at=clock_timestamp() WHERE id=%s",
                (approval_ref, evaluation_ref, actor.user_id, ident),
            )
            event(
                conn,
                ident,
                "methodology_approved",
                f"approve:{ident}",
                {"content_hash": expected_hash, "approver": str(actor.user_id)},
            )

    def activate(self, actor, ident, expected_current, reference):
        if not isinstance(reference, str) or not 1 <= len(reference.strip()) <= 1000:
            raise ValueError("Activation/rollback reason required")
        with transaction(self.space.core) as conn:
            self.authorize(conn, actor, approve=True)
            row = conn.execute(
                "SELECT * FROM ideco.methodology_versions WHERE id=%s AND organization_id=%s AND approved_at IS NOT NULL",
                (ident, actor.organization_id),
            ).fetchone()
            if row is None:
                raise AccessDenied()
            conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
                (f'methodology:{actor.organization_id}:{row["stage"]}',),
            )
            old = conn.execute(
                "SELECT version_id FROM ideco.methodology_heads WHERE organization_id=%s AND stage=%s FOR UPDATE",
                (actor.organization_id, row["stage"]),
            ).fetchone()
            if (old["version_id"] if old else None) != expected_current:
                raise JobConflict("Methodology head changed")
            conn.execute(
                "INSERT INTO ideco.methodology_heads(organization_id,stage,version_id) VALUES(%s,%s,%s) ON CONFLICT(organization_id,stage) DO UPDATE SET version_id=EXCLUDED.version_id",
                (actor.organization_id, row["stage"], ident),
            )
            event(
                conn,
                ident,
                "methodology_head_selected",
                f"activate:{uuid4()}",
                {
                    "previous": str(expected_current) if expected_current else None,
                    "reference": reference,
                },
            )
        return {"id": str(ident), "runtime_changed": False}
