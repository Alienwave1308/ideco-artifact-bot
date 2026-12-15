"""One business boundary for prepared channel handlers; no model SDK or catalogue bypass."""

from dataclasses import dataclass
from hashlib import sha256
from typing import Literal
from uuid import UUID
from pydantic import Field
from core.contracts import Contract, TaskKind
from core.coordination import transaction, canonical, require_actor
from core.errors import AccessDenied
from core.jobs.runtime import JobConflict
from agents.contracts import Brief, Draft, Section
from core.pipeline.engine import ReleaseBlocked
from core.userdata.service import UserData, Feedback
from core.files.service import Uploads
from integrations.channels.identity import Links


class Context(Contract):
    channel: Literal["telegram", "max"]
    bot_id: int = Field(gt=0, le=9223372036854775807)


class Incoming(Contract):
    external_user_id: int = Field(gt=0, le=9223372036854775807)
    chat_id: int
    private: bool
    destination: Literal["chat", "user"] = "chat"
    event_id: str = Field(min_length=1, max_length=128)
    text: str = Field(default="", max_length=20000)


@dataclass(frozen=True)
class Reply:
    text: str = ""
    data: bytes | None = None
    filename: str | None = None
    job_id: UUID | None = None
    released: bool = False
    download: str | None = None
    actor_scope: tuple | None = None
    sources: tuple = ()


HELP = "Привяжите учётную запись в веб-интерфейсе. /id покажет ваш ID.\nПосле привязки: /new, /review, /cobrand, /sources, /jobs, /status ID, /checks ID, /result ID, /file ID, /cancel ID, /feedback ID текст.\nСтарые file_id и callback каталога не используются в этом подготовленном обработчике."


class ChannelService:
    def __init__(self, pipeline, bots):
        self.pipeline, self.space = pipeline, pipeline.space
        self.links = Links(self.space, bots)
        self.userdata = UserData(self.space)

    def actor(self, context, message):
        if not message.private:
            raise AccessDenied("private_chat_required")
        return self.links.resolve(
            context.channel, context.bot_id, message.external_user_id
        )

    @staticmethod
    def scope(actor):
        return (actor.user_id, actor.organization_id, actor.authz_version)

    def create(self, ctx, msg, actor, kind, text):
        if not text.strip():
            raise ValueError("Material text required")
        key = (
            "channel:"
            + sha256(
                f"{ctx.channel}:{ctx.bot_id}:{msg.external_user_id}:{msg.event_id}".encode()
            ).hexdigest()
        )
        fingerprint = sha256(
            canonical({"kind": kind.value, "text": text}).encode()
        ).hexdigest()
        with transaction(self.space.core) as conn:
            require_actor(conn, actor)
            conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
                (f"channel-jobs:{actor.organization_id}:{actor.user_id}",),
            )
            previous = conn.execute(
                "SELECT * FROM ideco.channel_requests WHERE request_key=%s", (key,)
            ).fetchone()
            if previous:
                if previous["fingerprint"] != fingerprint or (
                    previous["user_id"],
                    previous["organization_id"],
                    previous["authz_version"],
                ) != self.scope(actor):
                    raise JobConflict("Replayed event changed")
                ident = previous["job_id"]
            else:
                count = conn.execute(
                    "SELECT count(*) AS n FROM ideco.channel_requests WHERE user_id=%s AND organization_id=%s AND created_at>clock_timestamp()-interval '1 minute'",
                    (actor.user_id, actor.organization_id),
                ).fetchone()["n"]
                if count >= 5:
                    raise JobConflict("Channel request limit reached")
                prefs = self.userdata.preferences(actor)["settings"]
                brief = Brief(
                    description=text,
                    audience=prefs["audience"],
                    output_format=prefs["output_format"],
                    tone=prefs["tone"],
                    language=prefs["language"],
                )
                seed = (
                    Draft(
                        title="Материал для проверки",
                        sections=(
                            Section(
                                title="Исходный текст",
                                paragraphs=tuple(
                                    text[i : i + 4000]
                                    for i in range(0, len(text), 4000)
                                ),
                            ),
                        ),
                    )
                    if kind is TaskKind.REVIEW
                    else None
                )
                job, _ = self.pipeline.store.create(
                    actor, brief, (), key, seed=seed, task_kind=kind, _connection=conn
                )
                ident = job.id
                conn.execute(
                    "INSERT INTO ideco.channel_requests(request_key,user_id,organization_id,authz_version,fingerprint,job_id) VALUES(%s,%s,%s,%s,%s,%s)",
                    (key, *self.scope(actor), fingerprint, ident),
                )
        self.space.queue.get(actor, ident)
        return Reply(
            text=f"Задание сохранено: {ident}\nПроверить: /status {ident}",
            job_id=ident,
            actor_scope=self.scope(actor),
        )

    def handle(self, ctx, msg):
        self.links.check_bot(ctx.channel, ctx.bot_id)
        if not msg.private:
            return Reply(text="Материалы доступны только в личном диалоге с ботом.")
        command, _, argument = msg.text.strip().partition(" ")
        command = command.split("@", 1)[0].lower()
        argument = argument.strip()
        if command == "/id":
            return Reply(
                text=f"Платформа: {ctx.channel}; бот: {ctx.bot_id}; ваш ID: {msg.external_user_id}"
            )
        if command in {"/start", "/help"} and not argument:
            return Reply(text=HELP)
        if command == "/link" or command == "/start" and argument:
            actor = self.links.consume(
                ctx.channel, ctx.bot_id, msg.external_user_id, argument
            )
            return Reply(
                text="Учётная запись привязана. Для списка команд: /help",
                actor_scope=self.scope(actor),
            )
        actor = self.actor(ctx, msg)
        if command in {"/new", "/review", "/cobrand"}:
            return self.create(
                ctx,
                msg,
                actor,
                {
                    "/new": TaskKind.GENERATE,
                    "/review": TaskKind.REVIEW,
                    "/cobrand": TaskKind.COBRAND,
                }[command],
                argument,
            )
        if command == "/jobs":
            jobs = self.space.jobs(actor)[:10]
            return Reply(
                text="\n".join(f'{j["id"]} · {j["status"]}' for j in jobs)
                or "Заданий пока нет.",
                actor_scope=self.scope(actor),
            )
        if command == "/sources" or not command.startswith("/"):
            query = argument if command == "/sources" else msg.text
            sources = self.space.knowledge(actor).search(actor, query)[:8]
            body = "\n".join(
                f"{s.resource.id} · {s.title[:150]} · v{s.resource.version}"
                for s in sources
            )
            refs = tuple(
                (s.resource.id, s.resource.version, s.content_sha256) for s in sources
            )
            return Reply(
                text=body or "Доступные источники не найдены.",
                actor_scope=self.scope(actor),
                sources=refs,
            )
        if command not in {
            "/status",
            "/checks",
            "/result",
            "/file",
            "/cancel",
            "/feedback",
        }:
            return Reply(text=HELP, actor_scope=self.scope(actor))
        ident_text, _, comment = argument.partition(" ")
        ident = UUID(ident_text)
        job = self.space.queue.get(actor, ident)
        if command == "/cancel":
            job = self.space.queue.cancel(actor, ident)
            return Reply(
                text=f"Состояние задания: {job.status.value}",
                job_id=ident,
                actor_scope=self.scope(actor),
            )
        if command == "/feedback":
            feedback = Feedback(rating="needs_work", category="other", comment=comment)
            self.userdata.save_feedback(
                actor,
                ident,
                feedback,
                "channel-feedback:"
                + sha256(
                    f"{ctx.channel}:{ctx.bot_id}:{msg.event_id}".encode()
                ).hexdigest(),
            )
            return Reply(
                text="Отзыв сохранён. Допуск к выдаче не изменён.",
                job_id=ident,
                actor_scope=self.scope(actor),
            )
        if command == "/status":
            return Reply(
                text=f"{ident}\nСостояние: {job.status.value}",
                job_id=ident,
                actor_scope=self.scope(actor),
            )
        if command == "/checks":
            view = self.pipeline.store.view(actor, ident)
            text = (
                "\n".join(
                    f'{s["step"]}: {"пройдено" if s["passed"] else "не пройдено"}'
                    for s in view["stages"]
                )
                if view
                else ""
            )
            return Reply(
                text=text or "Проверки ещё не завершены.",
                job_id=ident,
                actor_scope=self.scope(actor),
            )
        if command == "/file":
            data, ext = self.pipeline.result(actor, ident, download="office")
            return Reply(
                data=data,
                filename=f"{ident}.{ext}",
                job_id=ident,
                released=True,
                download="office",
                actor_scope=self.scope(actor),
            )
        result = self.pipeline.result(actor, ident)
        text = result["text"]
        if len(text) > 3000:
            text = f"Проверенный материал готов. Для полного файла: /file {ident}"
        return Reply(
            text=text, job_id=ident, released=True, actor_scope=self.scope(actor)
        )

    def verify_delivery(self, ctx, msg, reply):
        if reply.actor_scope is None:
            return
        actor = self.actor(ctx, msg)
        if self.scope(actor) != reply.actor_scope:
            raise AccessDenied()
        if reply.job_id:
            self.space.queue.get(actor, reply.job_id)
        if reply.released:
            if reply.download:
                data, _ = self.pipeline.result(
                    actor, reply.job_id, download=reply.download
                )
                if sha256(data).digest() != sha256(reply.data).digest():
                    raise AccessDenied()
            else:
                self.pipeline.result(actor, reply.job_id)
        if reply.sources:
            docs = self.space.knowledge(actor).get_many(
                actor, tuple(r[0] for r in reply.sources)
            )
            if (
                tuple(
                    (d.resource.id, d.resource.version, d.content_sha256) for d in docs
                )
                != reply.sources
            ):
                raise AccessDenied()

    def upload(self, ctx, msg, filename, mime, data):
        actor = self.actor(ctx, msg)
        item = Uploads(self.space).create(actor, filename, mime, data)
        return Reply(
            text=f'Файл сохранён: {item["id"]}. Состояние: {item["state"]}. Для просмотра и допуска используйте веб-интерфейс.',
            actor_scope=self.scope(actor),
        )
