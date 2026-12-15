"""Opaque server sessions and an ASGI boundary for the local demonstrator."""

from hashlib import sha256
from hmac import compare_digest
from ipaddress import ip_address
import secrets
from fastapi import HTTPException
from starlette.responses import JSONResponse
from core.coordination import transaction, require_actor, current_principal
from core.errors import AccessDenied

COOKIE = "ideco_session"


class Sessions:
    def __init__(self, database):
        self.db = database

    def create(self, identity, old_token=None):
        token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        with transaction(self.db) as conn:
            actor = current_principal(conn, identity.user_id, identity.organization_id)
            if actor is None:
                raise HTTPException(401, "Вход недоступен")
            require_actor(conn, actor)
            if old_token:
                self._expire(conn, old_token)
            # Bound demo session accumulation without deleting audit/history records.
            conn.execute(
                "UPDATE ideco.web_sessions SET expires_at=clock_timestamp() WHERE user_id=%s AND organization_id=%s",
                (actor.user_id, actor.organization_id),
            )
            conn.execute(
                """INSERT INTO ideco.web_sessions(token_hash,user_id,organization_id,authz_version,csrf_token,expires_at)
                VALUES (%s,%s,%s,%s,%s,clock_timestamp()+interval '1 hour')""",
                (
                    sha256(token.encode()).hexdigest(),
                    actor.user_id,
                    actor.organization_id,
                    actor.authz_version,
                    csrf,
                ),
            )
        return token, csrf, actor

    def resolve(self, request, *, csrf=True):
        token = request.cookies.get(COOKIE, "")
        if not 30 <= len(token) <= 128:
            raise HTTPException(401, "Сессия истекла. Войдите снова.")
        with transaction(self.db) as conn:
            row = conn.execute(
                "SELECT * FROM ideco.web_sessions WHERE token_hash=%s AND expires_at>clock_timestamp()",
                (sha256(token.encode()).hexdigest(),),
            ).fetchone()
            if row is None:
                raise HTTPException(401, "Сессия истекла. Войдите снова.")
            actor = current_principal(conn, row["user_id"], row["organization_id"])
            if actor is None or actor.authz_version != row["authz_version"]:
                raise HTTPException(401, "Права доступа изменились. Войдите снова.")
            try:
                require_actor(conn, actor)
            except AccessDenied:
                raise HTTPException(401, "Вход недоступен") from None
        submitted = request.headers.get("x-csrf-token", "")
        if (
            csrf
            and request.method not in {"GET", "HEAD", "OPTIONS"}
            and (
                not submitted.isascii()
                or not compare_digest(submitted, row["csrf_token"])
            )
        ):
            raise HTTPException(403, "Обновите страницу и повторите действие.")
        request.state.actor = actor
        request.state.csrf = row["csrf_token"]
        return actor

    @staticmethod
    def _expire(conn, token):
        conn.execute(
            "UPDATE ideco.web_sessions SET expires_at=clock_timestamp() WHERE token_hash=%s",
            (sha256(token.encode()).hexdigest(),),
        )

    def logout(self, request):
        with transaction(self.db) as conn:
            self._expire(conn, request.cookies.get(COOKIE, ""))


class LocalBoundary:
    def __init__(self, app, origin):
        self.app, self.origin = app, origin

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = {k.lower(): v.decode("latin1") for k, v in scope.get("headers", [])}

        async def reject(status, message):
            await JSONResponse(
                {"detail": message},
                status_code=status,
                headers={"Cache-Control": "no-store"},
            )(scope, receive, send)

        try:
            local = ip_address(scope.get("client", ("", 0))[0]).is_loopback
        except ValueError:
            local = False
        if not local:
            return await reject(403, "Демонстрация доступна только на этом компьютере.")
        if scope["method"] not in {"GET", "HEAD", "OPTIONS"}:
            if headers.get(b"origin") != self.origin:
                return await reject(403, "Недопустимый источник запроса.")
            is_upload = (
                scope["method"] == "POST" and scope.get("path") == "/api/uploads"
            )
            if (
                not is_upload
                and headers.get(b"content-type", "").split(";")[0] != "application/json"
            ):
                return await reject(415, "Требуется JSON.")
        limit = (
            5000000
            if scope["method"] == "POST" and scope.get("path") == "/api/uploads"
            else 65536
        )
        body = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            body.extend(message.get("body", b""))
            if len(body) > limit:
                return await reject(413, "Запрос слишком большой.")
            if not message.get("more_body", False):
                break
        delivered = False

        async def replay():
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": bytes(body), "more_body": False}
            return await receive()

        async def secure_send(message):
            if message["type"] == "http.response.start":
                message["headers"] = list(message.get("headers", [])) + [
                    (b"cache-control", b"no-store"),
                    (b"x-content-type-options", b"nosniff"),
                    (b"referrer-policy", b"no-referrer"),
                    (
                        b"content-security-policy",
                        b"default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self'; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'",
                    ),
                    (
                        b"permissions-policy",
                        b"camera=(), microphone=(), geolocation=()",
                    ),
                ]
            await send(message)

        await self.app(scope, replay, secure_send)
