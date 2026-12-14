from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import psycopg
import pytest

from core.contracts import JobRequest, TaskKind
from core.errors import AccessDenied
from core.jobs.service import JobQueue, JobConflict, LeaseLost

pytestmark = pytest.mark.postgres


def request(text="Synthetic brief"):
    return JobRequest(task_kind=TaskKind.GENERATE, brief=text)


def expire(admin, job_id):
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(
            "UPDATE ideco.job_steps SET lease_until=clock_timestamp()-interval '1 second' WHERE job_id=%s AND status='running'",
            (job_id,),
        )


def test_job_creation_is_idempotent_and_rejects_changed_payload(system):
    _, core, _, actors = system
    queue = JobQueue(core)
    first = queue.create(actors[20], request(), "one", steps=("generate", "review"))
    assert (
        JobQueue(core)
        .create(actors[20], request(), "one", steps=("generate", "review"))
        .id
        == first.id
    )
    with pytest.raises(JobConflict):
        queue.create(
            actors[20], request("Changed"), "one", steps=("generate", "review")
        )
    with pytest.raises(JobConflict):
        queue.create(actors[20], request(), "one", steps=("generate",))


def test_each_owner_has_independent_idempotency_namespace(system):
    _, core, _, actors = system
    queue = JobQueue(core)
    assert (
        queue.create(actors[20], request(), "same").id
        != queue.create(actors[30], request(), "same").id
    )


def test_parallel_workers_cannot_lease_same_job(system):
    _, core, _, actors = system
    job = JobQueue(core).create(actors[20], request(), "one")
    with ThreadPoolExecutor(max_workers=8) as pool:
        leases = list(pool.map(lambda _: JobQueue(core).lease(uuid4()), range(8)))
    assert [l.job_id for l in leases if l] == [job.id]


def test_steps_resume_in_order_and_completion_is_technical_not_review_approval(system):
    _, core, _, actors = system
    queue = JobQueue(core)
    job = queue.create(actors[20], request(), "one", steps=("generate", "review"))
    first = queue.lease(uuid4())
    assert first.step_key == "generate"
    queue.complete(first, uuid4())
    second = JobQueue(core).lease(uuid4())
    assert second.step_key == "review"
    queue.complete(second, uuid4())
    assert queue.get(actors[20], job.id).status.value == "succeeded"
    assert queue.lease(uuid4()) is None


def test_restart_recovery_fences_stale_worker(system):
    admin, core, _, actors = system
    queue = JobQueue(core)
    job = queue.create(actors[20], request(), "one")
    old = queue.lease(uuid4())
    expire(admin, job.id)
    new = JobQueue(core).lease(uuid4())
    assert new.job_id == job.id and new.token != old.token
    with pytest.raises(LeaseLost):
        queue.complete(old, uuid4())
    with pytest.raises(LeaseLost):
        queue.heartbeat(old)
    queue.complete(new, uuid4())


def test_heartbeat_does_not_change_fencing_token(system):
    _, core, _, actors = system
    queue = JobQueue(core)
    queue.create(actors[20], request(), "one")
    lease = queue.lease(uuid4(), seconds=10)
    renewed = queue.heartbeat(lease, seconds=60)
    assert renewed.token == lease.token and renewed.expires_at > lease.expires_at


def test_retry_limit_is_persistent_across_queue_instances(system):
    _, core, _, actors = system
    queue = JobQueue(core)
    job = queue.create(actors[20], request(), "one", max_attempts=2)
    for _ in range(2):
        lease = JobQueue(core).lease(uuid4())
        queue.fail(lease, "temporary_failure", retryable=True)
    assert queue.get(actors[20], job.id).status.value == "failed"
    assert queue.lease(uuid4()) is None


def test_cancellation_prevents_completion_and_is_idempotent(system):
    _, core, _, actors = system
    queue = JobQueue(core)
    job = queue.create(actors[20], request(), "one")
    lease = queue.lease(uuid4())
    queue.cancel(actors[20], job.id)
    queue.cancel(actors[20], job.id)
    with pytest.raises(LeaseLost):
        queue.complete(lease, uuid4())
    assert queue.get(actors[20], job.id).status.value == "cancelled"


def test_foreign_owner_and_admin_cannot_read_or_cancel_private_job(system):
    _, core, _, actors = system
    queue = JobQueue(core)
    job = queue.create(actors[20], request(), "one")
    for user in [21, 30, 12]:
        with pytest.raises(AccessDenied):
            queue.get(actors[user], job.id)
        with pytest.raises(AccessDenied):
            queue.cancel(actors[user], job.id)


def test_revoked_membership_prevents_dispatch_and_result_access(system):
    admin, core, _, actors = system
    queue = JobQueue(core)
    job = queue.create(actors[20], request(), "one")
    lease = queue.lease(uuid4())
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(
            "UPDATE ideco.memberships SET active=false WHERE user_id=%s",
            (actors[20].user_id,),
        )
    with pytest.raises(LeaseLost):
        queue.complete(lease, uuid4())
    with pytest.raises(AccessDenied):
        queue.get(actors[20], job.id)


def test_missing_source_authorizer_fails_closed(system):
    _, core, _, actors = system
    with pytest.raises(AccessDenied):
        JobQueue(core).create(
            actors[20],
            JobRequest(
                task_kind=TaskKind.REVIEW, brief="Review", source_ids=(uuid4(),)
            ),
            "one",
        )


def test_job_transition_and_outbox_event_are_atomic(system):
    admin, core, _, actors = system
    queue = JobQueue(core)
    job = queue.create(actors[20], request(), "one")
    lease = queue.lease(uuid4())
    queue.complete(lease, uuid4())
    with psycopg.connect(admin, autocommit=True) as conn:
        assert (
            conn.execute(
                "SELECT count(*) FROM ideco.outbox_events WHERE aggregate_id=%s AND kind='job_succeeded'",
                (job.id,),
            ).fetchone()[0]
            == 1
        )
    with pytest.raises(LeaseLost):
        queue.complete(lease, uuid4())


def test_application_role_cannot_write_jobs_or_read_foreign_requests(system):
    _, core, app, actors = system
    queue = JobQueue(core)
    own = queue.create(actors[20], request(), "one")
    queue.create(actors[30], request("Other private brief"), "one")
    with app.session(actors[20]) as conn:
        assert [
            r["id"] for r in conn.execute("SELECT id FROM ideco.jobs").fetchall()
        ] == [own.id]
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("UPDATE ideco.jobs SET status='succeeded'")
