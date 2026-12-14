import pytest
from fastapi.testclient import TestClient
from web.app import create_app
from web.config import WebConfig, DemoIdentity
from tests.postgres.test_pipeline import pipeline_env, configured, drain, create
from tests.postgres.test_web import ORIGIN, login

pytestmark = pytest.mark.postgres


def test_real_workflow_api_blocks_incomplete_stages_and_never_uses_demo_echo(
    pipeline_env,
):
    _, space, _, _ = pipeline_env
    actor = pipeline_env[0][3][20]
    app = create_app(
        WebConfig(
            allow_demo=True,
            pipeline_enabled=True,
            identities=(
                DemoIdentity("20", "Partner", actor.user_id, actor.organization_id),
            ),
        ),
        space,
    )
    with TestClient(app, base_url=ORIGIN, client=("127.0.0.1", 5000)) as client:
        login(client)
        response = client.post(
            "/api/jobs",
            json={
                "task_kind": "generate",
                "brief": "Описание шлюза",
                "product": "шлюз",
                "material_type": "article",
                "output_format": "docx",
                "source_ids": [str(__import__("uuid").UUID(int=100))],
            },
            headers={"Idempotency-Key": "new-pipeline"},
        )
        assert response.status_code == 201, response.text
        job = response.json()
        assert job["pipeline"] is True
        drain(app.state.pipeline)
        assert client.get("/api/jobs/" + job["id"]).json()["status"] == "blocked"
        assert client.get("/api/jobs/" + job["id"] + "/result").status_code == 409
        assert client.get("/api/jobs/" + job["id"] + "/download/pdf").status_code == 409
        page = client.get("/jobs/" + job["id"])
        assert page.status_code == 200, page.text
        assert (
            "Проверка фактов" in page.text
            and "Проверка дизайна" in page.text
            and "Материал не выпущен" in page.text
        )
        assert "Не добавляйте коммерческие условия" in client.get("/workspace").text


def test_approved_fixture_material_download_uses_same_scope_and_gate(pipeline_env):
    pipeline, _ = configured(pipeline_env)
    job, _ = create(pipeline_env, pipeline)
    drain(pipeline)
    actor = pipeline_env[0][3][20]
    app = create_app(
        WebConfig(
            allow_demo=True,
            pipeline_enabled=True,
            identities=(
                DemoIdentity("20", "Partner", actor.user_id, actor.organization_id),
            ),
        ),
        pipeline.space,
        pipeline_config=pipeline.config,
    )
    with TestClient(app, base_url=ORIGIN, client=("127.0.0.1", 5000)) as client:
        login(client)
        result = client.get("/api/jobs/" + str(job.id) + "/result")
        assert result.status_code == 200, result.text
        response = client.get("/api/jobs/" + str(job.id) + "/download/office")
        assert response.status_code == 200 and response.content.startswith(b"PK")
        assert "attachment" in response.headers["Content-Disposition"]


def test_edit_creates_new_version_and_revokes_old_download(pipeline_env):
    from uuid import uuid4
    from agents.contracts import Draft, Section

    pipeline, _ = configured(pipeline_env)
    job, document_id = create(pipeline_env, pipeline)
    drain(pipeline)
    actor = pipeline_env[0][3][20]
    app = create_app(
        WebConfig(
            allow_demo=True,
            pipeline_enabled=True,
            identities=(
                DemoIdentity("20", "Partner", actor.user_id, actor.organization_id),
            ),
        ),
        pipeline.space,
        pipeline_config=pipeline.config,
    )
    with TestClient(app, base_url=ORIGIN, client=("127.0.0.1", 5000)) as client:
        login(client)
        changed = Draft(
            title="Описание после правок",
            sections=(
                Section(
                    title="Функции", paragraphs=("Учебный шлюз поддерживает два узла.",)
                ),
            ),
        )
        response = client.post(
            f"/api/materials/{document_id}/revise",
            json={"expected_version": 1, "draft": changed.model_dump(mode="json")},
            headers={"Idempotency-Key": uuid4().hex},
        )
        assert response.status_code == 201, response.text
        assert client.get(f"/api/jobs/{job.id}/download/office").status_code == 409
        assert client.get(f"/jobs/{job.id}").status_code == 200
        drain(app.state.pipeline)
        assert (
            client.get("/api/jobs/" + response.json()["id"] + "/result").status_code
            == 200
        )
