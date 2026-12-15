from uuid import uuid4
import pytest, psycopg
from integrations.channels.identity import Links
from core.errors import AccessDenied
from core.jobs.runtime import JobConflict
from web.service import Workspace

from tests.postgres.test_pipeline import pipeline_env

pytestmark = pytest.mark.postgres


@pytest.fixture
def links(system):
    return Links(Workspace(system[1], system[2]), {"telegram": 100, "max": 200})


def test_link_is_single_use_bound_to_bot_channel_and_expected_sender(system, links):
    actor = system[3][20]
    challenge = links.challenge(actor, "telegram", 777)
    for channel, bot, user in [
        ("max", 200, 777),
        ("telegram", 101, 777),
        ("telegram", 100, 778),
    ]:
        with pytest.raises(AccessDenied):
            links.consume(channel, bot, user, challenge["token"])
    assert links.consume("telegram", 100, 777, challenge["token"]) == actor
    with pytest.raises(AccessDenied):
        links.consume("telegram", 100, 777, challenge["token"])
    with pytest.raises(AccessDenied):
        links.resolve("max", 200, 777)
    assert links.resolve("telegram", 100, 777) == actor


def test_same_external_id_on_two_platforms_is_not_same_principal(system, links):
    for actor, channel, bot in [
        (system[3][20], "telegram", 100),
        (system[3][30], "max", 200),
    ]:
        c = links.challenge(actor, channel, 777)
        links.consume(channel, bot, 777, c["token"])
    assert links.resolve("telegram", 100, 777) == system[3][20]
    assert links.resolve("max", 200, 777) == system[3][30]


def test_link_cannot_be_stolen_and_membership_or_unlink_revokes_it(system, links):
    c = links.challenge(system[3][20], "telegram", 777)
    links.consume("telegram", 100, 777, c["token"])
    c = links.challenge(system[3][21], "telegram", 777)
    with pytest.raises(AccessDenied):
        links.consume("telegram", 100, 777, c["token"])
    links.unlink(system[3][20], "telegram")
    with pytest.raises(AccessDenied):
        links.resolve("telegram", 100, 777)
    links.consume("telegram", 100, 777, c["token"])
    with psycopg.connect(system[0], autocommit=True) as db:
        db.execute(
            "UPDATE ideco.memberships SET active=false WHERE user_id=%s",
            (system[3][21].user_id,),
        )
    with pytest.raises(AccessDenied):
        links.resolve("telegram", 100, 777)


def test_expired_challenge_and_app_raw_challenge_access_are_denied(system, links):
    c = links.challenge(system[3][20], "telegram", 777)
    with psycopg.connect(system[0], autocommit=True) as db:
        db.execute(
            "UPDATE ideco.channel_challenges SET expires_at=clock_timestamp()-interval '1 second'"
        )
    with pytest.raises(AccessDenied):
        links.consume("telegram", 100, 777, c["token"])
    with system[2].session(system[3][20]) as db:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            db.execute("SELECT * FROM ideco.channel_challenges")


def bind(links, actor, channel, bot, external):
    c = links.challenge(actor, channel, external)
    links.consume(channel, bot, external, c["token"])


def test_channel_jobs_share_scope_are_idempotent_and_group_requests_never_create(
    system,
):
    from core.pipeline.engine import Pipeline
    from integrations.channels.service import ChannelService, Context, Incoming

    space = Workspace(system[1], system[2])
    service = ChannelService(Pipeline(space), {"telegram": 100, "max": 200})
    actor = system[3][20]
    for c, b in [("telegram", 100), ("max", 200)]:
        bind(service.links, actor, c, b, 777)
    tg = Context(channel="telegram", bot_id=100)
    mx = Context(channel="max", bot_id=200)
    msg = Incoming(
        external_user_id=777,
        chat_id=777,
        private=True,
        event_id="one",
        text="/new Учебный материал",
    )
    first = service.handle(tg, msg)
    assert service.handle(tg, msg).job_id == first.job_id
    assert (
        service.handle(
            mx, msg.model_copy(update={"text": "/status " + str(first.job_id)})
        ).job_id
        == first.job_id
    )
    with pytest.raises(JobConflict):
        service.handle(tg, msg.model_copy(update={"text": "/new Изменённый повтор"}))
    group = service.handle(
        tg, msg.model_copy(update={"private": False, "event_id": "group"})
    )
    assert group.job_id is None
    assert len(space.jobs(actor)) == 1
    service.links.unlink(actor, "telegram")
    with pytest.raises(AccessDenied):
        service.verify_delivery(tg, msg, first)


def test_foreign_callbacks_and_unlinked_messages_cannot_read_or_cancel_jobs(system):
    from core.pipeline.engine import Pipeline
    from integrations.channels.service import ChannelService, Context, Incoming

    service = ChannelService(
        Pipeline(Workspace(system[1], system[2])), {"telegram": 100}
    )
    bind(service.links, system[3][20], "telegram", 100, 777)
    bind(service.links, system[3][30], "telegram", 100, 888)
    ctx = Context(channel="telegram", bot_id=100)
    msg = Incoming(
        external_user_id=777,
        chat_id=777,
        private=True,
        event_id="create",
        text="/new Материал",
    )
    job = service.handle(ctx, msg).job_id
    for command in ["/status", "/file", "/cancel", "/checks"]:
        with pytest.raises(AccessDenied):
            service.handle(
                ctx,
                msg.model_copy(
                    update={"external_user_id": 888, "text": command + " " + str(job)}
                ),
            )
    assert service.space.queue.get(system[3][20], job).status.value == "queued"


def test_cross_channel_web_release_and_revoke_with_only_fake_provider(pipeline_env):
    from integrations.channels.service import ChannelService, Context, Incoming
    from tests.postgres.test_pipeline import configured, drain
    from web.app import create_app
    from web.config import WebConfig, DemoIdentity
    from fastapi.testclient import TestClient
    from tests.postgres.test_web import ORIGIN, login

    pipeline, provider = configured(pipeline_env)
    service = ChannelService(pipeline, {"telegram": 100, "max": 200})
    actor = pipeline_env[0][3][20]
    for channel, bot in [("telegram", 100), ("max", 200)]:
        bind(service.links, actor, channel, bot, 777)
    tg = Context(channel="telegram", bot_id=100)
    mx = Context(channel="max", bot_id=200)
    msg = Incoming(
        external_user_id=777,
        chat_id=777,
        private=True,
        event_id="e2e",
        text="/new Учебный шлюз",
    )
    job_id = service.handle(tg, msg).job_id
    drain(pipeline)
    response = service.handle(
        mx, msg.model_copy(update={"text": "/file " + str(job_id)})
    )
    assert response.data.startswith(b"PK") and provider.calls == 3
    service.verify_delivery(mx, msg, response)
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
        assert client.get("/api/jobs/" + str(job_id) + "/result").status_code == 200
        with psycopg.connect(pipeline_env[0][0], autocommit=True) as db:
            db.execute(
                "UPDATE ideco.memberships SET active=false WHERE user_id=%s",
                (actor.user_id,),
            )
        assert client.get("/api/jobs/" + str(job_id) + "/result").status_code == 401
    for ctx in [tg, mx]:
        with pytest.raises(AccessDenied):
            service.verify_delivery(ctx, msg, response)
    assert provider.calls == 3


def test_local_web_challenge_uses_configured_bot_and_never_activates_a_transport(
    system,
):
    from fastapi.testclient import TestClient
    from web.app import create_app
    from web.config import WebConfig, DemoIdentity
    from tests.postgres.test_web import ORIGIN, login

    actor = system[3][20]
    app = create_app(
        WebConfig(
            allow_demo=True,
            identities=(
                DemoIdentity("20", "Partner", actor.user_id, actor.organization_id),
            ),
            channel_bots=(("telegram", 100),),
        ),
        Workspace(system[1], system[2]),
    )
    with TestClient(app, base_url=ORIGIN, client=("127.0.0.1", 5000)) as client:
        login(client)
        result = client.post(
            "/api/channels/challenge",
            json={"channel": "telegram", "expected_external_user_id": 777},
        )
        assert result.status_code == 201, result.text
        assert result.json()["bot_id"] == 100
        assert (
            client.post(
                "/api/channels/challenge",
                json={"channel": "max", "expected_external_user_id": 777},
            ).status_code
            == 422
        )
        assert client.get("/channels").status_code == 200
        assert client.get("/api/methodology").status_code == 404


def test_local_methodology_page_and_proposal_are_available_without_agent_credentials(
    system,
):
    from fastapi.testclient import TestClient
    from web.app import create_app
    from web.config import WebConfig, DemoIdentity
    from tests.postgres.test_web import ORIGIN

    actor = system[3][10]
    app = create_app(
        WebConfig(
            allow_demo=True,
            identities=(
                DemoIdentity(
                    "employee", "Employee", actor.user_id, actor.organization_id
                ),
            ),
        ),
        Workspace(system[1], system[2]),
    )
    with TestClient(app, base_url=ORIGIN, client=("127.0.0.1", 5000)) as client:
        response = client.post(
            "/api/demo/login", json={"identity": "employee"}, headers={"Origin": ORIGIN}
        )
        client.headers.update(
            {"Origin": ORIGIN, "X-CSRF-Token": response.json()["csrf_token"]}
        )
        result = client.post(
            "/api/methodology",
            json={
                "stage": "fact",
                "version": "draft",
                "instructions": "Synthetic bounded instruction for owner review.",
            },
        )
        assert result.status_code == 201, result.text
        assert client.get("/methodology").status_code == 200
        assert client.get("/api/methodology/" + result.json()["id"]).status_code == 200
        assert (
            client.post(
                "/api/methodology/" + result.json()["id"] + "/approve",
                json={
                    "expected_hash": result.json()["content_hash"],
                    "approval_ref": "self",
                    "evaluation_ref": "self",
                },
            ).status_code
            == 404
        )


def test_channel_rate_limit_is_shared_across_platforms(system):
    from core.pipeline.engine import Pipeline
    from integrations.channels.service import ChannelService, Context, Incoming

    service = ChannelService(
        Pipeline(Workspace(system[1], system[2])), {"telegram": 100, "max": 200}
    )
    for c, b in [("telegram", 100), ("max", 200)]:
        bind(service.links, system[3][20], c, b, 777)
    for i in range(5):
        c, b = ("telegram", 100) if i % 2 else ("max", 200)
        service.handle(
            Context(channel=c, bot_id=b),
            Incoming(
                external_user_id=777,
                chat_id=777,
                private=True,
                event_id=str(i),
                text="/new Учебный материал",
            ),
        )
    with pytest.raises(JobConflict):
        service.handle(
            Context(channel="telegram", bot_id=100),
            Incoming(
                external_user_id=777,
                chat_id=777,
                private=True,
                event_id="over-limit",
                text="/new Учебный материал",
            ),
        )
    assert len(service.space.jobs(system[3][20])) == 5


def test_outline_snapshot_is_idempotent_private_and_cannot_publish_sources(system):
    from integrations.outline.client import Snapshot, Document, quarantine_snapshot

    snap = Snapshot(
        "synthetic",
        (str(__import__("uuid").UUID(int=1)),),
        (
            Document(
                "synthetic-id",
                "collection",
                "v1",
                "Title",
                "Unapproved body",
                "available",
            ),
        ),
        True,
    )
    space = Workspace(system[1], system[2])
    first = quarantine_snapshot(space, system[3][12], snap)
    assert first["published"] is False
    assert quarantine_snapshot(space, system[3][12], snap)["id"] == first["id"]
    with pytest.raises(AccessDenied):
        quarantine_snapshot(space, system[3][20], snap)
    with system[2].session(system[3][12]) as db:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            db.execute("SELECT documents FROM ideco.outline_snapshots")
