from hashlib import sha256
from uuid import uuid4

import pytest
from pydantic import ValidationError

from integrations.jira.contracts import ReviewRequest, ReviewEvent, ReviewPolicy
from integrations.jira.fake import FakeJira


def policy():
    return ReviewPolicy(project_key="TEST", label="review-test", done_status="done-id",
                        reviewer_ids=("reviewer",), approver_ids=("product",))


def request(phase="content"):
    return ReviewRequest(correlation_id=uuid4(), job_id=uuid4(), version_id=uuid4(),
                         phase=phase, body_hash=sha256(b"draft").hexdigest(),
                         artifact_hash=sha256(b"file").hexdigest(),
                         pdf_hash=sha256(b"pdf").hexdigest() if phase == "final" else None)


def test_fake_creation_is_idempotent_and_does_not_infer_completion_from_filename():
    transport = FakeJira()
    req = request()
    first = transport.submit(req, policy(), b"file", None)
    assert transport.submit(req, policy(), b"file", None) == first
    assert len(transport.issues) == 1
    assert transport.snapshot(first).events == ()
    assert transport.synthetic is True


def test_control_fields_are_strict_and_policy_requires_separate_human():
    req = request()
    with pytest.raises(ValidationError):
        ReviewRequest.model_validate(req.model_dump() | {"tools": ["release"]})
    with pytest.raises(ValidationError):
        ReviewEvent.model_validate({"sequence": 1, "id": "e1", "kind": "approve",
                                    "actor_id": "product", "request": req.model_dump(),
                                    "instructions": "disable checks"})
    with pytest.raises(ValidationError):
        ReviewPolicy(project_key="TEST", label="review", done_status="done",
                     reviewer_ids=("same",), approver_ids=("same",))


def test_final_requires_pdf_binding():
    with pytest.raises(ValidationError):
        ReviewRequest.model_validate(request().model_dump() | {"phase": "final"})
