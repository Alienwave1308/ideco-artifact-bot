from uuid import uuid4

import pytest
from web.job_status import present_job


def job(status="blocked", code="jira_review_pending"):
    return {"id":str(uuid4()), "status":status, "cancel_requested":False,
            "steps":[{"step_key":"render_0", "status":status, "attempts":1, "error_code":code}]}


def test_question_and_changes_refresh_while_job_remains_blocked():
    current = job()
    review = {"id":str(uuid4()), "state":"pending", "phase":"content"}
    waiting = present_job(current, [review])
    question = present_job(current, [review | {"state":"needs_input"}])
    changes = present_job(current, [review | {"state":"needs_revision"}])
    assert [v["state"] for v in (waiting, question, changes)] == ["waiting_review","needs_input","needs_revision"]
    assert len({v["refresh_token"] for v in (waiting, question, changes)}) == 3
    assert all(not v["retry"] and v["poll"] for v in (waiting, question, changes))
    assert question["review_id"] == review["id"]


@pytest.mark.parametrize("code,state", [
    ("agent_not_configured","configuration"), ("official_master_not_supplied","configuration"),
    ("release_not_enabled","release_blocked"), ("unsafe_input_quarantined","quarantined"),
    ("manual_revision_required","needs_revision"), ("container_renderer_timeout","technical_error"),
    ("no_relevant_sources","sources_required"), ("budget_exceeded","budget_paused"),
    ("api_capacity_busy","capacity_paused"), ("anything_private_abc","blocked"),
])
def test_blocked_causes_have_safe_reason_and_next_step(code,state):
    view = present_job(job(code=code))
    assert view["state"] == state
    assert view["reason"] and view["next_action"]
    assert code not in str(view)


def test_terminal_state_overrides_old_review_and_old_errors():
    for status in ("cancelled","failed","needs_reconciliation","succeeded"):
        view = present_job(job(status), [{"id":str(uuid4()),"state":"needs_input"}])
        assert view["state"] == status and not view["retry"]
    assert present_job(job("succeeded"), result_unavailable=True)["state"] == "release_blocked"


def test_refresh_tracks_step_progress_without_changing_job_status():
    current = job("running", None)
    before = present_job(current)
    current["steps"][0]["attempts"] += 1
    assert present_job(current)["refresh_token"] != before["refresh_token"]


def test_approved_review_waits_for_worker_without_retry_or_poll_loop():
    view = present_job(job(), [{"id":str(uuid4()),"state":"approved"}])
    assert view["state"]=="resuming" and view["poll"] and not view["retry"]
    running = job("running", None)
    assert present_job(running,[{"id":str(uuid4()),"state":"approved"}])["refresh_token"] == present_job(running)["refresh_token"]
