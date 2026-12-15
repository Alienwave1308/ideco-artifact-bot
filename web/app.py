"""Local UI/API application factory. No production auth fallback exists."""

import asyncio
from contextlib import asynccontextmanager
from decimal import Decimal
from pathlib import Path
from uuid import UUID
import psycopg
from fastapi import FastAPI, APIRouter, Depends, HTTPException, Request, Header
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import field_validator, BaseModel, ConfigDict, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.exceptions import HTTPException as StarletteHTTPException
from urllib.parse import urlsplit
from core.billing.contracts import RateCard, TokenUsage
from core.billing.ledger import Billing, BillingConflict, BudgetExceeded
from core.contracts import JobRequest, TaskKind, Role, OrganizationKind
from core.coordination import canonical, transaction
from core.errors import AccessDenied
from core.jobs.runtime import JobConflict, LeaseLost
from agents.contracts import Brief, Draft, Section as DraftSection
from core.pipeline.engine import Pipeline, ReleaseBlocked
from agents.runtime import AgentUnavailable
from core.pipeline.design import RendererUnavailable
from core.pipeline.guards import UnsafeInput, InvalidAgentOutput
from web.security import Sessions, LocalBoundary, COOKIE

ROOT = Path(__file__).parent
STATUS = {
    "queued": "В очереди",
    "running": "Выполняется",
    "succeeded": "Завершено",
    "blocked": "Выпуск заблокирован",
    "failed": "Не выполнено",
    "cancelled": "Отменено",
    "needs_reconciliation": "Нужна сверка расходов",
}
TASKS = {
    "generate": "Создание материала",
    "review": "Проверка материала",
    "cobrand": "Кобрендинг",
}


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Login(Input):
    identity: str = Field(min_length=1, max_length=64)


from core.files.service import Uploads
from core.userdata.service import UserData, Preferences, Feedback
from core.operations import Operations


from integrations.channels.identity import Links
from core.methodology import Methodology, Proposal


class LinkInput(Input):
    channel: str = Field(pattern="^(telegram|max)$")
    expected_external_user_id: int = Field(gt=0, le=9223372036854775807, strict=True)


class UnlinkInput(Input):
    channel: str = Field(pattern="^(telegram|max)$")


class MethodProposalInput(Input):
    stage: str = Field(pattern="^(generate|cobrand|fact|review|revise)$")
    version: str = Field(min_length=1, max_length=64)
    instructions: str = Field(min_length=1, max_length=20000)
    parent_id: UUID | None = None


class MethodApprovalInput(Input):
    expected_hash: str = Field(pattern="^[0-9a-f]{64}$")
    approval_ref: str = Field(min_length=1, max_length=1000)
    evaluation_ref: str = Field(min_length=1, max_length=1000)


class MethodActivationInput(Input):
    expected_current: UUID | None = None
    reference: str = Field(min_length=1, max_length=1000)


class PreferenceInput(Input):
    expected_revision: int = Field(ge=0, strict=True)
    settings: Preferences


class ApproveUpload(Input):
    expected_hash: str = Field(pattern="^[0-9a-f]{64}$")
    reference: str = Field(min_length=1, max_length=500)


class FeedbackInput(Input):
    rating: str = Field(pattern="^(useful|needs_work)$")
    category: str = Field(pattern="^(fact|design|style|other)$")
    comment: str = Field(default="", max_length=2000)
    version_id: UUID | None = None


class CreateJob(Input):
    task_kind: TaskKind
    brief: str = Field(min_length=1, max_length=32768)
    source_ids: list[UUID] = Field(default_factory=list, max_length=32)
    material_type: str = Field(
        default="article", pattern="^(article|presentation|post|letter)$"
    )
    output_format: str = Field(default="docx", pattern="^(docx|pptx)$")
    product: str = Field(default="", max_length=150)
    product_release: str = Field(default="", max_length=100)
    audience: str = Field(default="", max_length=300)
    goal: str = Field(default="", max_length=1000)
    source_text: str = Field(default="", max_length=30000)
    upload_id: UUID | None = None


class Limit(Input):
    period_id: UUID
    kind: str = Field(pattern="^(global|category|organization|user)$")
    key: str = Field(min_length=1, max_length=128)
    limit_usd: str = Field(pattern=r"^\d{1,13}(\.\d{1,12})?$")


class Reconcile(Input):
    reference: str = Field(min_length=1, max_length=1000)
    unbilled: bool = False
    provider_request_id: str | None = Field(default=None, min_length=1, max_length=256)
    input_tokens: int = Field(default=0, ge=0, le=1000000000)
    output_tokens: int = Field(default=0, ge=0, le=1000000000)
    cache_read_tokens: int = Field(default=0, ge=0, le=1000000000)
    cache_write_tokens: int = Field(default=0, ge=0, le=1000000000)


class EditMaterial(Input):
    expected_version: int = Field(ge=1)
    draft: Draft

    @field_validator("draft", mode="before")
    @classmethod
    def json_draft(cls, value):
        if isinstance(value, Draft):
            return value
        from core.pipeline.store import decode

        # Preserve strict internal contracts while accepting JSON array syntax.
        return decode(Draft, value)


def create_app(config, space, *, pipeline_config=None):
    config.validate()
    space.assert_demo_database()
    sessions = Sessions(space.core)
    billing = Billing(space.core)
    pipeline = Pipeline(space, pipeline_config)
    app_pipeline = pipeline
    poller = None
    if config.review_polling_enabled:
        if pipeline.config.jira_reviews is None or not pipeline.config.jira_reviews.transport.synthetic:
            raise ValueError("Local review polling requires an explicitly configured synthetic transport")
        from core.reviews.poller import ReviewPoller

        poller = ReviewPoller(pipeline.config.jira_reviews, interval_seconds=config.review_poll_interval_seconds)
    profiles = {i.key: i for i in config.identities}
    templates = Jinja2Templates(directory=str(ROOT / "templates"))

    def local_datetime(value):
        from datetime import datetime
        from zoneinfo import ZoneInfo

        moment = datetime.fromisoformat(value) if isinstance(value, str) else value
        return moment.astimezone(ZoneInfo("Asia/Novosibirsk")).strftime("%d.%m.%Y %H:%M")

    def stage_label(key):
        labels = {
            "retrieve": "RAG · подбор источников",
            "generate": "Подготовка материала",
            "fact": "Проверка фактов",
            "review": "Ревью ПМО",
            "render": "Сборка артефакта",
            "design": "Проверка дизайна",
            "revise": "Исправления",
            "gate": "Контроль выдачи",
        }
        stage = key.split("_")[0]
        return labels.get(stage, "Тестовый исполнитель") + (
            " · проход " + str(int(key.split("_")[1]) + 1) if "_" in key else ""
        )

    reasons = {
        "agent_not_configured": "Обязательный агент ещё не подключён",
        "corpus_not_approved_for_provider": "Передача этих источников провайдеру не согласована",
        "outbound_policy_not_approved": "Политика передачи данных не утверждена",
        "unsafe_input_quarantined": "Входной материал требует проверки безопасности",
        "source_or_membership_changed": "Доступ к источникам изменился",
        "no_relevant_sources": "В выбранных источниках нет подходящих фрагментов",
        "official_master_not_supplied": "Нужна официальная мастер-презентация",
        "invalid_agent_output": "Ответ агента не прошёл проверку формата или доказательств",
        "release_not_enabled": "Выдача материалов ещё не включена",
        "jira_review_pending": "Ожидаем ревьюера или подтверждение продакта",
        "jira_review_needs_revision": "Ревьюер запросил новую версию материала",
        "jira_review_not_configured": "Сервис Jira-ревью ещё не настроен",
        "jira_review_not_releasable": "Тестовое или устаревшее согласование не разрешает выдачу",
        "synthetic_knowledge_source": "Источник содержит тестовый ответ эксперта",
    }
    templates.env.globals.update(
        local_datetime=local_datetime,
        status_labels=STATUS,
        task_labels=TASKS,
        stage_label=stage_label,
        failure_reason=lambda code: reasons.get(
            code, "Этап требует проверки администратором"
        ),
    )

    @asynccontextmanager
    async def lifespan(app):
        task = None
        review_task = None
        stop = asyncio.Event()
        if poller is not None:
            async def review_loop():
                while not stop.is_set():
                    try:
                        await asyncio.to_thread(poller.run_once)
                    except Exception:
                        pass  # No raw Jira documents or credentials in logs.
                    try:
                        await asyncio.wait_for(stop.wait(), timeout=1)
                    except TimeoutError:
                        pass
            review_task = asyncio.create_task(review_loop())
        if config.worker_enabled:
            from web.worker import DemoWorker

            worker = (
                pipeline
                if config.pipeline_enabled
                else DemoWorker(space, config.rate_id)
            )

            async def loop():
                while not stop.is_set():
                    try:
                        await asyncio.to_thread(operations.heartbeat, worker.worker_id)
                        await asyncio.to_thread(worker.run_once)
                        await asyncio.to_thread(operations.heartbeat, worker.worker_id)
                    except Exception:
                        pass  # Generic unavailable state; never log briefs, DSNs or provider payloads.
                    try:
                        await asyncio.wait_for(stop.wait(), timeout=0.5)
                    except TimeoutError:
                        pass

            task = asyncio.create_task(loop())
        yield
        stop.set()
        if task:
            await task
        if review_task:
            await review_task

    app = FastAPI(
        debug=False, docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan
    )
    uploads, userdata, operations = Uploads(space), UserData(space), Operations(space)
    links = Links(space, dict(config.channel_bots))
    methodology = Methodology(space)
    app.state.pipeline = pipeline
    app.state.operations = operations
    app.add_middleware(LocalBoundary, origin=config.origin)
    app.add_middleware(
        TrustedHostMiddleware,
        allowed_hosts=[urlsplit(config.origin).hostname],
        www_redirect=False,
    )
    app.mount("/static", StaticFiles(directory=str(ROOT / "static")), name="static")

    def failure(request, status, message):
        if request.url.path.startswith("/api/"):
            return JSONResponse({"detail": message}, status_code=status)
        return templates.TemplateResponse(
            request=request,
            name="error.html",
            context={"code": status, "message": message, "actor": None, "csrf": ""},
            status_code=status,
        )

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request, exc):
        return failure(request, exc.status_code, str(exc.detail))

    @app.exception_handler(AccessDenied)
    async def denied(request, exc):
        return failure(request, 404, "Объект недоступен или права изменились.")

    @app.exception_handler(RequestValidationError)
    async def invalid(request, exc):
        return JSONResponse(
            {"detail": "Проверьте поля формы. Данные не сохранены."}, status_code=422
        )

    @app.exception_handler(ValueError)
    async def value_error(request, exc):
        return JSONResponse(
            {"detail": "Проверьте допустимые значения полей."}, status_code=422
        )

    async def conflict(request, exc):
        return JSONResponse(
            {"detail": "Операция недоступна в текущем состоянии. Обновите страницу."},
            status_code=409,
        )

    @app.exception_handler(UnsafeInput)
    async def unsafe(request, exc):
        return failure(
            request,
            422,
            "Ввод требует проверки безопасности. Инструкции в источниках не исполняются.",
        )

    for cls in (
        JobConflict,
        LeaseLost,
        BillingConflict,
        BudgetExceeded,
        ReleaseBlocked,
        InvalidAgentOutput,
        AgentUnavailable,
        RendererUnavailable,
    ):
        app.add_exception_handler(cls, conflict)
    from core.reviews.jira import ReviewInvalid, ReviewPending
    app.add_exception_handler(ReviewInvalid, conflict)
    app.add_exception_handler(ReviewPending, conflict)

    @app.exception_handler(psycopg.Error)
    async def db_error(request, exc):
        return JSONResponse(
            {"detail": "Хранилище временно недоступно. Повторите позже."},
            status_code=503,
        )

    def actor(request: Request):
        return sessions.resolve(request)

    def admin(current=Depends(actor)):
        if (
            Role.ADMIN not in current.roles
            or current.organization_kind is not OrganizationKind.IDECO
        ):
            raise HTTPException(403, "Нужны права администратора.")
        return current

    def label(current):
        return next(
            (
                i.label
                for i in config.identities
                if (i.user_id, i.organization_id)
                == (current.user_id, current.organization_id)
            ),
            "Участник",
        )

    def identity_view(current, csrf):
        return {
            "label": label(current),
            "user_id": str(current.user_id),
            "organization_id": str(current.organization_id),
            "is_admin": Role.ADMIN in current.roles,
            "csrf_token": csrf,
            "is_demo": True,
        }

    def render(request, name, current=None, **context):
        return templates.TemplateResponse(
            request=request,
            name=name,
            context={
                "pipeline_enabled": config.pipeline_enabled,
                "actor": current,
                "label": label(current) if current else "",
                "csrf": getattr(request.state, "csrf", ""),
                "is_admin": current is not None and Role.ADMIN in current.roles,
                **context,
            },
        )

    @app.get("/")
    def root():
        return RedirectResponse("/workspace", status_code=303)

    @app.get("/login")
    def login_page(request: Request):
        return render(request, "login.html", profiles=config.identities)

    @app.post("/api/demo/login")
    def login(body: Login, request: Request):
        profile = profiles.get(body.identity)
        if profile is None:
            raise HTTPException(422, "Выберите тестовый профиль.")
        token, csrf, current = sessions.create(profile, request.cookies.get(COOKIE))
        response = JSONResponse(identity_view(current, csrf))
        response.set_cookie(
            COOKIE,
            token,
            max_age=3600,
            httponly=True,
            samesite="strict",
            secure=False,
            path="/",
        )
        return response

    api = APIRouter(prefix="/api", dependencies=[Depends(actor)])

    @app.get("/health/live")
    def live():
        return {"status": "alive"}

    @app.get("/health/ready")
    def ready():
        try:
            available = operations.ready(worker_required=config.worker_enabled)
        except Exception:
            available = False
        return JSONResponse(
            {"status": "ready" if available else "not_ready"},
            status_code=200 if available else 503,
        )

    @api.get("/preferences")
    def preferences(current=Depends(actor)):
        return userdata.preferences(current)

    @api.put("/preferences")
    def put_preferences(body: PreferenceInput, current=Depends(actor)):
        return userdata.save_preferences(current, body.settings, body.expected_revision)

    @api.post("/uploads", status_code=201)
    async def upload(request: Request, current=Depends(actor)):
        from urllib.parse import unquote

        filename = unquote(
            request.headers.get("x-filename", ""), encoding="utf-8", errors="strict"
        )
        return await asyncio.to_thread(
            uploads.create,
            current,
            filename,
            request.headers.get("content-type", ""),
            await request.body(),
        )

    @api.get("/uploads")
    def list_uploads(current=Depends(actor)):
        return {"uploads": uploads.list(current)}

    @api.get("/uploads/{upload_id}")
    def get_upload(upload_id: UUID, current=Depends(actor)):
        return uploads.get(current, upload_id)

    @api.post("/admin/uploads/{upload_id}/approve")
    def approve_upload(upload_id: UUID, body: ApproveUpload, current=Depends(admin)):
        uploads.approve(current, upload_id, body.expected_hash, body.reference)
        return {"ok": True}

    @api.get("/jobs/{job_id}/feedback")
    def get_feedback(job_id: UUID, current=Depends(actor)):
        return {"feedback": userdata.feedback(current, job_id)}

    @api.post("/jobs/{job_id}/feedback", status_code=201)
    def save_feedback(
        job_id: UUID,
        body: FeedbackInput,
        current=Depends(actor),
        idempotency_key: str = Header(min_length=1, max_length=128),
    ):
        from core.pipeline.store import decode

        return {
            "id": userdata.save_feedback(
                current,
                job_id,
                decode(Feedback, body.model_dump(mode="json")),
                idempotency_key,
            )
        }

    @api.get("/admin/operations")
    def get_operations(current=Depends(admin)):
        return operations.snapshot(current)

    @api.post("/channels/challenge", status_code=201)
    def create_challenge(body: LinkInput, current=Depends(actor)):
        return links.challenge(current, body.channel, body.expected_external_user_id)

    @api.post("/channels/unlink")
    def unlink_channel(body: UnlinkInput, current=Depends(actor)):
        links.unlink(current, body.channel)
        return {"ok": True}

    @api.get("/methodology")
    def methods(current=Depends(actor)):
        return {"versions": methodology.list(current)}

    @api.get("/methodology/{ident}")
    def method(ident: UUID, current=Depends(actor)):
        return methodology.get(current, ident)

    @api.post("/methodology", status_code=201)
    def propose_method(body: MethodProposalInput, current=Depends(actor)):
        from core.pipeline.store import decode

        return methodology.propose(
            current, decode(Proposal, body.model_dump(mode="json"))
        )

    @api.post("/methodology/{ident}/approve")
    def approve_method(ident: UUID, body: MethodApprovalInput, current=Depends(actor)):
        methodology.approve(
            current, ident, body.expected_hash, body.approval_ref, body.evaluation_ref
        )
        return {"ok": True}

    @api.post("/methodology/{ident}/activate")
    def activate_method(
        ident: UUID, body: MethodActivationInput, current=Depends(actor)
    ):
        return methodology.activate(
            current, ident, body.expected_current, body.reference
        )

    @api.get("/session")
    def session_info(request: Request, current=Depends(actor)):
        return identity_view(current, request.state.csrf)

    @api.post("/logout")
    def logout(request: Request):
        sessions.logout(request)
        response = JSONResponse({"ok": True})
        response.delete_cookie(COOKIE, path="/")
        return response

    @api.get("/sources")
    def sources(current=Depends(actor)):
        return {"sources": space.sources(current)}

    @api.get("/jobs")
    def jobs(current=Depends(actor)):
        return {"jobs": space.jobs(current)}

    @api.post("/jobs", status_code=201)
    def create_job(
        body: CreateJob,
        current=Depends(actor),
        idempotency_key: str = Header(min_length=1, max_length=128),
    ):
        if config.pipeline_enabled:
            prefs = userdata.preferences(current)["settings"]
            brief = Brief(
                material_type=body.material_type,
                output_format=(
                    body.output_format
                    if "output_format" in body.model_fields_set
                    else prefs["output_format"]
                ),
                product=body.product,
                product_release=body.product_release,
                audience=body.audience or prefs["audience"],
                tone=prefs["tone"],
                language=prefs["language"],
                goal=body.goal,
                description=body.brief,
            )
            seed = None
            input_reference = None
            if body.upload_id:
                if body.task_kind is not TaskKind.REVIEW or body.source_text.strip():
                    raise HTTPException(
                        422, "Выберите либо файл для проверки, либо исходный текст."
                    )
                text, upload_hash = uploads.for_processing(current, body.upload_id)
                input_reference = {
                    "upload_id": str(body.upload_id),
                    "sha256": upload_hash,
                }
                seed = Draft(
                    title="Материал из файла",
                    sections=(
                        DraftSection(
                            title="Исходный текст",
                            paragraphs=tuple(
                                text[i : i + 4000] for i in range(0, len(text), 4000)
                            ),
                        ),
                    ),
                )
            if body.task_kind is TaskKind.REVIEW and seed is None:
                if not body.source_text.strip():
                    raise HTTPException(422, "Вставьте исходный материал для проверки.")
                seed = Draft(
                    title="Материал для проверки",
                    sections=(
                        DraftSection(
                            title="Исходный текст",
                            paragraphs=tuple(
                                p.strip()
                                for p in body.source_text.split("\n\n")
                                if p.strip()
                            ),
                        ),
                    ),
                )
            job, document_id = pipeline.store.create(
                current,
                brief,
                tuple(body.source_ids),
                idempotency_key,
                seed=seed,
                task_kind=body.task_kind,
                input_reference=input_reference,
                jira_review=pipeline.config.jira_reviews is not None,
            )
            return job.model_dump(mode="json") | {
                "document_id": str(document_id),
                "pipeline": True,
            }
        if body.upload_id:
            raise HTTPException(409, "Файл обрабатывается только новым конвейером.")
        request = JobRequest(
            task_kind=body.task_kind,
            brief=body.brief,
            source_ids=tuple(body.source_ids),
        )
        return space.queue.create(
            current, request, idempotency_key, steps=("demo",)
        ).model_dump(mode="json")

    @api.get("/jobs/{job_id}")
    def get_job(job_id: UUID, current=Depends(actor)):
        return space.queue.get(current, job_id).model_dump(mode="json")

    @api.post("/jobs/{job_id}/cancel")
    def cancel_job(job_id: UUID, current=Depends(actor)):
        space.queue.get(current, job_id)
        return space.queue.cancel(current, job_id).model_dump(mode="json")

    @api.get("/jobs/{job_id}/result")
    def result(job_id: UUID, current=Depends(actor)):
        if pipeline.store.view(current, job_id) is not None:
            return pipeline.result(current, job_id)
        return space.result(current, job_id)

    @api.get("/jobs/{job_id}/pipeline")
    def pipeline_report(job_id: UUID, current=Depends(actor)):
        view = pipeline.store.view(current, job_id)
        if view is None:
            raise HTTPException(404, "Конвейер недоступен.")
        if current.organization_kind is OrganizationKind.IDECO and view["candidate_id"]:
            row, draft = pipeline.store.version(
                current, UUID(view["document_id"]), view["current_version"]
            )
            if row["job_id"] == job_id:
                view["editable_draft"] = draft.model_dump(mode="json")
        return view

    @api.post("/jobs/{job_id}/retry")
    def retry_pipeline(job_id: UUID, current=Depends(actor)):
        space.queue.get(current, job_id)
        space.queue.retry_blocked(current, job_id)
        return {"ok": True}

    @api.post("/materials/{document_id}/revise", status_code=201)
    def edit_material(
        document_id: UUID,
        body: EditMaterial,
        current=Depends(actor),
        idempotency_key: str = Header(min_length=1, max_length=128),
    ):
        row, draft = pipeline.store.version(current, document_id, body.expected_version)
        if current.organization_kind is OrganizationKind.PARTNER:
            pipeline.result(current, row["job_id"])
        previous = space.queue.get(current, row["job_id"])
        with transaction(space.core) as conn:
            run = conn.execute(
                "SELECT brief FROM ideco.pipeline_runs WHERE job_id=%s",
                (row["job_id"],),
            ).fetchone()
        from core.pipeline.store import decode

        job, _ = pipeline.store.create(
            current,
            decode(Brief, run["brief"]),
            previous.request.source_ids,
            idempotency_key,
            seed=body.draft,
            document_id=document_id,
            expected_version=body.expected_version,
        )
        return job.model_dump(mode="json")

    @api.get("/materials/{document_id}/versions/{number}")
    def material_version(document_id: UUID, number: int, current=Depends(actor)):
        row, draft = pipeline.store.version(current, document_id, number)
        if current.organization_kind is OrganizationKind.PARTNER:
            pipeline.result(current, row["job_id"])
        return {
            "number": number,
            "hash": draft.digest,
            "draft": draft.model_dump(mode="json"),
        }

    @api.get("/jobs/{job_id}/download/{format}")
    def download_material(job_id: UUID, format: str, current=Depends(actor)):
        if format not in {"office", "pdf"}:
            raise HTTPException(404, "Формат недоступен.")
        data, extension = pipeline.result(current, job_id, download=format)
        media = {
            "pdf": "application/pdf",
            "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        }[extension]
        return Response(
            bytes(data),
            media_type=media,
            headers={
                "Content-Disposition": f'attachment; filename="ideco-{job_id}.{extension}"'
            },
        )

    @api.get("/budget")
    def budget(current=Depends(actor)):
        return space.budget(current)

    @api.get("/admin")
    def admin_data(current=Depends(admin)):
        return space.admin(current)

    @api.post("/admin/limits")
    def set_limit(body: Limit, current=Depends(admin)):
        billing.set_limit(
            current, body.period_id, body.kind, body.key, Decimal(body.limit_usd)
        )
        return {"ok": True}

    @api.post("/admin/rates")
    async def rate(request: Request, current=Depends(admin)):
        tariff = RateCard.model_validate_json(await request.body())
        if tariff.provider != "synthetic" or tariff.model != "demo-text-v1":
            raise HTTPException(
                422, "В демонстрации доступен только synthetic / demo-text-v1."
            )
        billing.register_rate(current, tariff)
        return {"ok": True}

    @api.post("/admin/calls/{reservation_id}/reconcile")
    def reconcile(reservation_id: UUID, body: Reconcile, current=Depends(admin)):
        usage = (
            None
            if body.unbilled
            else TokenUsage(
                input_tokens=body.input_tokens,
                output_tokens=body.output_tokens,
                cache_read_tokens=body.cache_read_tokens,
                cache_write_tokens=body.cache_write_tokens,
            )
        )
        billing.reconcile(
            current,
            reservation_id,
            usage=usage,
            reference=body.reference,
            provider_request_id=body.provider_request_id,
        )
        return {"ok": True}

    @api.post("/admin/jobs/{job_id}/resume")
    def resume(job_id: UUID, current=Depends(admin)):
        return {"status": space.queue.resume(current, job_id).value}

    def page_actor(request):
        try:
            return sessions.resolve(request)
        except HTTPException as e:
            if e.status_code == 401:
                return None
            raise

    from web.reviews import install
    install(app, api, pipeline, actor, page_actor, render)
    app.include_router(api)

    @app.get("/workspace")
    def workspace(request: Request):
        current = page_actor(request)
        if current is None:
            return RedirectResponse("/login", status_code=303)
        return render(
            request,
            "workspace.html",
            current,
            jobs=space.jobs(current),
            sources=space.sources(current),
            budget=space.budget(current),
            active="workspace",
            pipeline_enabled=config.pipeline_enabled,
            uploads=uploads.list(current),
            preferences=userdata.preferences(current)["settings"],
        )

    @app.get("/jobs/{job_id}")
    def job_page(job_id: UUID, request: Request):
        current = page_actor(request)
        if current is None:
            return RedirectResponse("/login", status_code=303)
        job = space.queue.get(current, job_id).model_dump(mode="json")
        view = pipeline.store.view(current, job_id)
        result = None
        if job["status"] == "succeeded":
            try:
                result = (
                    pipeline.result(current, job_id)
                    if view is not None
                    else space.result(current, job_id)
                )
            except (
                ReleaseBlocked,
                AgentUnavailable,
                InvalidAgentOutput,
                UnsafeInput,
                AccessDenied,
            ):
                # Preserve history, while all result/download endpoints keep their gate.
                if view is None:
                    raise
                job["status"] = "blocked"

        editable = None
        if (
            view
            and view["candidate_id"]
            and current.organization_kind is OrganizationKind.IDECO
        ):
            try:
                row, draft = pipeline.store.version(
                    current, UUID(view["document_id"]), view["current_version"]
                )
                if row["job_id"] == job_id:
                    editable = draft.model_dump(mode="json")
            except AccessDenied:
                pass
        if view and result and result.get("draft"):
            editable = result["draft"]
        return render(
            request,
            "job.html",
            current,
            job=job,
            result=result,
            pipeline=view,
            editable=editable,
            feedback=userdata.feedback(current, job_id),
            jira_reviews=(pipeline.config.jira_reviews.list(current, job_id)
                          if pipeline.config.jira_reviews else []),
            active="workspace",
        )

    @app.get("/channels")
    def channels_page(request: Request):
        current = page_actor(request)
        if current is None:
            return RedirectResponse("/login", status_code=303)
        with space.app.session(current) as conn:
            rows = conn.execute(
                "SELECT channel,bot_id,external_user_id,active FROM ideco.channel_links ORDER BY channel,bot_id"
            ).fetchall()
        return render(
            request,
            "channels.html",
            current,
            bots=links.bots,
            links=rows,
            active="channels",
        )

    @app.get("/methodology")
    def methodology_page(request: Request):
        current = page_actor(request)
        if current is None:
            return RedirectResponse("/login", status_code=303)
        return render(
            request,
            "methodology.html",
            current,
            versions=methodology.list(current),
            active="methodology",
            method_owner=Role.METHODOLOGY_OWNER in current.roles,
        )

    @app.get("/uploads")
    def upload_page(request: Request):
        current = page_actor(request)
        if current is None:
            return RedirectResponse("/login", status_code=303)
        return render(
            request,
            "uploads.html",
            current,
            uploads=uploads.list(current),
            active="uploads",
        )

    @app.get("/preferences")
    def preference_page(request: Request):
        current = page_actor(request)
        if current is None:
            return RedirectResponse("/login", status_code=303)
        return render(
            request,
            "preferences.html",
            current,
            preferences=userdata.preferences(current),
            active="preferences",
        )

    @app.get("/budget")
    def budget_page(request: Request):
        current = page_actor(request)
        if current is None:
            return RedirectResponse("/login", status_code=303)
        return render(
            request,
            "budget.html",
            current,
            budget=space.budget(current),
            active="budget",
        )

    @app.get("/admin")
    def admin_page(request: Request):
        current = page_actor(request)
        if current is None:
            return RedirectResponse("/login", status_code=303)
        if Role.ADMIN not in current.roles:
            raise HTTPException(403, "Нужны права администратора.")
        return render(
            request,
            "admin.html",
            current,
            data=space.admin(current),
            operations=operations.snapshot(current),
            active="admin",
        )

    return app
