"""Prepared aiogram handlers. Register explicitly after verifying the real bot ID."""

import asyncio, io
from aiogram import Router
from aiogram.types import BufferedInputFile
from core.errors import AccessDenied
from core.jobs.runtime import JobConflict
from core.pipeline.engine import ReleaseBlocked
from core.pipeline.guards import UnsafeInput
from core.files.validation import UploadRejected, MIMES
from integrations.channels.service import Context, Incoming

SAFE_ERROR = "Действие недоступно: проверьте привязку, права и состояние задания в веб-интерфейсе."


class LimitedBuffer(io.BytesIO):
    def write(self, data):
        if self.tell() + len(data) > 5000000:
            raise UploadRejected("file_size_limit")
        return super().write(data)


def callback_command(data):
    from uuid import UUID

    if not isinstance(data, str) or len(data) > 64:
        raise ValueError("Bounded callback required")
    prefix, action, ident = data.split(":")
    if prefix != "ideco" or action not in {"status", "checks", "file", "cancel"}:
        raise ValueError("Unknown callback")
    return "/" + action + " " + str(UUID(ident))


class TelegramAdapter:
    def __init__(self, service, expected_bot_id):
        self.service, self.ctx, self.ready = (
            service,
            Context(channel="telegram", bot_id=expected_bot_id),
            False,
        )
        service.links.check_bot("telegram", expected_bot_id)

    async def verify(self, bot):
        self.ready = False
        self.bot = None
        profile = await bot.get_me()
        if (
            type(profile.id) is not int
            or profile.id != self.ctx.bot_id
            or profile.is_bot is not True
        ):
            raise AccessDenied("bot_identity_mismatch")
        self.bot = bot
        self.ready = True

    def incoming(self, message, *, sender=None, event_id=None, text=None):
        if not self.ready:
            raise AccessDenied("bot_not_verified")
        sender = sender or message.from_user
        if sender is None or sender.is_bot:
            raise AccessDenied()
        return Incoming(
            external_user_id=sender.id,
            chat_id=message.chat.id,
            private=message.chat.type == "private",
            event_id=event_id or f"message:{message.chat.id}:{message.message_id}",
            text=text if text is not None else (message.text or ""),
        )

    async def deliver(self, message, event, reply):
        await asyncio.to_thread(self.service.verify_delivery, self.ctx, event, reply)
        if reply.data is not None:
            await message.answer_document(
                BufferedInputFile(reply.data, filename=reply.filename),
                caption="Материал прошёл обязательные проверки.",
                parse_mode=None,
            )
        else:
            await message.answer(reply.text, parse_mode=None)

    async def message(self, message, bot):
        try:
            if not self.ready or bot is not self.bot:
                raise AccessDenied("bot_context_mismatch")
            event = self.incoming(message)
            document = getattr(message, "document", None)
            if document is not None and event.private:
                await asyncio.to_thread(self.service.actor, self.ctx, event)
                name = document.file_name or ""
                kind = name.rsplit(".", 1)[-1].lower()
                if (
                    kind not in MIMES
                    or document.mime_type != MIMES[kind]
                    or type(document.file_size) is not int
                    or not 1 <= document.file_size <= 5000000
                ):
                    raise UploadRejected("unsupported_format")
                buffer = LimitedBuffer()
                try:
                    await bot.download(document, destination=buffer, timeout=10)
                    reply = await asyncio.to_thread(
                        self.service.upload,
                        self.ctx,
                        event,
                        name,
                        document.mime_type,
                        buffer.getvalue(),
                    )
                finally:
                    buffer.close()
            else:
                reply = await asyncio.to_thread(self.service.handle, self.ctx, event)
            await self.deliver(message, event, reply)
        except (AccessDenied, JobConflict, ReleaseBlocked, UnsafeInput, ValueError):
            await message.answer(SAFE_ERROR, parse_mode=None)

    async def callback(self, callback, bot):
        try:
            if not self.ready or bot is not self.bot:
                raise AccessDenied("bot_context_mismatch")
            message = callback.message
            if message is None:
                raise AccessDenied()
            event = self.incoming(
                message,
                sender=callback.from_user,
                event_id="callback:" + callback.id,
                text=callback_command(callback.data),
            )
            reply = await asyncio.to_thread(self.service.handle, self.ctx, event)
            await self.deliver(message, event, reply)
            await callback.answer("Готово")
        except (AccessDenied, JobConflict, ReleaseBlocked, UnsafeInput, ValueError):
            await callback.answer(SAFE_ERROR, show_alert=True)

    def router(self):
        router = Router(name="prepared_core_telegram")
        router.message.register(self.message)
        router.callback_query.register(self.callback)

        async def safe_error(event):
            import logging

            logging.getLogger(__name__).warning("prepared_channel_event_failed")
            return True

        router.errors.register(safe_error)
        return router
