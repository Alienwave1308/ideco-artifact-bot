from datetime import datetime
from enum import Enum
from uuid import UUID
from pydantic import Field
from core.contracts import Contract, JobRequest, Principal


class JobState(str, Enum):
    BLOCKED = "blocked"
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    NEEDS_RECONCILIATION = "needs_reconciliation"


class Step(Contract):
    id: UUID
    step_key: str
    status: JobState
    attempts: int
    result_ref: UUID | None = None
    error_code: str | None = None


class Job(Contract):
    id: UUID
    status: JobState
    request: JobRequest
    cancel_requested: bool
    steps: tuple[Step, ...]


class Lease(Contract):
    job_id: UUID
    step_id: UUID
    step_key: str
    worker_id: UUID
    token: UUID = Field(repr=False)
    expires_at: datetime
    principal: Principal
    request: JobRequest
