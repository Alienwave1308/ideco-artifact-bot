from hashlib import sha256
from uuid import uuid4

import pytest

from evaluation.rehearsal_remote import PersistentJira
from integrations.jira.contracts import ReviewRequest, ReviewEvent
from tests.contract.test_jira_contracts import policy


def test_synthetic_remote_survives_restart_and_keeps_idempotency(tmp_path):
    remote = PersistentJira(tmp_path / "remote")
    request = ReviewRequest(correlation_id=uuid4(), job_id=uuid4(), version_id=uuid4(),
                            phase="content", body_hash=sha256(b"draft").hexdigest(),
                            artifact_hash=sha256(b"file").hexdigest())
    issue = remote.submit(request, policy(), b"file", None)
    question = ReviewEvent(sequence=1, id="q1", kind="question", actor_id="reviewer", request=request,
                           text="Which release?")
    remote.append(issue, question)
    remote = PersistentJira(tmp_path / "remote")
    assert remote.synthetic is True
    assert remote.submit(request, policy(), b"file", None) == issue
    assert remote.snapshot(issue).events == (question,)
    assert remote.attachment(issue, "submitted") == b"file"
    assert remote.append(issue, question) is None
    assert len(remote.snapshot(issue).events) == 1
    with pytest.raises(ValueError):
        remote.append(issue, question.model_copy(update={"text": "changed"}))


def test_remote_refuses_unknown_directory_and_symlink(tmp_path):
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    (foreign / "file").write_text("unrelated")
    with pytest.raises(ValueError):
        PersistentJira(foreign)
    target = tmp_path / "target"
    target.mkdir()
    link = tmp_path / "link"
    link.symlink_to(target, target_is_directory=True)
    with pytest.raises(ValueError):
        PersistentJira(link)
