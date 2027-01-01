import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError

from app.auth import (
    CSRF_COOKIE,
    FLASH_COOKIE,
    SESSION_MAX_AGE,
    AuthRedirectException,
    build_login_redirect,
    get_current_user_optional,
    safe_next_url,
)
from app.config import get_scheduler_mode, settings
from app.database import SessionLocal, init_db, is_transient_db_error
from app.mockpay import api as mockpay_api
from app.mockpay import checkout as mockpay_checkout
from app.mockpay import control as mockpay_control
from app.mockpay.provider import MockPayProvider
from app.mockpay.store import init_mockpay_db
from app.mockpay.webhook import set_webhook_app
from app.models import User
from app.routes import assistant, auth_routes, cron, customers, dashboard, invoices, items, payments, public, recurring, reminders, scan
from app.services.payment_service import reconcile_stale_orders
from app.services.scheduler_service import start_scheduler, stop_scheduler
from app.utils import format_inr

BASE_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = BASE_DIR / "templates"
STATIC_DIR = BASE_DIR / "static"

templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
templates.env.filters["inr"] = format_inr


async def _reconcile_loop(app: FastAPI):
    """Periodically check stale pending MockPay orders in case a webhook was dropped."""
    provider = MockPayProvider(app)
    while True:
        await asyncio.sleep(30)
        try:
            with SessionLocal() as db:
                reconcile_stale_orders(db, provider)
        except Exception:
            pass


@asynccontextmanager
async def lifespan(app: FastAPI):
    if not settings.debug and settings.secret_key == "dev-insecure-secret-key-change-me":
        logging.warning(
            "SECRET_KEY is set to the insecure default value while DEBUG is false. "
            "Set a strong random SECRET_KEY in your environment before exposing this app."
        )
    init_db()
    init_mockpay_db()
    set_webhook_app(app)
    start_scheduler(app)
    task = asyncio.create_task(_reconcile_loop(app)) if get_scheduler_mode() == "internal" else None
    try:
        yield
    finally:
        stop_scheduler(app)
        if task is not None:
            task.cancel()


def create_app() -> FastAPI:
    app = FastAPI(title=settings.app_name, debug=settings.debug, lifespan=lifespan)
    app.state.templates = templates

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.middleware("http")
    async def cookie_cleanup_middleware(request: Request, call_next):
        response: Response = await call_next(request)
        if getattr(request.state, "set_csrf_cookie", False):
            response.set_cookie(
                key=CSRF_COOKIE,
                value=request.state.csrf_token,
                max_age=SESSION_MAX_AGE * 7,
                httponly=True,
                samesite="lax",
                secure=settings.cookie_secure,
            )
        if getattr(request.state, "clear_flash_cookie", False):
            response.delete_cookie(key=FLASH_COOKIE, httponly=True, samesite="lax", secure=settings.cookie_secure)
        return response

    @app.exception_handler(AuthRedirectException)
    async def auth_redirect_handler(request: Request, exc: AuthRedirectException):
        if request.headers.get("HX-Request") == "true":
            encoded = quote(safe_next_url(exc.next_url), safe="/")
            return Response(status_code=200, headers={"HX-Redirect": f"/login?next={encoded}"})
        return build_login_redirect(exc.next_url, expired=exc.expired)

    def _wants_json(request: Request) -> bool:
        path = request.url.path or ""
        if path.startswith(("/internal/", "/health", "/mockpay/api/", "/webhooks/")):
            return True
        accept = (request.headers.get("accept") or "").lower()
        return "application/json" in accept and "text/html" not in accept

    def _waking_up_response(request: Request, exc: Exception):
        if _wants_json(request):
            return JSONResponse(
                status_code=503,
                headers={"Retry-After": "3"},
                content={
                    "status": "waking_up",
                    "detail": "Database is waking up. Please retry in a few seconds.",
                    "error": str(exc),
                },
            )
        return templates.TemplateResponse(
            request=request,
            name="errors/waking_up.html",
            status_code=503,
            headers={"Retry-After": "3"},
        )

    @app.exception_handler(OperationalError)
    @app.exception_handler(InterfaceError)
    async def transient_db_error_handler(request: Request, exc: Exception):
        logging.warning("Transient database error on %s: %s", request.url.path, exc)
        return _waking_up_response(request, exc)

    @app.exception_handler(DBAPIError)
    async def dbapi_error_handler(request: Request, exc: DBAPIError):
        if is_transient_db_error(exc):
            logging.warning("Transient DBAPI error on %s: %s", request.url.path, exc)
            return _waking_up_response(request, exc)
        logging.exception("Database error on %s", request.url.path)
        return templates.TemplateResponse(
            request=request,
            name="errors/500.html",
            status_code=500,
        )

    def _health_response():
        """Verify application and database connectivity."""
        try:
            with SessionLocal() as db:
                db.execute(text("SELECT 1"))
            return {"status": "ok", "app": settings.app_name}
        except Exception as exc:
            status = "waking_up" if is_transient_db_error(exc) else "error"
            return JSONResponse(
                status_code=503,
                headers={"Retry-After": "3"} if status == "waking_up" else None,
                content={"status": status, "detail": str(exc)},
            )

    @app.get("/health", tags=["system"])
    def health_check():
        return _health_response()

    @app.get("/healthz", tags=["system"])
    def healthz_check():
        return _health_response()

    @app.get("/", tags=["system"])
    def root_index(user: User | None = Depends(get_current_user_optional)):
        if user:
            return RedirectResponse(url="/dashboard", status_code=303)
        return RedirectResponse(url="/login", status_code=303)

    app.include_router(auth_routes.router)
    app.include_router(dashboard.router)
    app.include_router(customers.router)
    app.include_router(items.router)
    app.include_router(invoices.router)
    app.include_router(payments.router)
    app.include_router(public.router)
    app.include_router(scan.router)
    app.include_router(recurring.router)
    app.include_router(reminders.router)
    app.include_router(assistant.router)
    app.include_router(cron.router)

    # Decoupled MockPay payment gateway module
    app.include_router(mockpay_api.router)
    app.include_router(mockpay_checkout.router)
    app.include_router(mockpay_control.router)

    @app.exception_handler(404)
    async def not_found_handler(request: Request, _exc):
        return templates.TemplateResponse(
            request=request,
            name="errors/404.html",
            status_code=404,
        )

    @app.exception_handler(500)
    async def server_error_handler(request: Request, _exc):
        return templates.TemplateResponse(
            request=request,
            name="errors/500.html",
            status_code=500,
        )

    return app
