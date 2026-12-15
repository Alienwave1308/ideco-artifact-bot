"""Control data must come from an authenticated transport, never parsed comment text."""

from hashlib import sha256
from typing import Literal, Annotated, Protocol
from uuid import UUID

from pydantic import Field, model_validator
from core.contracts import Contract

Hash = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Identifier = Annotated[
    str, Field(min_length=1, max_length=128, pattern=r"^[a-zA-Z0-9_.:-]+$")
]


class ReviewRequest(Contract):
    correlation_id: UUID
    job_id: UUID
    version_id: UUID
    phase: Literal["content", "final"]
    body_hash: Hash
    artifact_hash: Hash
    pdf_hash: Hash | None = None


    @model_validator(mode="after")
    def phase_files(self):
        if (self.phase == "final") != (self.pdf_hash is not None):
            raise ValueError("Final review requires both Office and PDF bindings")
        return self


class ReviewPolicy(Contract):
    project_key: Annotated[str, Field(pattern=r"^[A-Z][A-Z0-9_]{0,31}$")]
    label: Identifier
    done_status: Identifier
    reviewer_ids: tuple[Identifier, ...] = Field(min_length=1, max_length=30)
    approver_ids: tuple[Identifier, ...] = Field(min_length=1, max_length=30)
    timeout_seconds: int = Field(default=86400, ge=60, le=604800)
    freshness_seconds: int = Field(default=300, ge=1, le=3600)

    @model_validator(mode="after")
    def separate_participants(self):
        if set(self.reviewer_ids) & set(self.approver_ids):
            raise ValueError("Reviewer and human product approver must be separate")
        return self

    @property
    def digest(self):
        return sha256(self.model_dump_json().encode()).hexdigest()


class ReviewEvent(Contract):
    sequence: int = Field(ge=1, le=500)
    id: Identifier
    kind: Literal["question", "answer", "review_pass", "approve", "changes", "reject"]
    actor_id: Identifier
    request: ReviewRequest
    text: str = Field(default="", max_length=8000)
    question_id: Identifier | None = None
    attachment_id: Identifier | None = None
    pdf_attachment_id: Identifier | None = None
    artifact_hash: Hash | None = None
    pdf_hash: Hash | None = None
    filename: str | None = Field(default=None, min_length=1, max_length=180)
    mime: str | None = Field(default=None, min_length=1, max_length=150)


class IssueSnapshot(Contract):
    issue_id: Identifier
    project_key: str = Field(max_length=32)
    label: Identifier
    request: ReviewRequest
    status_id: Identifier
    events: tuple[ReviewEvent, ...] = Field(default=(), max_length=500)


class JiraTransport(Protocol):
    synthetic: bool

    def submit(
        self, request: ReviewRequest, policy: ReviewPolicy,
        data: bytes, pdf: bytes | None,
    ) -> str:
        """Idempotent by correlation ID, including uncertain-result reconciliation."""
        ...

    def snapshot(self, issue_id: str) -> IssueSnapshot: ...

    def attachment(self, issue_id: str, attachment_id: str) -> bytes: ...
