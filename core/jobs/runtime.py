from core.coordination import job_principal
from core.errors import AccessDenied


class JobConflict(RuntimeError):
    pass


class LeaseLost(RuntimeError):
    pass


def lock_job(conn, job_id):
    job = conn.execute(
        "SELECT * FROM ideco.jobs WHERE id=%s FOR UPDATE", (job_id,)
    ).fetchone()
    if job is None:
        raise LeaseLost("Job lease is unavailable")
    return job


def lock_lease(conn, lease):
    job = lock_job(conn, lease.job_id)
    step = conn.execute(
        "SELECT *,lease_until>clock_timestamp() AS live FROM ideco.job_steps WHERE id=%s AND job_id=%s FOR UPDATE",
        (lease.step_id, lease.job_id),
    ).fetchone()
    if (
        step is None
        or job["status"] != "running"
        or job["cancel_requested"]
        or step["status"] != "running"
        or not step["live"]
        or step["lease_token"] != lease.token
        or step["worker_id"] != lease.worker_id
        or step["step_key"] != lease.step_key
    ):
        raise LeaseLost("Job lease is unavailable")
    try:
        current = job_principal(conn, job)
    except AccessDenied:
        raise LeaseLost("Job lease is unavailable") from None
    if current != lease.principal:
        raise LeaseLost("Job lease is unavailable")
    return job, step
