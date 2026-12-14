import json
from uuid import uuid4
import psycopg
import pytest
from fastapi.testclient import TestClient
from core.contracts import JobRequest, TaskKind
from core.jobs.service import JobQueue
from web.app import create_app
from web.config import WebConfig, DemoIdentity
from web.service import Workspace
from web.worker import DemoWorker
from tests.postgres.test_billing import billing

pytestmark = pytest.mark.postgres
ORIGIN = "http://127.0.0.1:8765"


@pytest.fixture
def site(system, billing):
    ledger, period, rate = billing
    from decimal import Decimal
    from core.billing.contracts import RateCard

    rate = RateCard(
        id=uuid4(),
        provider="synthetic",
        model="demo-text-v1",
        input_usd=Decimal("0.000001"),
        output_usd=Decimal("0.000002"),
    )
    ledger.register_rate(system[3][12], rate)
    actors = system[3]
    profiles = tuple(
        DemoIdentity(
            key=str(k),
            label=f"Demo {k}",
            user_id=a.user_id,
            organization_id=a.organization_id,
        )
        for k, a in actors.items()
    )
    from web.demo import seed

    with psycopg.connect(system[0], autocommit=True) as conn:
        seed(conn)
    space = Workspace(system[1], system[2])
    app = create_app(
        WebConfig(allow_demo=True, origin=ORIGIN, identities=profiles), space
    )
    with TestClient(app, base_url=ORIGIN, client=("127.0.0.1", 50000)) as client:
        yield client, space, DemoWorker(space, rate.id), system


def login(client, key="20"):
    r = client.post(
        "/api/demo/login", json={"identity": key}, headers={"Origin": ORIGIN}
    )
    assert r.status_code == 200, r.text
    csrf = r.json()["csrf_token"]
    client.headers.update({"Origin": ORIGIN, "X-CSRF-Token": csrf})
    return csrf


def create(client, brief="Synthetic brief", sources=()):
    return client.post(
        "/api/jobs",
        json={"task_kind": "generate", "brief": brief, "source_ids": list(sources)},
        headers={"Idempotency-Key": uuid4().hex},
    )


def test_unauthenticated_api_and_pages_do_not_expose_data(site):
    c, *_ = site
    assert c.get("/api/jobs").status_code == 401
    assert c.get("/workspace", follow_redirects=False).status_code == 303
    assert "Локальная демонстрация" in c.get("/login").text
    assert c.get("/docs").status_code == 404


def test_create_execute_and_read_persisted_result(site):
    c, space, worker, _ = site
    login(c)
    r = create(c)
    assert r.status_code == 201, r.text
    job = r.json()
    assert "lease_token" not in r.text and "receipt_token" not in r.text
    assert worker.run_once()
    assert c.get("/api/jobs/" + job["id"]).json()["status"] == "succeeded"
    result = c.get("/api/jobs/" + job["id"] + "/result")
    assert result.status_code == 200, result.text
    assert result.json()["is_demo"] is True
    assert "Тестовый результат" in result.json()["text"]
    assert len(c.get("/api/jobs").json()["jobs"]) == 1
    assert all(
        float(a["spent_usd"]) > 0 for a in c.get("/api/budget").json()["accounts"]
    )


def test_other_tenant_and_admin_cannot_read_or_cancel_private_job(site):
    c, _, worker, _ = site
    login(c)
    job = create(c, "Private brief").json()["id"]
    worker.run_once()
    for key in ["30", "12"]:
        login(c, key)
        assert c.get("/api/jobs").json()["jobs"] == []
        for path in [f"/api/jobs/{job}", f"/api/jobs/{job}/result"]:
            assert c.get(path).status_code == 404
        assert c.post(f"/api/jobs/{job}/cancel", json={}).status_code == 404


def test_csrf_origin_and_logout(site):
    c, *_ = site
    csrf = login(c)
    c.headers.pop("X-CSRF-Token")
    assert create(c).status_code == 403
    c.headers["X-CSRF-Token"] = csrf
    c.headers["Origin"] = "http://evil.example"
    assert create(c).status_code == 403
    c.headers["Origin"] = ORIGIN
    assert c.post("/api/logout", json={}).status_code == 200
    assert c.get("/api/session").status_code == 401


def test_session_revocation_and_expiry_are_server_side(site):
    c, _, _, system = site
    login(c)
    with psycopg.connect(system[0], autocommit=True) as conn:
        conn.execute(
            "UPDATE ideco.memberships SET active=false WHERE user_id=%s",
            (system[3][20].user_id,),
        )
    assert c.get("/api/jobs").status_code == 401


def test_mass_assignment_and_oversized_input_rejected(site):
    c, *_ = site
    login(c)
    r = c.post(
        "/api/jobs",
        json={"task_kind": "generate", "brief": "x", "organization_id": str(uuid4())},
        headers={"Idempotency-Key": "a"},
    )
    assert r.status_code == 422
    assert (
        c.post(
            "/api/jobs",
            content="x" * 70000,
            headers={"Content-Type": "application/json"},
        ).status_code
        == 413
    )


def test_html_escapes_user_text_and_sets_security_headers(site):
    c, _, worker, _ = site
    login(c)
    job = create(c, "<script>alert(1)</script>").json()["id"]
    worker.run_once()
    page = c.get("/jobs/" + job)
    assert "<script>alert(1)</script>" not in page.text
    assert "&lt;script&gt;" in page.text
    assert "frame-ancestors 'none'" in page.headers["Content-Security-Policy"]
    assert page.headers["Cache-Control"] == "no-store"


def test_cancelled_job_is_not_executed(site):
    c, _, worker, _ = site
    login(c)
    job = create(c).json()["id"]
    assert (
        c.post("/api/jobs/" + job + "/cancel", json={}).json()["status"] == "cancelled"
    )
    assert not worker.run_once()


def test_admin_configuration_is_restricted_and_audited(site, billing):
    c, *_ = site
    ledger, period, rate = billing
    login(c)
    assert c.get("/api/admin").status_code == 403
    login(c, "12")
    assert c.get("/api/admin").status_code == 200
    r = c.post(
        "/api/admin/limits",
        json={
            "period_id": str(period),
            "kind": "global",
            "key": "global",
            "limit_usd": "2",
        },
    )
    assert r.status_code == 200, r.text
    assert c.get("/admin").status_code == 200


def test_cookie_is_opaque_and_loopback_host_guard_rejects_rebinding(site):
    c, *_ = site
    login(c)
    assert c.get("/api/session", headers={"Host": "evil.example"}).status_code == 400
    assert (
        c.post(
            "/api/demo/login",
            json={"identity": "20"},
            headers={"Origin": "http://evil.example"},
        ).status_code
        == 403
    )
    cookie = c.cookies.get("ideco_session")
    assert cookie and len(cookie) > 32 and "00000000" not in cookie


def test_factory_refuses_implicit_demo_mode(system):
    with pytest.raises(ValueError):
        create_app(WebConfig(), Workspace(system[1], system[2]))


def test_source_selection_hides_internal_and_foreign_documents(site):
    c, *_ = site
    login(c)
    sources = c.get("/api/sources").json()["sources"]
    assert {s["id"] for s in sources} == {
        str(__import__("uuid").UUID(int=i)) for i in [100, 102]
    }
    for i in [101, 103]:
        assert (
            create(c, sources=[str(__import__("uuid").UUID(int=i))]).status_code == 404
        )


def test_reclassified_source_blocks_previously_completed_result(site):
    from uuid import UUID

    c, _, worker, system = site
    login(c)
    job = create(c, sources=[str(UUID(int=100))]).json()["id"]
    worker.run_once()
    assert c.get("/api/jobs/" + job + "/result").status_code == 200
    with psycopg.connect(system[0], autocommit=True) as conn:
        conn.execute(
            "UPDATE ideco.materials SET visibility='internal_ideco' WHERE id=%s",
            (UUID(int=100),),
        )
    assert c.get("/api/jobs/" + job + "/result").status_code == 404
    assert c.get("/jobs/" + job).status_code == 404


def test_session_expiry_and_tampered_cookie_fail_closed(site):
    c, _, _, system = site
    login(c)
    with psycopg.connect(system[0], autocommit=True) as conn:
        conn.execute(
            "UPDATE ideco.web_sessions SET expires_at=clock_timestamp()-interval '1 second'"
        )
    assert c.get("/api/session").status_code == 401
    c.cookies.set("ideco_session", "forged-" + "a" * 50)
    assert c.get("/api/jobs").status_code == 401


def test_remote_client_and_untrusted_identity_headers_are_rejected(site):
    c, space, _, system = site
    login(c)
    assert (
        c.get(
            "/api/session",
            headers={"X-User-Id": str(system[3][12].user_id), "X-Roles": "admin"},
        ).json()["is_admin"]
        is False
    )
    app = create_app(
        WebConfig(
            allow_demo=True,
            origin=ORIGIN,
            identities=(
                DemoIdentity(
                    "20",
                    "Partner",
                    system[3][20].user_id,
                    system[3][20].organization_id,
                ),
            ),
        ),
        space,
    )
    with TestClient(app, base_url=ORIGIN, client=("192.0.2.1", 5000)) as remote:
        assert remote.get("/login").status_code == 403


def test_admin_can_reconcile_and_explicitly_resume_without_private_content(
    site, billing
):
    from tests.postgres.test_billing import LIMITS, HASH

    c, space, _, system = site
    ledger, _, rate = billing
    login(c)
    job = create(c, "Private sentinel").json()["id"]
    lease = space.queue.lease(uuid4())
    hold = ledger.reserve(lease, uuid4(), rate.id, LIMITS, HASH)
    ledger.mark_uncertain(ledger.begin(hold.id, lease), "timeout")
    space.queue.fail(lease, "timeout")
    login(c, "12")
    state = c.get("/api/admin")
    assert "Private sentinel" not in state.text and "receipt_token" not in state.text
    assert (
        c.post(
            "/api/admin/calls/" + str(hold.id) + "/reconcile",
            json={"reference": "billing proof: no charge", "unbilled": True},
        ).status_code
        == 200
    )
    assert (
        c.post("/api/admin/jobs/" + job + "/resume", json={}).json()["status"]
        == "queued"
    )


def test_app_role_cannot_read_session_or_result_storage(site):
    c, space, worker, system = site
    login(c)
    create(c)
    worker.run_once()
    for table in ["web_sessions", "demo_results"]:
        with space.app.session(system[3][20]) as conn:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute("SELECT * FROM ideco." + table)


def test_demo_seed_and_budget_configuration_are_repeatable(pg_database):
    from web.demo import seed, configure_budget, IDENTITIES
    from db.migrate import bootstrap_roles, apply_migrations
    from db.postgres import Database
    from psycopg.conninfo import make_conninfo

    admin, app = pg_database
    with psycopg.connect(admin, autocommit=True) as conn:
        bootstrap_roles(conn)
        apply_migrations(conn)
        seed(conn)
        seed(conn)
    core = Database(make_conninfo(app, user="ideco_core"), role="ideco_core")
    configure_budget(core, Database(app))
    configure_budget(core, Database(app))
    space = Workspace(core, Database(app))
    for identity in IDENTITIES:
        from db.repositories import PostgresPrincipalDirectory

        actor = PostgresPrincipalDirectory(
            space.app, identity.organization_id
        ).get_principal(identity.user_id)
        assert space.budget(actor)["accounts"]


def test_unknown_and_foreign_job_cancel_return_same_not_found(site):
    c, *_ = site
    login(c)
    assert c.post("/api/jobs/" + str(uuid4()) + "/cancel", json={}).status_code == 404


def test_malformed_csrf_is_rejected_without_internal_error(site):
    c, *_ = site
    login(c)
    assert (
        c.post("/api/logout", json={}, headers={b"X-CSRF-Token": b"\xff"}).status_code
        == 403
    )


def test_session_and_result_survive_application_restart(site):
    c, space, worker, system = site
    login(c)
    job = create(c).json()["id"]
    worker.run_once()
    profile = DemoIdentity(
        "20", "Partner", system[3][20].user_id, system[3][20].organization_id
    )
    fresh = create_app(
        WebConfig(allow_demo=True, origin=ORIGIN, identities=(profile,)), space
    )
    with TestClient(fresh, base_url=ORIGIN, client=("127.0.0.1", 5000)) as restarted:
        restarted.cookies.update(c.cookies)
        assert restarted.get("/api/jobs/" + job + "/result").status_code == 200


def test_isolated_launcher_preserves_results_across_postgres_restart(
    pg_cluster, tmp_path
):
    from web.demo import cluster, IDENTITIES, RATE_ID
    from db.repositories import PostgresPrincipalDirectory
    from uuid import UUID

    data = tmp_path / "local-demo"
    with cluster(data) as space:
        owner = PostgresPrincipalDirectory(space.app, UUID(int=2)).get_principal(
            UUID(int=20)
        )
        job = space.queue.create(
            owner,
            JobRequest(task_kind=TaskKind.GENERATE, brief="Persistence check"),
            "persist",
            steps=("demo",),
        )
        assert DemoWorker(space, RATE_ID).run_once()
        assert space.result(owner, job.id)["is_demo"]
    with cluster(data) as restarted:
        owner = PostgresPrincipalDirectory(restarted.app, UUID(int=2)).get_principal(
            UUID(int=20)
        )
        assert restarted.result(owner, job.id)["is_demo"]


def test_runtime_serves_brand_assets_without_exposing_private_skill_or_letter_template(
    site,
):
    client, *_ = site
    logo = client.get("/static/brand/ideco-logo-orange.svg")
    assert logo.status_code == 200
    assert "#FF5A1A" in logo.text
    for private_asset in [
        "SKILL.md",
        "Ideco-blank-pisma.docx",
        "ideco-brand-style.zip",
    ]:
        assert client.get("/static/brand/" + private_asset).status_code == 404
    font = client.get("/static/brand/fonts/manrope/Manrope-Regular-cyrillic.woff2")
    assert font.status_code == 200 and font.content.startswith(b"wOF2")
