from pathlib import Path
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from evaluation.rehearsal import configure, operator_event, recovery_check
from evaluation.rehearsal_remote import PersistentJira
from tests.postgres.test_pipeline import pipeline_env, drain
from tests.postgres.test_web import ORIGIN, login
from web.app import create_app
from web.config import WebConfig
from web.demo import IDENTITIES

pytestmark = pytest.mark.postgres


def test_web_cycle_restarts_corrects_checks_both_phases_and_preserves_denial(pipeline_env, tmp_path):
    system, space, _, _ = pipeline_env
    # configure is restricted to isolated demo/test databases and seeds a new,
    # known source, rather than modifying unrelated material.
    from psycopg.conninfo import conninfo_to_dict
    pipeline = configure(space, tmp_path / "remote", setup=True, operator_params=conninfo_to_dict(system[0]))
    config = WebConfig(allow_demo=True, pipeline_enabled=True, identities=IDENTITIES)
    app = create_app(config, space, pipeline_config=pipeline.config)
    with TestClient(app, base_url=ORIGIN, client=("127.0.0.1", 5000)) as client:
        login(client, "employee")
        r = client.post("/api/jobs", json={"task_kind":"generate", "brief":"Учебный шлюз", "product":"шлюз",
                                          "source_ids":[str(UUID(int=900))]}, headers={"Idempotency-Key":uuid4().hex})
        assert r.status_code == 201, r.text
        job = r.json()["id"]
        drain(pipeline)
        task = client.get(f"/api/jobs/{job}/reviews").json()["reviews"][0]
        remote = pipeline.config.jira_reviews.transport
        operator_event(remote, task["issue_id"], "question")
        operator_event(remote, task["issue_id"], "answer")
        operator_event(remote, task["issue_id"], "changes")
        assert client.post(f"/api/reviews/{task['id']}/poll", json={}).status_code == 200
        # Reconstruct app, pipeline and the remote after the review was saved.
    pipeline = configure(space, tmp_path / "remote")
    app = create_app(config, space, pipeline_config=pipeline.config)
    with TestClient(app, base_url=ORIGIN, client=("127.0.0.1", 5000)) as client:
        login(client, "employee")
        details = client.get(f"/api/reviews/{task['id']}").json()
        assert len(details["events"]) == 3
        event = details["events"][-1]
        received = client.post(f"/api/reviews/{task['id']}/corrections", json={"event_id":event["id"]}).json()
        login(client, "admin")
        assert client.post(f"/api/admin/uploads/{received['upload']['id']}/approve", json={"expected_hash":received["upload"]["sha256"],"reference":"synthetic-only"}).status_code == 200
        login(client, "employee")
        accepted = client.post(f"/api/corrections/{received['id']}/accept", json={"expected_hash":received["upload"]["sha256"]})
        assert accepted.status_code == 200, accepted.text
        new = accepted.json()["job_id"]
        drain(pipeline)
        remote = pipeline.config.jira_reviews.transport
        current = client.get(f"/api/jobs/{new}/reviews").json()["reviews"][0]
        operator_event(remote, current["issue_id"], "approve")
        client.post(f"/api/reviews/{current['id']}/poll", json={})
        drain(pipeline)
        final = client.get(f"/api/jobs/{new}/reviews").json()["reviews"][1]
        operator_event(remote, final["issue_id"], "approve")
        client.post(f"/api/reviews/{final['id']}/poll", json={})
        drain(pipeline)
        assert client.get(f"/api/jobs/{new}/download/office").status_code == 409
        assert client.get(f"/api/jobs/{new}/download/pdf").status_code == 409
        assert "Материал не выпущен" in client.get(f"/jobs/{new}").text
        login(client, "partner-b")
        assert client.get(f"/api/reviews/{final['id']}").status_code == 404
        assert client.get(f"/api/jobs/{new}").status_code == 404


def test_restore_includes_jobs_review_events_and_artifact_bytes(pipeline_env, tmp_path):
    from psycopg.conninfo import conninfo_to_dict
    system, space, _, _ = pipeline_env
    pipeline = configure(space,tmp_path/"remote",setup=True,operator_params=conninfo_to_dict(system[0]))
    from agents.contracts import Brief
    actor = system[3][10]
    job,_ = pipeline.store.create(actor,Brief(description="Учебный шлюз",product="шлюз"),(UUID(int=900),),uuid4().hex,jira_review=True)
    drain(pipeline)
    review = pipeline.config.jira_reviews.list(actor,job.id)[0]
    operator_event(pipeline.config.jira_reviews.transport,review["issue_id"],"question")
    pipeline.config.jira_reviews.poll(actor,review["id"])
    binaries = Path("/opt/homebrew/opt/postgresql@17/bin")
    if not binaries.is_dir():
        import shutil
        binaries=Path(shutil.which("pg_dump")).parent
    proof=recovery_check(conninfo_to_dict(system[0]),tmp_path/"remote",tmp_path/"backup",binaries)
    assert proof["database_match"] and proof["remote_match"]
    assert proof["counts"]["jira_review_events"] == 1
    assert proof["counts"]["pipeline_versions"] == 1


def test_restart_after_employee_revocation_keeps_other_profiles_available(pipeline_env, tmp_path):
    import psycopg
    from psycopg.conninfo import conninfo_to_dict
    system, space, _, _ = pipeline_env
    params = conninfo_to_dict(system[0])
    configure(space, tmp_path / "remote", setup=True, operator_params=params)
    with psycopg.connect(**params, autocommit=True) as db:
        db.execute("UPDATE ideco.memberships SET active=false WHERE organization_id=%s AND user_id=%s",
                   (UUID(int=1), UUID(int=10)))
    pipeline = configure(space, tmp_path / "remote", setup=True, operator_params=params)
    config = WebConfig(allow_demo=True, pipeline_enabled=True, identities=IDENTITIES)
    with TestClient(create_app(config, space, pipeline_config=pipeline.config), base_url=ORIGIN,
                    client=("127.0.0.1", 5000)) as client:
        assert client.post("/api/demo/login", json={"identity":"employee"},
                           headers={"Origin":ORIGIN}).status_code == 404
        login(client, "admin")
        assert client.get("/admin").status_code == 200
    with psycopg.connect(**params) as db:
        assert db.execute("SELECT active FROM ideco.memberships WHERE organization_id=%s AND user_id=%s",
                          (UUID(int=1), UUID(int=10))).fetchone()[0] is False
