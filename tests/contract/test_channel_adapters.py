import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
import httpx, pytest
from fastapi.testclient import TestClient
from core.errors import AccessDenied
from integrations.channels.service import Reply
from integrations.channels.telegram import TelegramAdapter, callback_command
from integrations.channels.max import (
    MaxAPI,
    MaxAdapter,
    clients,
    webhook,
    normalize,
    MaxTransportError,
)


def test_telegram_stays_closed_until_bot_id_verified_and_sends_plain_text():
    service = SimpleNamespace(
        links=SimpleNamespace(check_bot=lambda *a: None),
        handle=lambda *a: Reply(text="<script>not executable</script>"),
        verify_delivery=lambda *a: None,
    )
    adapter = TelegramAdapter(service, 100)
    message = SimpleNamespace(
        from_user=SimpleNamespace(id=777, is_bot=False),
        chat=SimpleNamespace(id=777, type="private"),
        message_id=1,
        text="/help",
        document=None,
        answer=AsyncMock(),
    )
    with pytest.raises(AccessDenied):
        adapter.incoming(message)

    async def run():
        with pytest.raises(AccessDenied):
            await adapter.verify(
                SimpleNamespace(
                    get_me=AsyncMock(return_value=SimpleNamespace(id=101, is_bot=True))
                )
            )
        bot = SimpleNamespace(
            get_me=AsyncMock(return_value=SimpleNamespace(id=100, is_bot=True))
        )
        await adapter.verify(bot)
        await adapter.message(message, bot)

    asyncio.run(run())
    message.answer.assert_awaited_once_with(
        "<script>not executable</script>", parse_mode=None
    )


def test_legacy_or_forged_callbacks_never_become_downloads():
    for value in [
        "get_1",
        "file_id:raw-token",
        "ideco:file:foreign",
        "ideco:tools:00000000-0000-0000-0000-000000000001",
    ]:
        with pytest.raises(ValueError):
            callback_command(value)


def test_max_normalization_uses_callback_actor_not_message_author_and_handles_dialog_peer():
    event = {
        "update_type": "message_callback",
        "callback": {
            "callback_id": "cb",
            "payload": "ideco:status:00000000-0000-0000-0000-000000000001",
            "user": {"user_id": 777, "is_bot": False},
        },
        "message": {
            "sender": {"user_id": 200, "is_bot": True},
            "recipient": {"chat_id": None, "chat_type": "dialog"},
            "body": {"mid": "bot-message"},
        },
    }
    parsed = normalize(event)
    assert (
        parsed.external_user_id == 777
        and parsed.chat_id == 777
        and parsed.destination == "user"
        and parsed.private
    )
    event["message"]["recipient"] = {"chat_id": 999, "chat_type": "chat"}
    assert normalize(event).private is False


def test_max_factory_never_subscribes_and_webhook_requires_secret_and_verified_adapter():
    adapter = SimpleNamespace(dispatch=AsyncMock())
    app = webhook(adapter, "x" * 32)
    with TestClient(app) as client:
        assert client.post("/max/webhook", json={}).status_code == 403
        assert (
            client.post(
                "/max/webhook", json={}, headers={"X-Max-Bot-Api-Secret": "wrong"}
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/max/webhook",
                content=b"x" * 65537,
                headers={"X-Max-Bot-Api-Secret": "x" * 32},
            ).status_code
            == 413
        )
        assert (
            client.post(
                "/max/webhook",
                json={"update_type": "test"},
                headers={"X-Max-Bot-Api-Secret": "x" * 32},
            ).status_code
            == 200
        )
    adapter.dispatch.assert_awaited_once()


def test_max_credentials_not_forwarded_to_storage_and_redirects_refused():
    requests = []

    def respond(request):
        requests.append(request)
        if request.url.path == "/uploads":
            return httpx.Response(200, json={"url": "https://files.example/upload"})
        if request.url.host == "files.example":
            assert "Authorization" not in request.headers
            return httpx.Response(200, json={"token": "test-file-receipt"})
        return httpx.Response(200, json={"success": True})

    async def run():
        platform, storage = clients(
            "test-only-token", transport=httpx.MockTransport(respond)
        )
        async with platform, storage:
            api = MaxAPI(platform, storage, upload_hosts={"files.example"})
            await api.file(777, b"fake fixture", "fixture.docx", lambda: None)

    asyncio.run(run())
    assert len(requests) == 3
    assert requests[0].headers["Authorization"] == "test-only-token"


def test_revocation_after_upload_stops_the_final_max_message():
    calls = []
    checks = []

    def respond(request):
        calls.append(request.url.path)
        return httpx.Response(
            200,
            json=(
                {"url": "https://files.example/upload"}
                if request.url.path == "/uploads"
                else {"token": "fixture"}
            ),
        )

    def revalidate():
        checks.append(True)
        if len(checks) == 2:
            raise AccessDenied()

    async def run():
        platform, storage = clients(
            "test-only-token", transport=httpx.MockTransport(respond)
        )
        async with platform, storage:
            with pytest.raises(AccessDenied):
                await MaxAPI(platform, storage, upload_hosts={"files.example"}).file(
                    777, b"fixture", "a.docx", revalidate
                )

    asyncio.run(run())
    assert calls == ["/uploads", "/upload"]


def test_max_file_hosts_default_deny_and_wrong_bot_identity_cannot_activate():
    service = SimpleNamespace(links=SimpleNamespace(check_bot=lambda *a: None))

    async def run():
        platform, storage = clients(
            "test-only-token",
            transport=httpx.MockTransport(
                lambda r: httpx.Response(200, json={"user_id": 201, "is_bot": True})
            ),
        )
        async with platform, storage:
            api = MaxAPI(platform, storage)
            with pytest.raises(MaxTransportError):
                await api.file(777, b"x", "x.docx", lambda: None)
            adapter = MaxAdapter(service, api, 200)
            with pytest.raises(AccessDenied):
                await adapter.verify()
            assert not adapter.ready

    asyncio.run(run())


@pytest.mark.parametrize("verification", [False, None, 0])
def test_max_tls_verification_cannot_be_disabled(verification):
    with pytest.raises(ValueError):
        clients("test-only-token", verify=verification)


def test_unverified_custom_ssl_context_is_not_accepted():
    import ssl

    with pytest.raises(ValueError):
        clients("test-only-token", verify=ssl._create_unverified_context())


def test_telegram_error_boundary_never_logs_update_or_link_secrets(caplog):
    service = SimpleNamespace(links=SimpleNamespace(check_bot=lambda *a: None))
    router = TelegramAdapter(service, 100).router()
    error = SimpleNamespace(
        exception=RuntimeError("sensitive-fixture"),
        update={"text": "/link private-fixture"},
    )
    assert asyncio.run(router.errors.handlers[0].callback(error)) is True
    assert (
        "sensitive-fixture" not in caplog.text and "private-fixture" not in caplog.text
    )
