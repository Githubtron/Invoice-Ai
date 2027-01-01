"""APScheduler background job setup for recurring invoices and overdue reminders."""

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi import FastAPI

from app.config import get_scheduler_mode
from app.database import SessionLocal
from app.services.recurring_service import process_due_recurring_invoices
from app.services.reminder_service import process_overdue_reminders


def create_scheduler(db_factory=SessionLocal) -> AsyncIOScheduler:
    """Create an AsyncIOScheduler with recurring-invoice and overdue-reminder jobs."""
    scheduler = AsyncIOScheduler()

    def _run_recurring_tick():
        try:
            with db_factory() as db:
                process_due_recurring_invoices(db)
        except Exception:
            pass

    def _run_reminders_tick():
        try:
            with db_factory() as db:
                process_overdue_reminders(db)
        except Exception:
            pass

    scheduler.add_job(
        _run_recurring_tick,
        trigger="interval",
        minutes=15,
        id="recurring_invoices_tick",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )
    scheduler.add_job(
        _run_reminders_tick,
        trigger="interval",
        minutes=60,
        id="overdue_reminders_tick",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )
    return scheduler


def start_scheduler(app: FastAPI) -> AsyncIOScheduler | None:
    if get_scheduler_mode() == "external":
        app.state.scheduler = None
        return None
    scheduler = create_scheduler(SessionLocal)
    scheduler.start()
    app.state.scheduler = scheduler
    return scheduler


def stop_scheduler(app: FastAPI) -> None:
    scheduler = getattr(app.state, "scheduler", None)
    if scheduler is not None and scheduler.running:
        scheduler.shutdown(wait=False)
