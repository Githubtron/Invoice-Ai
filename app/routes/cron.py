"""External cron endpoint (POST /internal/cron) for free hosting (SCHEDULER_MODE=external)."""

import hmac
import logging
import time

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app.config import get_base_url, get_cron_secret
from app.database import get_db
from app.mockpay.provider import MockPayProvider
from app.mockpay.webhook import retry_pending_webhooks
from app.models import CronRunLog
from app.services.payment_service import reconcile_stale_orders
from app.services.recurring_service import process_due_recurring_invoices
from app.services.reminder_service import process_overdue_reminders

logger = logging.getLogger("invoiceai.cron")

router = APIRouter(prefix="/internal", tags=["internal"])


def _extract_cron_secret(request: Request) -> str:
    header_val = (request.headers.get("X-Cron-Secret") or "").strip()
    if header_val:
        return header_val
    auth = (request.headers.get("Authorization") or "").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return ""


@router.post("/cron")
async def run_external_cron(
    request: Request,
    db: Session = Depends(get_db),
):
    """Idempotently catch up recurring invoices, overdue reminders, and pending MockPay webhooks."""
    expected = get_cron_secret()
    if not expected:
        return JSONResponse(status_code=503, content={"detail": "CRON_SECRET is not configured"})

    provided = _extract_cron_secret(request)
    if not provided or not hmac.compare_digest(provided, expected):
        return JSONResponse(status_code=401, content={"detail": "Unauthorized"})

    started = time.perf_counter()
    base_url = get_base_url(request)
    try:
        created_recurring = process_due_recurring_invoices(db)
        sent_reminders = process_overdue_reminders(db, base_url=base_url)
        webhooks_retried = await retry_pending_webhooks(max_attempts=1)
        orders_reconciled = reconcile_stale_orders(db, MockPayProvider(request.app))
        duration_ms = round((time.perf_counter() - started) * 1000.0, 2)

        run_log = CronRunLog(
            trigger="external_cron",
            status="ok",
            recurring_created=len(created_recurring),
            reminders_sent=len(sent_reminders),
            webhooks_retried=webhooks_retried,
            orders_reconciled=orders_reconciled,
            duration_ms=duration_ms,
            detail=f"base_url={base_url}",
        )
        db.add(run_log)
        db.commit()
        db.refresh(run_log)

        logger.info(
            "cron_run id=%d status=ok recurring_created=%d reminders_sent=%d webhooks_retried=%d orders_reconciled=%d duration_ms=%.2f",
            run_log.id,
            run_log.recurring_created,
            run_log.reminders_sent,
            run_log.webhooks_retried,
            run_log.orders_reconciled,
            run_log.duration_ms,
        )
        return {
            "status": "ok",
            "run_id": run_log.id,
            "recurring_created": run_log.recurring_created,
            "reminders_sent": run_log.reminders_sent,
            "webhooks_retried": run_log.webhooks_retried,
            "orders_reconciled": run_log.orders_reconciled,
            "duration_ms": run_log.duration_ms,
        }
    except Exception as exc:
        duration_ms = round((time.perf_counter() - started) * 1000.0, 2)
        db.rollback()
        try:
            err_log = CronRunLog(
                trigger="external_cron",
                status="error",
                duration_ms=duration_ms,
                detail=str(exc)[:1000],
            )
            db.add(err_log)
            db.commit()
        except Exception:
            db.rollback()
        logger.exception("cron_run status=error duration_ms=%.2f", duration_ms)
        return JSONResponse(status_code=500, content={"status": "error", "detail": str(exc)})
