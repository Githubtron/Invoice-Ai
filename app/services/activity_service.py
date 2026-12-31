"""Dashboard activity feed logging and daily automation summaries."""

from datetime import datetime, time, timezone

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import ActivityLog, ScanRecord


def log_activity(
    db: Session,
    user_id: int,
    event_type: str,
    title: str,
    *,
    detail: str | None = None,
    link_url: str | None = None,
) -> ActivityLog:
    entry = ActivityLog(
        user_id=user_id,
        event_type=event_type,
        title=title.strip()[:255],
        detail=(detail.strip() if detail else None),
        link_url=(link_url.strip()[:255] if link_url else None),
    )
    db.add(entry)
    db.flush()
    return entry


def get_dashboard_activity_feed(db: Session, user_id: int, limit: int = 10) -> dict:
    """Return today's automation summary badges and latest activity events for a user."""
    now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
    day_start = datetime.combine(now_utc.date(), time.min)

    scan_from_activity = (
        db.scalar(
            select(func.count(ActivityLog.id)).where(
                ActivityLog.user_id == user_id,
                ActivityLog.event_type == "scan_auto_created",
                ActivityLog.created_at >= day_start,
            )
        )
        or 0
    )
    scan_from_records = (
        db.scalar(
            select(func.count(ScanRecord.id)).where(
                ScanRecord.user_id == user_id,
                ScanRecord.status == "auto_created",
                ScanRecord.created_at >= day_start,
            )
        )
        or 0
    )
    auto_created_today = max(scan_from_activity, scan_from_records)

    recurring_today = (
        db.scalar(
            select(func.count(ActivityLog.id)).where(
                ActivityLog.user_id == user_id,
                ActivityLog.event_type == "recurring_created",
                ActivityLog.created_at >= day_start,
            )
        )
        or 0
    )
    reminders_today = (
        db.scalar(
            select(func.count(ActivityLog.id)).where(
                ActivityLog.user_id == user_id,
                ActivityLog.event_type == "reminder_sent",
                ActivityLog.created_at >= day_start,
            )
        )
        or 0
    )
    quick_add_today = (
        db.scalar(
            select(func.count(ActivityLog.id)).where(
                ActivityLog.user_id == user_id,
                ActivityLog.event_type == "quick_add_created",
                ActivityLog.created_at >= day_start,
            )
        )
        or 0
    )

    summary_badges: list[dict] = []
    if auto_created_today > 0:
        noun = "invoice" if auto_created_today == 1 else "invoices"
        summary_badges.append(
            {"label": f"{auto_created_today} {noun} auto-created today", "tone": "paid"}
        )
    if recurring_today > 0:
        noun = "invoice" if recurring_today == 1 else "invoices"
        summary_badges.append(
            {"label": f"{recurring_today} recurring {noun} generated today", "tone": "unpaid"}
        )
    if quick_add_today > 0:
        noun = "draft" if quick_add_today == 1 else "drafts"
        summary_badges.append(
            {"label": f"{quick_add_today} quick-add {noun} today", "tone": "draft"}
        )
    if reminders_today > 0:
        noun = "reminder" if reminders_today == 1 else "reminders"
        summary_badges.append(
            {"label": f"{reminders_today} {noun} sent today", "tone": "partially_paid"}
        )

    events = db.scalars(
        select(ActivityLog)
        .where(ActivityLog.user_id == user_id)
        .order_by(ActivityLog.created_at.desc(), ActivityLog.id.desc())
        .limit(limit)
    ).all()

    return {
        "auto_created_today": auto_created_today,
        "recurring_today": recurring_today,
        "quick_add_today": quick_add_today,
        "reminders_today": reminders_today,
        "summary_badges": summary_badges,
        "events": events,
    }
