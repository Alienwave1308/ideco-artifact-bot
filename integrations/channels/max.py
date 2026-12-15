"""Prepared MAX transport/webhook factory. No subscriptions or live startup on import."""

import ssl

import asyncio, json, re
from hmac import compare_digest
from urllib.parse import urlsplit
from uuid import UUID
import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from core.errors import AccessDenied
from core.jobs.runtime import JobConflict
from core.pipeline.engine import ReleaseBlocked
from core.pipeline.guards import UnsafeInput
from integrations.channels.service import Context, Incoming
from integrations.channels.telegram import callback_command, SAFE_ERROR

API_ORIGIN = "https://platform-api2.max.ru"


class MaxTransportError(RuntimeError):
    pass


def clients(token, *, verify=True, transport=None):
    if (
        not isinstance(token, str)
        or not token.strip()
        or "\n" in token
        or not (
            verify is True
            or isinstance(verify, ssl.SSLContext)
            and verify.check_hostname
            and verify.verify_mode == ssl.CERT_REQUIRED
        )
    ):
        raise ValueError("Explicit credential and TLS verification required")
    # Separate upload client never inherits the platform Authorization header.
    return (
        httpx.AsyncClient(
            base_url=API_ORIGIN,
            headers={"Authorization": token},
            timeout=15,
            follow_redirects=False,
            trust_env=False,
            verify=verify,
            transport=transport,
        ),
        httpx.AsyncClient(
            timeout=20,
            follow_redirects=False,
            trust_env=False,
            verify=verify,
            transport=transport,
        ),
    )


class MaxAPI:
    def __init__(self, client, upload_client, *, upload_hosts=()):
        if (
            str(client.base_url).rstrip("/") != API_ORIGIN
            or client.follow_redirects
            or upload_client.follow_redirects
            or upload_client.headers.get("Authorization")
        ):
            raise ValueError("Pinned MAX origin required")
        if any(not re.fullmatch("[a-z0-9.-]+", host) for host in upload_hosts):
            raise ValueError("Exact approved hosts required")
        self.client, self.upload_client, self.upload_hosts = (
            client,
            upload_client,
            frozenset(upload_hosts),
        )

    async def request(self, method, path, **kwargs):
        if path not in {"/me", "/messages", "/uploads", "/answers"}:
            raise ValueError("Unknown API capability")
        try:
            async with self.client.stream(method, path, **kwargs) as response:
                if not 200 <= response.status_code < 300:
                    raise MaxTransportError("max_api_unavailable")
                data = bytearray()
                async for part in response.aiter_bytes():
                    data.extend(part)
                    if len(data) > 1000000:
                        raise MaxTransportError("max_response_too_large")
                return json.loads(data)
        except (httpx.HTTPError, ValueError):
            raise MaxTransportError("max_api_unavailable") from None

    async def text(self, chat_id, text, *, destination="chat"):
        if len(text) > 3500:
            raise ValueError("Bounded channel text required")
        await self.request(
            "POST",
            "/messages",
            params={"user_id" if destination == "user" else "chat_id": chat_id},
            json={"text": text},
        )

    async def file(self, chat_id, data, filename, revalidate, *, destination="chat"):
        if not self.upload_hosts:
            raise MaxTransportError("upload_hosts_not_approved")
        metadata = await self.request("POST", "/uploads", params={"type": "file"})
        url = metadata.get("url", "")
        parsed = urlsplit(url)
        if (
            parsed.scheme != "https"
            or parsed.hostname not in self.upload_hosts
            or parsed.username
            or parsed.password
            or parsed.fragment
            or parsed.port not in {None, 443}
        ):
            raise MaxTransportError("unsafe_upload_origin")
        await asyncio.to_thread(revalidate)
        try:
            response = await self.upload_client.post(
                url, files={"data": (filename, data, "application/octet-stream")}
            )
            if response.status_code != 200 or len(response.content) > 1000000:
                raise MaxTransportError("max_upload_unavailable")
            token = response.json().get("token") or metadata.get("token")
        except (httpx.HTTPError, ValueError):
            raise MaxTransportError("max_upload_unavailable") from None
        if not isinstance(token, str) or not 1 <= len(token) <= 5000:
            raise MaxTransportError("invalid_upload_receipt")
        await asyncio.to_thread(revalidate)
        await self.request(
            "POST",
            "/messages",
            params={"user_id" if destination == "user" else "chat_id": chat_id},
            json={"attachments": [{"type": "file", "payload": {"token": token}}]},
        )


def normalize(update):
    kind = update.get("update_type")
    message = update.get("message") or {}
    recipient = message.get("recipient") or {}
    body = message.get("body") or {}
    if kind == "message_created":
        sender = message.get("sender") or {}
        text = body.get("text") or ""
        event_id = "message:" + str(body.get("mid") or "")
    elif kind == "message_callback":
        callback = update.get("callback") or {}
        sender = callback.get("user") or {}
        text = callback_command(callback.get("payload"))
        event_id = "callback:" + str(callback.get("callback_id") or "")
    else:
        return None
    if sender.get("is_bot") is not False or event_id.endswith(":"):
        raise ValueError("Trusted sender and event ID required")
    private = recipient.get("chat_type") == "dialog"
    chat_id = recipient.get("chat_id")
    destination = "chat"
    if chat_id is None and private:
        chat_id = sender["user_id"]
        destination = "user"
    return Incoming(
        external_user_id=sender["user_id"],
        chat_id=chat_id,
        private=private,
        destination=destination,
        event_id=event_id,
        text=text,
    )


class MaxAdapter:
    def __init__(self, service, api, expected_bot_id):
        self.service, self.api, self.ctx, self.ready = (
            service,
            api,
            Context(channel="max", bot_id=expected_bot_id),
            False,
        )
        service.links.check_bot("max", expected_bot_id)

    async def verify(self):
        self.ready = False
        profile = await self.api.request("GET", "/me")
        if (
            type(profile.get("user_id")) is not int
            or profile.get("user_id") != self.ctx.bot_id
            or profile.get("is_bot") is not True
        ):
            raise AccessDenied("bot_identity_mismatch")
        self.ready = True

    async def dispatch(self, update):
        if not self.ready:
            raise AccessDenied("bot_not_verified")
        event = normalize(update)
        if event is None:
            return
        try:
            if (update.get("message", {}).get("body") or {}).get("attachments"):
                await asyncio.to_thread(self.service.actor, self.ctx, event)
                await self.api.text(
                    event.chat_id,
                    "Загрузите файл через приватный веб-интерфейс; произвольные ссылки из вложений не скачиваются.",
                    destination=event.destination,
                )
                return
            reply = await asyncio.to_thread(self.service.handle, self.ctx, event)
            check = lambda: self.service.verify_delivery(self.ctx, event, reply)
            await asyncio.to_thread(check)
            if reply.data is not None:
                await self.api.file(
                    event.chat_id,
                    reply.data,
                    reply.filename,
                    check,
                    destination=event.destination,
                )
            else:
                await self.api.text(
                    event.chat_id, reply.text, destination=event.destination
                )
        except (AccessDenied, JobConflict, ReleaseBlocked, UnsafeInput, ValueError):
            await self.api.text(
                event.chat_id, SAFE_ERROR, destination=event.destination
            )


def webhook(adapter, secret):
    if not isinstance(secret, str) or not re.fullmatch("[A-Za-z0-9_-]{32,256}", secret):
        raise ValueError("Explicit strong webhook secret required")
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @app.post("/max/webhook")
    async def handle(request: Request):
        submitted = request.headers.get("x-max-bot-api-secret", "")
        if not submitted.isascii() or not compare_digest(submitted, secret):
            return JSONResponse({"detail": "Denied"}, status_code=403)
        data = bytearray()
        async for part in request.stream():
            data.extend(part)
            if len(data) > 65536:
                return JSONResponse({"detail": "Too large"}, status_code=413)
        try:
            update = json.loads(data)
            if not isinstance(update, dict):
                raise ValueError("Object required")
            await adapter.dispatch(update)
        except (ValueError, KeyError, AccessDenied):
            return JSONResponse({"detail": "Invalid event"}, status_code=422)
        except Exception:
            return JSONResponse({"detail": "Temporarily unavailable"}, status_code=503)
        return {"ok": True}

    return app
