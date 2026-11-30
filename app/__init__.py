from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import text

from app.config import settings
from app.database import SessionLocal, init_db
from app.utils import format_inr

BASE_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = BASE_DIR / "templates"
STATIC_DIR = BASE_DIR / "static"

templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
templates.env.filters["inr"] = format_inr


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    yield


def create_app() -> FastAPI:
    app = FastAPI(title=settings.app_name, debug=settings.debug, lifespan=lifespan)

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/health", tags=["system"])
    def health_check():
        """Verify application and database connectivity."""
        try:
            with SessionLocal() as db:
                db.execute(text("SELECT 1"))
            return {"status": "ok", "app": settings.app_name}
        except Exception as exc:
            return JSONResponse(
                status_code=503,
                content={"status": "error", "detail": str(exc)},
            )

    @app.get("/", response_class=HTMLResponse, tags=["system"])
    def root_index(request: Request):
        return HTMLResponse(
            content=(
                "<html><head><title>InvoiceAI</title>"
                '<link rel="stylesheet" href="/static/style.css">'
                "</head><body class='error-page'>"
                "<main class='error-card'>"
                "<h1>InvoiceAI</h1>"
                "<p>Foundation ready. Auth & dashboard shell coming in Phase 1.</p>"
                "<a class='btn' href='/health'>Check Health</a>"
                "</main></body></html>"
            )
        )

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
