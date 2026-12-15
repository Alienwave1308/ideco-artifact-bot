from urllib.parse import quote
from uuid import UUID, uuid4
import pytest
from fastapi.testclient import TestClient
from web.app import create_app
from web.config import WebConfig, DemoIdentity
from web.service import Workspace
from tests.postgres.test_web import ORIGIN, login

pytestmark = pytest.mark.postgres


@pytest.fixture
def client(system):
    _, core, app, actors = system
    actor = actors[20]
    web = create_app(
        WebConfig(
            allow_demo=True,
            pipeline_enabled=True,
            identities=(
                DemoIdentity("20", "Partner", actor.user_id, actor.organization_id),
            ),
        ),
        Workspace(core, app),
    )
    with TestClient(web, base_url=ORIGIN, client=("127.0.0.1", 5000)) as client:
        login(client)
        yield client


def test_raw_upload_csrf_size_mime_and_preview(client):
    result = client.post(
        "/api/uploads",
        content="Русский текст".encode(),
        headers={"Content-Type": "text/plain", "X-Filename": quote("Учебный.txt")},
    )
    assert result.status_code == 201, result.text
    assert result.json()["state"] == "ready"
    ident = result.json()["id"]
    assert client.get("/api/uploads/" + ident).json()["text"] == "Русский текст"
    assert client.get("/uploads").status_code == 200
    assert (
        client.post(
            "/api/uploads",
            content=b"a" * 5000001,
            headers={"Content-Type": "text/plain", "X-Filename": "a.txt"},
        ).status_code
        == 413
    )
    assert (
        client.post(
            "/api/uploads",
            content=b"fake",
            headers={"Content-Type": "application/pdf", "X-Filename": "a.txt"},
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/api/uploads",
            content=b"x",
            headers={
                "Content-Type": "text/plain",
                "X-Filename": "a.txt",
                "X-CSRF-Token": "wrong",
            },
        ).status_code
        == 403
    )


def test_preferences_feedback_and_operations_web_boundaries(client):
    assert client.get("/health/live").json() == {"status": "alive"}
    assert client.get("/health/ready").status_code == 200
    saved = client.put(
        "/api/preferences",
        json={
            "expected_revision": 0,
            "settings": {"tone": "concise", "language": "en", "audience": "Engineers"},
        },
    )
    assert saved.status_code == 200, saved.text
    assert (
        client.put(
            "/api/preferences", json={"expected_revision": 0, "settings": {}}
        ).status_code
        == 409
    )
    assert client.get("/preferences").status_code == 200
    response = client.post(
        "/api/jobs",
        json={"task_kind": "generate", "brief": "Учебный материал"},
        headers={"Idempotency-Key": uuid4().hex},
    )
    assert response.status_code == 201, response.text
    job = response.json()["id"]
    pipeline = client.get("/api/jobs/" + job + "/pipeline").json()
    assert (
        pipeline["brief"]["tone"] == "concise" and pipeline["brief"]["language"] == "en"
    )
    feedback = client.post(
        "/api/jobs/" + job + "/feedback",
        json={
            "rating": "needs_work",
            "category": "other",
            "comment": "<script>test</script>",
        },
        headers={"Idempotency-Key": "feedback-web"},
    )
    assert feedback.status_code == 201, feedback.text
    page = client.get("/jobs/" + job)
    assert page.status_code == 200 and "&lt;script&gt;test&lt;/script&gt;" in page.text
    assert client.get("/api/admin/operations").status_code == 403


def test_review_attachment_requires_approval_and_pins_extracted_text(client, system):
    from core.files.service import Uploads

    response = client.post(
        "/api/uploads",
        content="Проверяемый учебный текст".encode(),
        headers={"Content-Type": "text/plain", "X-Filename": "review.txt"},
    )
    item = response.json()
    body = {
        "task_kind": "review",
        "brief": "Проверить продуктовые утверждения",
        "upload_id": item["id"],
    }
    assert (
        client.post(
            "/api/jobs", json=body, headers={"Idempotency-Key": "review-upload-blocked"}
        ).status_code
        == 409
    )
    Uploads(client.app.state.pipeline.space).approve(
        system[3][12], UUID(item["id"]), item["sha256"], "synthetic approval"
    )
    created = client.post(
        "/api/jobs", json=body, headers={"Idempotency-Key": "review-upload-approved"}
    )
    assert created.status_code == 201, created.text
    from core.coordination import transaction

    with transaction(system[1]) as db:
        value = db.execute(
            "SELECT draft FROM ideco.pipeline_versions WHERE job_id=%s",
            (UUID(created.json()["id"]),),
        ).fetchone()["draft"]
    assert value["sections"][0]["paragraphs"] == ["Проверяемый учебный текст"]


def test_readiness_fails_closed_when_database_probe_fails(client, monkeypatch):
    def unavailable(**kwargs):
        raise RuntimeError("private-dsn-must-not-leak")

    monkeypatch.setattr(client.app.state.operations, "ready", unavailable)
    result = client.get("/health/ready")
    assert result.status_code == 503 and "private-dsn" not in result.text
