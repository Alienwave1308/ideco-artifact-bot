"""Local UI/API application factory. No production auth fallback exists."""

import asyncio
from contextlib import asynccontextmanager
from decimal import Decimal
from pathlib import Path
from uuid import UUID
import psycopg
from fastapi import FastAPI, APIRouter, Depends, HTTPException, Request, Header
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, ConfigDict, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.exceptions import HTTPException as StarletteHTTPException
from urllib.parse import urlsplit
from core.billing.contracts import RateCard, TokenUsage
from core.billing.ledger import Billing, BillingConflict, BudgetExceeded
from core.contracts import JobRequest, TaskKind, Role, OrganizationKind
from core.coordination import canonical
from core.errors import AccessDenied
from core.jobs.runtime import JobConflict, LeaseLost
from web.security import Sessions, LocalBoundary, COOKIE

ROOT = Path(__file__).parent
STATUS = {
    "queued": "В очереди",
    "running": "Выполняется",
    "succeeded": "Готово · тест",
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


class CreateJob(Input):
    task_kind: TaskKind
    brief: str = Field(min_length=1, max_length=32768)
    source_ids: list[UUID] = Field(default_factory=list, max_length=32)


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


def create_app(config, space):
    config.validate()
    space.assert_demo_database()
    sessions = Sessions(space.core)
    billing = Billing(space.core)
    profiles = {i.key: i for i in config.identities}
    templates = Jinja2Templates(directory=str(ROOT / "templates"))
    templates.env.globals.update(status_labels=STATUS, task_labels=TASKS)

    @asynccontextmanager
    async def lifespan(app):
        task = None
        stop = asyncio.Event()
        if config.worker_enabled:
            from web.worker import DemoWorker

            worker = DemoWorker(space, config.rate_id)

            async def loop():
                while not stop.is_set():
                    try:
                        await asyncio.to_thread(worker.run_once)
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

    app = FastAPI(
        debug=False, docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan
    )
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

    for cls in (JobConflict, LeaseLost, BillingConflict, BudgetExceeded):
        app.add_exception_handler(cls, conflict)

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
        return space.result(current, job_id)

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

    app.include_router(api)

    def page_actor(request):
        try:
            return sessions.resolve(request)
        except HTTPException as e:
            if e.status_code == 401:
                return None
            raise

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
        )

    @app.get("/jobs/{job_id}")
    def job_page(job_id: UUID, request: Request):
        current = page_actor(request)
        if current is None:
            return RedirectResponse("/login", status_code=303)
        job = space.queue.get(current, job_id).model_dump(mode="json")
        result = None
        if job["status"] == "succeeded":
            result = space.result(current, job_id)
        return render(
            request, "job.html", current, job=job, result=result, active="workspace"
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
            request, "admin.html", current, data=space.admin(current), active="admin"
        )

    return app
