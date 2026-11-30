from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, StreamingResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth import get_current_user, require_csrf
from app.database import get_db
from app.models import LLMLog, User
from app.routes.dashboard import render_app_page
from app.services.assistant_service import (
    is_llm_configured,
    run_assistant_query,
    sse_stream_text,
)

router = APIRouter(prefix="/assistant", tags=["assistant"])


@router.get("", response_class=HTMLResponse)
def assistant_page(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    recent_logs = db.scalars(
        select(LLMLog)
        .where(LLMLog.user_id == user.id)
        .order_by(LLMLog.id.desc())
        .limit(10)
    ).all()

    return render_app_page(
        request,
        "assistant.html",
        user,
        active_nav="assistant",
        context={
            "breadcrumbs": [{"label": "Dashboard", "href": "/dashboard"}, {"label": "Assistant"}],
            "api_configured": is_llm_configured(),
            "recent_logs": list(reversed(recent_logs)),
            "suggestions": [
                "Which customers have overdue invoices?",
                "Total unpaid this month?",
                "How much revenue did I collect this month?",
            ],
        },
    )


@router.post("/stream", dependencies=[Depends(require_csrf)])
def assistant_stream(
    prompt: str = Form(""),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    text, cache_hit = run_assistant_query(db, user, prompt)
    return StreamingResponse(
        sse_stream_text(text, cache_hit),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
