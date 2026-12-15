"""Aggregate operational data only: never prompts, documents or credentials."""

from core.coordination import transaction, require_actor


class Operations:
    def __init__(self, space):
        self.space = space

    def heartbeat(self, worker_id):
        with transaction(self.space.core) as conn:
            conn.execute(
                "INSERT INTO ideco.worker_heartbeats(worker_id) VALUES(%s) ON CONFLICT(worker_id) DO UPDATE SET last_seen=clock_timestamp()",
                (worker_id,),
            )

    def ready(self, *, worker_required=False):
        with transaction(self.space.core) as conn:
            conn.execute("SELECT 1")
            if (
                worker_required
                and not conn.execute(
                    "SELECT 1 FROM ideco.worker_heartbeats WHERE last_seen>clock_timestamp()-interval '120 seconds' LIMIT 1"
                ).fetchone()
            ):
                return False
            return True

    def snapshot(self, actor):
        with transaction(self.space.core) as conn:
            require_actor(conn, actor, admin=True)
            statuses = {
                r["status"]: r["n"]
                for r in conn.execute(
                    "SELECT status,count(*) AS n FROM ideco.jobs GROUP BY status"
                ).fetchall()
            }
            count = lambda query: conn.execute(query).fetchone()["n"]
            return {
                "jobs": statuses,
                "expired_leases": count(
                    "SELECT count(*) AS n FROM ideco.job_steps WHERE status='running' AND lease_until<clock_timestamp()"
                ),
                "uncertain_calls": count(
                    "SELECT count(*) AS n FROM ideco.budget_reservations WHERE status='pending_reconciliation'"
                ),
                "budget_thresholds": count(
                    "SELECT count(*) AS n FROM ideco.budget_accounts a JOIN ideco.budget_periods p ON p.id=a.period_id WHERE p.starts_at<=clock_timestamp() AND p.ends_at>clock_timestamp() AND a.limit_usd>0 AND a.spent_usd+a.reserved_usd>=a.limit_usd*0.8"
                ),
                "fresh_workers": count(
                    "SELECT count(*) AS n FROM ideco.worker_heartbeats WHERE last_seen>clock_timestamp()-interval '120 seconds'"
                ),
                "expired_uploads_pending_retention": count(
                    "SELECT count(*) AS n FROM ideco.user_uploads WHERE expires_at<=clock_timestamp() AND data IS NOT NULL"
                ),
            }

    def retention(self, actor, *, apply=False):
        with transaction(self.space.core) as conn:
            require_actor(conn, actor, admin=True)
            rows = conn.execute(
                "SELECT id FROM ideco.user_uploads WHERE expires_at<=clock_timestamp() AND data IS NOT NULL FOR UPDATE"
            ).fetchall()
            if apply:
                conn.execute(
                    "UPDATE ideco.user_uploads SET data=NULL,extracted_text=NULL,state='expired' WHERE expires_at<=clock_timestamp() AND data IS NOT NULL"
                )
            return {"expired": len(rows), "applied": apply}
