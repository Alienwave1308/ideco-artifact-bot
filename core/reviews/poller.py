"""One bounded polling tick; no autostart, credentials or independent identity."""

from uuid import uuid4
from datetime import datetime, timezone

from core.coordination import transaction, current_principal
from core.errors import AccessDenied
from core.jobs.runtime import JobConflict, LeaseLost
from core.reviews.jira import ReviewInvalid


class ReviewPoller:
    def __init__(self, reviews, *, interval_seconds=60):
        if type(interval_seconds) is not int or not 1 <= interval_seconds <= 3600:
            raise ValueError("Bounded polling interval required")
        self.reviews, self.space = reviews, reviews.space
        self.interval = interval_seconds

    def claim(self):
        with transaction(self.space.core) as conn:
            row = conn.execute(
                """SELECT r.*,j.user_id,j.organization_id FROM ideco.jira_review_tasks r
                JOIN ideco.jobs j ON j.id=r.job_id
                WHERE r.state IN ('pending','needs_input','needs_revision','approved')
                AND r.next_poll_at<=clock_timestamp()
                AND (r.poll_token IS NULL OR r.poll_until<=clock_timestamp())
                ORDER BY r.next_poll_at,r.id FOR UPDATE OF r SKIP LOCKED LIMIT 1"""
            ).fetchone()
            if row is None:
                return None
            token = uuid4()
            conn.execute(
                "UPDATE ideco.jira_review_tasks SET poll_token=%s,poll_until=clock_timestamp()+interval '60 seconds' WHERE id=%s",
                (token, row["id"]),
            )
            return row, token, current_principal(conn, row["user_id"], row["organization_id"])

    def finish(self, review_id, token, *, failed=False, cancelled=False):
        with transaction(self.space.core) as conn:
            row = conn.execute(
                "SELECT * FROM ideco.jira_review_tasks WHERE id=%s AND poll_token=%s FOR UPDATE",
                (review_id, token),
            ).fetchone()
            if row is None or row["poll_until"] <= datetime.now(timezone.utc):
                return False
            failures = min(row["poll_failures"]+1, 10) if failed or row["transport_error"] else 0
            delay = min(self.interval * 2**failures, 3600)
            conn.execute(
                """UPDATE ideco.jira_review_tasks SET poll_failures=%s,poll_token=NULL,poll_until=NULL,
                next_poll_at=clock_timestamp()+make_interval(secs=>%s),
                state=CASE WHEN %s THEN 'cancelled' ELSE state END WHERE id=%s""",
                (failures, delay, cancelled, review_id),
            )
            return True

    def run_once(self):
        claim = self.claim()
        if claim is None:
            return False
        row, token, actor = claim
        failed, cancelled = False, False
        try:
            if actor is None:
                cancelled = True
            else:
                self.reviews.poll(actor, row["id"], _poll_token=token)
        except (AccessDenied, ReviewInvalid):
            cancelled = True
        except (OSError, TimeoutError, JobConflict, LeaseLost):
            failed = True
        finally:
            self.finish(row["id"], token, failed=failed, cancelled=cancelled)
        return True
