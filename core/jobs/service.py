from contextlib import nullcontext
from hashlib import sha256
import re
from uuid import uuid4
from psycopg.types.json import Jsonb

from core.contracts import JobRequest
from core.coordination import (
    canonical,
    event,
    job_principal,
    require_actor,
    transaction,
)
from core.errors import AccessDenied
from core.finance import has_open_calls, recover_calls
from core.jobs.contracts import Job, JobState, Lease, Step
from core.jobs.runtime import JobConflict, LeaseLost, lock_job, lock_lease


def _view(conn, job):
    rows = conn.execute(
        "SELECT id,step_key,status,attempts,result_ref,error_code FROM ideco.job_steps WHERE job_id=%s ORDER BY ordinal",
        (job["id"],),
    ).fetchall()
    return Job(
        id=job["id"],
        status=JobState(job["status"]),
        request=JobRequest.model_validate_json(canonical(job["request"])),
        cancel_requested=job["cancel_requested"],
        steps=tuple(Step(**(r | {"status": JobState(r["status"])})) for r in rows),
    )


def _lease_view(job, step, principal):
    return Lease(
        job_id=job["id"],
        step_id=step["id"],
        step_key=step["step_key"],
        worker_id=step["worker_id"],
        token=step["lease_token"],
        expires_at=step["lease_until"],
        principal=principal,
        request=JobRequest.model_validate_json(canonical(job["request"])),
    )


def _clear_step(conn, step_id, status, code=None):
    conn.execute(
        "UPDATE ideco.job_steps SET status=%s,error_code=%s,worker_id=NULL,lease_token=NULL,lease_until=NULL WHERE id=%s",
        (status, code, step_id),
    )


class JobQueue:
    def __init__(self, database, *, source_authorizer=None):
        if database.role != "ideco_core":
            raise ValueError("Job coordinator requires ideco_core")
        self.db, self.source_authorizer = database, source_authorizer

    def create(
        self,
        actor,
        request,
        idempotency_key,
        *,
        steps=("main",),
        max_attempts=3,
        max_api_calls=20,
        budget_category=None,
        _connection=None,
        _fingerprint_extra=None,
    ):
        if (
            not isinstance(request, JobRequest)
            or not 1 <= len(idempotency_key) <= 128
            or not steps
            or len(steps) > 20
            or len(set(steps)) != len(steps)
            or any(not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", s) for s in steps)
            or type(max_api_calls) is not int
            or not 1 <= max_api_calls <= 100
            or type(max_attempts) is not int
            or not 1 <= max_attempts <= 20
            or len(request.brief) > 32768
            or len(request.source_ids) > 32
        ):
            raise ValueError("Invalid execution limits or job configuration")
        if request.source_ids:
            if self.source_authorizer is None:
                raise AccessDenied()
            self.source_authorizer(actor, request.source_ids)
        category = budget_category or actor.organization_kind.value
        if category not in {"ideco", "partner", "reserve"}:
            raise ValueError("Invalid budget category")
        payload = request.model_dump(mode="json")
        identity = {
            "request": payload,
            "steps": steps,
            "max_attempts": max_attempts,
            "max_api_calls": max_api_calls,
            "budget_category": category,
        }
        if _fingerprint_extra is not None:
            identity["extension"] = _fingerprint_extra
        fingerprint = sha256(canonical(identity).encode()).hexdigest()
        with (
            transaction(self.db) if _connection is None else nullcontext(_connection)
        ) as conn:
            require_actor(conn, actor, admin=category != actor.organization_kind.value)
            job_id = uuid4()
            row = conn.execute(
                """INSERT INTO ideco.jobs(id,user_id,organization_id,authz_version,request,idempotency_key,request_hash,max_attempts,max_api_calls,budget_category)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(user_id,organization_id,idempotency_key) DO NOTHING RETURNING *""",
                (
                    job_id,
                    actor.user_id,
                    actor.organization_id,
                    actor.authz_version,
                    Jsonb(payload),
                    idempotency_key,
                    fingerprint,
                    max_attempts,
                    max_api_calls,
                    category,
                ),
            ).fetchone()
            if row is None:
                row = conn.execute(
                    "SELECT * FROM ideco.jobs WHERE user_id=%s AND organization_id=%s AND idempotency_key=%s",
                    (actor.user_id, actor.organization_id, idempotency_key),
                ).fetchone()
                if (
                    row["request_hash"] != fingerprint
                    or row["authz_version"] != actor.authz_version
                ):
                    raise JobConflict(
                        "Idempotency key already belongs to a different request"
                    )
            else:
                for ordinal, key in enumerate(steps, 1):
                    conn.execute(
                        "INSERT INTO ideco.job_steps(id,job_id,step_key,ordinal) VALUES (%s,%s,%s,%s)",
                        (uuid4(), job_id, key, ordinal),
                    )
                event(conn, job_id, "job_queued", f"created:{job_id}")
            return _view(conn, row)

    def get(self, actor, job_id):
        with transaction(self.db) as conn:
            require_actor(conn, actor)
            job = conn.execute(
                "SELECT * FROM ideco.jobs WHERE id=%s AND user_id=%s AND organization_id=%s AND authz_version=%s",
                (job_id, actor.user_id, actor.organization_id, actor.authz_version),
            ).fetchone()
            if job is None:
                raise AccessDenied()
            return _view(conn, job)

    def lease(self, worker_id, *, seconds=60):
        self._seconds(seconds)
        self.recover_expired()
        with transaction(self.db) as conn:
            for _ in range(100):
                job = conn.execute(
                    """SELECT * FROM ideco.jobs WHERE status='queued' AND NOT cancel_requested
                    AND available_at<=clock_timestamp() ORDER BY created_at,id FOR UPDATE SKIP LOCKED LIMIT 1"""
                ).fetchone()
                if job is None:
                    return None
                try:
                    principal = job_principal(conn, job)
                except AccessDenied:
                    self._cancel_locked(conn, job)
                    continue
                step = conn.execute(
                    "SELECT * FROM ideco.job_steps WHERE job_id=%s AND status='queued' ORDER BY ordinal LIMIT 1 FOR UPDATE",
                    (job["id"],),
                ).fetchone()
                if step is None:
                    raise JobConflict("Queued job has no runnable step")
                updated = conn.execute(
                    """UPDATE ideco.job_steps SET status='running',attempts=attempts+1,
                    worker_id=%s,lease_token=%s,lease_until=clock_timestamp()+make_interval(secs=>%s)
                    WHERE id=%s RETURNING *""",
                    (worker_id, uuid4(), seconds, step["id"]),
                ).fetchone()
                conn.execute(
                    "UPDATE ideco.jobs SET status='running',updated_at=clock_timestamp() WHERE id=%s",
                    (job["id"],),
                )
                return _lease_view(job, updated, principal)
        return None

    def heartbeat(self, lease, *, seconds=60):
        self._seconds(seconds)
        with transaction(self.db) as conn:
            job, step = lock_lease(conn, lease)
            updated = conn.execute(
                "UPDATE ideco.job_steps SET lease_until=clock_timestamp()+make_interval(secs=>%s) WHERE id=%s RETURNING *",
                (seconds, step["id"]),
            ).fetchone()
            return _lease_view(job, updated, lease.principal)

    def complete(self, lease, result_ref):
        with transaction(self.db) as conn:
            job, step = lock_lease(conn, lease)
            if has_open_calls(conn, job["id"]):
                raise JobConflict("Calls must be settled before completing a step")
            _clear_step(conn, step["id"], "succeeded")
            conn.execute(
                "UPDATE ideco.job_steps SET result_ref=%s WHERE id=%s",
                (result_ref, step["id"]),
            )
            remaining = conn.execute(
                "SELECT EXISTS(SELECT FROM ideco.job_steps WHERE job_id=%s AND status='queued') AS v",
                (job["id"],),
            ).fetchone()["v"]
            status = "queued" if remaining else "succeeded"
            conn.execute(
                "UPDATE ideco.jobs SET status=%s,updated_at=clock_timestamp() WHERE id=%s",
                (status, job["id"]),
            )
            event(
                conn,
                job["id"],
                "job_" + status,
                f"complete:{step['id']}:{step['attempts']}",
            )
            job["status"] = status
            return _view(conn, job)

    def fail(self, lease, code, *, retryable=False):
        if not re.fullmatch(r"[a-z0-9_]{1,64}", code):
            raise ValueError("Safe error code required")
        with transaction(self.db) as conn:
            job, step = lock_lease(conn, lease)
            pending = recover_calls(conn, job["id"])
            status = (
                "needs_reconciliation"
                if pending
                else (
                    "queued"
                    if retryable and step["attempts"] < job["max_attempts"]
                    else "failed"
                )
            )
            _clear_step(conn, step["id"], status, code)
            conn.execute(
                "UPDATE ideco.jobs SET status=%s,updated_at=clock_timestamp() WHERE id=%s",
                (status, job["id"]),
            )
            event(
                conn,
                job["id"],
                "job_" + status,
                f"failed:{step['id']}:{step['attempts']}",
            )
            job["status"] = status
            return _view(conn, job)

    def cancel(self, actor, job_id):
        with transaction(self.db) as conn:
            require_actor(conn, actor)
            job = lock_job(conn, job_id)
            if (
                job["user_id"] != actor.user_id
                or job["organization_id"] != actor.organization_id
                or job["authz_version"] != actor.authz_version
            ):
                raise AccessDenied()
            if job["status"] not in {"succeeded", "failed", "cancelled"}:
                self._cancel_locked(conn, job)
            return _view(conn, job)

    @staticmethod
    def _cancel_locked(conn, job):
        pending = recover_calls(conn, job["id"])
        status = "needs_reconciliation" if pending else "cancelled"
        conn.execute(
            "UPDATE ideco.jobs SET status=%s,cancel_requested=true,updated_at=clock_timestamp() WHERE id=%s",
            (status, job["id"]),
        )
        conn.execute(
            """UPDATE ideco.job_steps SET status=%s,worker_id=NULL,lease_token=NULL,lease_until=NULL
            WHERE job_id=%s AND status IN ('queued','running','needs_reconciliation','blocked')""",
            (status, job["id"]),
        )
        event(conn, job["id"], "job_" + status, f"cancel:{job['id']}")
        job.update(status=status, cancel_requested=True)

    def recover_expired(self):
        count = 0
        with transaction(self.db) as conn:
            jobs = conn.execute(
                """SELECT j.* FROM ideco.jobs j WHERE j.status='running' AND EXISTS(
                SELECT FROM ideco.job_steps s WHERE s.job_id=j.id AND s.status='running' AND s.lease_until<=clock_timestamp())
                ORDER BY j.id FOR UPDATE OF j SKIP LOCKED LIMIT 100"""
            ).fetchall()
            for job in jobs:
                step = conn.execute(
                    "SELECT * FROM ideco.job_steps WHERE job_id=%s AND status='running' FOR UPDATE",
                    (job["id"],),
                ).fetchone()
                pending = recover_calls(conn, job["id"])
                try:
                    job_principal(conn, job)
                except AccessDenied:
                    job["cancel_requested"] = True
                status = (
                    "needs_reconciliation"
                    if pending
                    else (
                        "cancelled"
                        if job["cancel_requested"]
                        else (
                            "queued"
                            if step["attempts"] < job["max_attempts"]
                            else "failed"
                        )
                    )
                )
                _clear_step(conn, step["id"], status, "lease_expired")
                conn.execute(
                    "UPDATE ideco.jobs SET status=%s,cancel_requested=%s,updated_at=clock_timestamp() WHERE id=%s",
                    (status, job["cancel_requested"], job["id"]),
                )
                event(
                    conn,
                    job["id"],
                    "job_" + status,
                    f"recovered:{step['id']}:{step['attempts']}",
                )
                count += 1
        return count

    def resume(self, admin, job_id):
        with transaction(self.db) as conn:
            require_actor(conn, admin, admin=True)
            job = lock_job(conn, job_id)
            if job["status"] != "needs_reconciliation" or has_open_calls(conn, job_id):
                raise JobConflict("Reconciliation must finish before resume")
            try:
                job_principal(conn, job)
            except AccessDenied:
                job["cancel_requested"] = True
            step = conn.execute(
                "SELECT * FROM ideco.job_steps WHERE job_id=%s AND status='needs_reconciliation' ORDER BY ordinal LIMIT 1 FOR UPDATE",
                (job_id,),
            ).fetchone()
            status = (
                "cancelled"
                if job["cancel_requested"]
                else ("queued" if step["attempts"] < job["max_attempts"] else "failed")
            )
            conn.execute(
                "UPDATE ideco.job_steps SET status=%s WHERE job_id=%s AND status='needs_reconciliation'",
                (status, job_id),
            )
            conn.execute(
                "UPDATE ideco.jobs SET status=%s,cancel_requested=%s,updated_at=clock_timestamp() WHERE id=%s",
                (status, job["cancel_requested"], job_id),
            )
            event(conn, job_id, "job_" + status, f"resumed:{job_id}:{step['attempts']}")
            return JobState(status)

    @staticmethod
    def _seconds(seconds):
        if type(seconds) is not int or not 1 <= seconds <= 3600:
            raise ValueError("Lease duration must be 1..3600 seconds")

    def block(self, lease, code):
        if not re.fullmatch(r"[a-z0-9_]{1,64}", code):
            raise ValueError("Safe error code required")
        with transaction(self.db) as conn:
            job, step = lock_lease(conn, lease)
            if has_open_calls(conn, job["id"]):
                raise JobConflict("Unresolved calls require reconciliation")
            _clear_step(conn, step["id"], "blocked", code)
            conn.execute(
                "UPDATE ideco.jobs SET status='blocked',updated_at=clock_timestamp() WHERE id=%s",
                (job["id"],),
            )
            event(
                conn,
                job["id"],
                "job_blocked",
                f"blocked:{step['id']}:{step['attempts']}",
                {"code": code},
            )

    def retry_blocked(self, actor, job_id):
        with transaction(self.db) as conn:
            require_actor(conn, actor)
            job = lock_job(conn, job_id)
            if (job["user_id"], job["organization_id"], job["authz_version"]) != (
                actor.user_id,
                actor.organization_id,
                actor.authz_version,
            ):
                raise AccessDenied()
            if (
                job["status"] != "blocked"
                or job["cancel_requested"]
                or has_open_calls(conn, job_id)
            ):
                raise JobConflict("Job cannot be resumed")
            exhausted = conn.execute(
                "SELECT 1 FROM ideco.job_steps WHERE job_id=%s AND status='blocked' AND attempts>=10",
                (job_id,),
            ).fetchone()
            if exhausted:
                raise JobConflict("Resume limit reached; create a new job")
            conn.execute(
                "UPDATE ideco.job_steps SET status='queued',error_code=NULL WHERE job_id=%s AND status='blocked'",
                (job_id,),
            )
            conn.execute(
                "UPDATE ideco.jobs SET status='queued',updated_at=clock_timestamp() WHERE id=%s",
                (job_id,),
            )
            event(conn, job_id, "job_queued", f"resume_blocked:{uuid4()}")
