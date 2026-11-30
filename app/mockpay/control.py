"""MockPay Demo Control Panel for simulating delays, drops, duplicates, and out-of-order webhooks."""

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from app.mockpay.store import (
    get_control_settings,
    get_mpay_conn,
    init_mockpay_db,
    update_control_settings,
)
from app.mockpay.webhook import _post_with_retries

router = APIRouter(prefix="/mockpay/control", tags=["mockpay-control"])


@router.get("", response_class=HTMLResponse)
def control_panel_page(request: Request):
    init_mockpay_db()
    cfg = get_control_settings()
    with get_mpay_conn() as conn:
        logs = [
            dict(r)
            for r in conn.execute("SELECT * FROM mpay_webhook_logs ORDER BY id DESC LIMIT 20").fetchall()
        ]
        orders = [
            dict(r)
            for r in conn.execute("SELECT * FROM mpay_orders ORDER BY created_at DESC LIMIT 15").fetchall()
        ]

    templates = request.app.state.templates
    return templates.TemplateResponse(
        request=request,
        name="mockpay/control.html",
        context={
            "request": request,
            "cfg": cfg,
            "logs": logs,
            "orders": orders,
        },
    )


@router.post("")
def update_control_panel(
    forced_outcome: str = Form("normal"),
    webhook_delay_seconds: float = Form(0.0),
    drop_next_webhook: bool = Form(False),
    duplicate_next_webhook: bool = Form(False),
    out_of_order_next: bool = Form(False),
):
    update_control_settings(
        forced_outcome=forced_outcome,
        webhook_delay_seconds=webhook_delay_seconds,
        drop_next_webhook=drop_next_webhook,
        duplicate_next_webhook=duplicate_next_webhook,
        out_of_order_next=out_of_order_next,
    )
    return RedirectResponse(url="/mockpay/control", status_code=303)


@router.post("/replay/{log_id}")
async def replay_webhook(log_id: int):
    init_mockpay_db()
    with get_mpay_conn() as conn:
        row = conn.execute("SELECT * FROM mpay_webhook_logs WHERE id = ?", (log_id,)).fetchone()
    if row:
        await _post_with_retries(
            row["target_url"],
            row["payload"].encode("utf-8"),
            row["signature"],
            log_id,
            max_attempts=1,
        )
    return RedirectResponse(url="/mockpay/control", status_code=303)
