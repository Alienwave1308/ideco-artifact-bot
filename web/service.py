from uuid import UUID
from psycopg.types.json import Jsonb
from fastapi import HTTPException
from core.auth.policies import AuthorizationService
from core.coordination import transaction, require_actor
from core.errors import AccessDenied
from core.jobs.service import JobQueue
from core.jobs.runtime import lock_lease
from core.knowledge.service import ScopedKnowledgeService
from db.repositories import PostgresKnowledgeRepository, PostgresPrincipalDirectory


class Workspace:
    def __init__(self, core, app):
        self.core, self.app = core, app
        self.queue = JobQueue(core, source_authorizer=self.authorize_sources)

    def assert_demo_database(self):
        with transaction(self.core) as conn:
            name = conn.execute("SELECT current_database() AS name").fetchone()["name"]
            if not name.startswith(("ideco_demo_", "ideco_test_")):
                raise ValueError(
                    "Demo requires an isolated, explicitly named demo database"
                )

    def knowledge(self, actor):
        return ScopedKnowledgeService(
            PostgresKnowledgeRepository(self.app, actor),
            AuthorizationService(
                PostgresPrincipalDirectory(self.app, actor.organization_id)
            ),
        )

    def authorize_sources(self, actor, source_ids):
        return self.knowledge(actor).get_many(actor, source_ids)

    def sources(self, actor):
        return [
            {"id": str(s.resource.id), "title": s.title, "version": s.resource.version}
            for s in self.knowledge(actor).search(actor, "")
        ][:100]

    def jobs(self, actor):
        with self.app.session(actor) as conn:
            ids = conn.execute(
                "SELECT id FROM ideco.jobs ORDER BY created_at DESC,id DESC LIMIT 50"
            ).fetchall()
        return [self.queue.get(actor, r["id"]).model_dump(mode="json") for r in ids]

    def budget(self, actor, *, admin=False):
        with transaction(self.core) as conn:
            require_actor(conn, actor, admin=admin)
            if admin:
                rows = conn.execute(
                    """SELECT a.*,p.month,p.timezone FROM ideco.budget_accounts a
                    JOIN ideco.budget_periods p ON p.id=a.period_id WHERE p.starts_at<=clock_timestamp() AND p.ends_at>clock_timestamp()
                    ORDER BY a.kind,a.account_key LIMIT 200"""
                ).fetchall()
            else:
                rows = conn.execute(
                    """SELECT a.*,p.month,p.timezone FROM ideco.budget_accounts a
                    JOIN ideco.budget_periods p ON p.id=a.period_id WHERE p.starts_at<=clock_timestamp() AND p.ends_at>clock_timestamp()
                    AND ((a.kind='user' AND a.account_key=%s) OR (a.kind='organization' AND a.account_key=%s))
                    ORDER BY a.kind""",
                    (
                        f"{actor.organization_id}:{actor.user_id}",
                        str(actor.organization_id),
                    ),
                ).fetchall()
            return {
                "accounts": [
                    {
                        "id": str(r["id"]),
                        "period_id": str(r["period_id"]),
                        "kind": r["kind"],
                        "key": r["account_key"],
                        "limit_usd": str(r["limit_usd"]),
                        "spent_usd": str(r["spent_usd"]),
                        "reserved_usd": str(r["reserved_usd"]),
                        "remaining_usd": str(
                            r["limit_usd"] - r["spent_usd"] - r["reserved_usd"]
                        ),
                        "month": r["month"].isoformat(),
                        "timezone": r["timezone"],
                    }
                    for r in rows
                ]
            }

    def save_result(self, lease, text, snapshot):
        with transaction(self.core) as conn:
            lock_lease(conn, lease)
            conn.execute(
                "INSERT INTO ideco.demo_results(job_id,step_id,text,source_snapshot) VALUES (%s,%s,%s,%s) ON CONFLICT(job_id) DO NOTHING",
                (lease.job_id, lease.step_id, text, Jsonb(snapshot)),
            )

    def result(self, actor, job_id):
        job = self.queue.get(actor, job_id)
        if job.status.value != "succeeded":
            raise HTTPException(409, "Результат ещё не готов.")
        with transaction(self.core) as conn:
            require_actor(conn, actor)
            row = conn.execute(
                "SELECT text,source_snapshot FROM ideco.demo_results WHERE job_id=%s",
                (job_id,),
            ).fetchone()
        if not row:
            raise HTTPException(404, "Результат недоступен.")
        docs = self.authorize_sources(actor, job.request.source_ids)
        snapshot = [
            {
                "id": str(d.resource.id),
                "version": d.resource.version,
                "hash": d.content_sha256,
            }
            for d in docs
        ]
        if snapshot != row["source_snapshot"]:
            raise AccessDenied("source_version_changed")
        # Recheck ownership and membership at release, after source I/O.
        self.queue.get(actor, job_id)
        return {"is_demo": True, "text": row["text"], "approval": "not_reviewed"}

    def admin(self, actor):
        budget = self.budget(actor, admin=True)
        with transaction(self.core) as conn:
            require_actor(conn, actor, admin=True)
            calls = conn.execute(
                """SELECT r.id,r.job_id,r.status,r.amount_usd,r.error_code FROM ideco.budget_reservations r
                JOIN ideco.jobs j ON j.id=r.job_id WHERE r.status='pending_reconciliation' OR j.status='needs_reconciliation'
                ORDER BY r.created_at LIMIT 100"""
            ).fetchall()
            rates = conn.execute(
                "SELECT rates FROM ideco.rate_cards ORDER BY created_at DESC LIMIT 30"
            ).fetchall()
        return budget | {
            "calls": [
                dict(r)
                | {
                    "id": str(r["id"]),
                    "job_id": str(r["job_id"]),
                    "amount_usd": str(r["amount_usd"]),
                }
                for r in calls
            ],
            "rates": [r["rates"] for r in rates],
        }
