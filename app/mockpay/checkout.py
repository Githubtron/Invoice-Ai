"""MockPay hosted checkout UI routes (UPI, Card + 3DS OTP, Netbanking)."""

import secrets
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from app.mockpay.api import _serialize_payment
from app.mockpay.store import (
    calculate_fees,
    consume_control_flags,
    consume_forced_outcome,
    get_mpay_conn,
    init_mockpay_db,
    is_order_expired,
    row_to_dict,
    utcnow_iso,
)
from app.mockpay.webhook import schedule_webhook

router = APIRouter(prefix="/mockpay/checkout", tags=["mockpay-checkout"])


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _luhn_valid(digits: str) -> bool:
    if not digits.isdigit() or len(digits) < 13 or len(digits) > 19:
        return False
    total = 0
    reverse = digits[::-1]
    for idx, ch in enumerate(reverse):
        d = int(ch)
        if idx % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def _detect_network(digits: str) -> str:
    if digits.startswith("4"):
        return "Visa"
    if digits.startswith(("51", "52", "53", "54", "55")):
        return "Mastercard"
    if digits.startswith(("60", "65", "81", "82")):
        return "RuPay"
    return "Card"


def _callback_with_params(callback_url: str, order_id: str, payment_id: str) -> str:
    if not callback_url:
        return f"/mockpay/checkout/{order_id}"
    sep = "&" if "?" in callback_url else "?"
    return f"{callback_url}{sep}{urlencode({'order_id': order_id, 'payment_id': payment_id})}"


def _emit_payment_webhooks(order: dict, payment: dict, flags: dict) -> None:
    """Emit authorized + captured/failed webhooks, respecting demo control panel flags."""
    delay = float(flags.get("webhook_delay_seconds") or 0.0)
    drop = bool(flags.get("drop_next_webhook"))
    dup = bool(flags.get("duplicate_next_webhook"))
    ooo = bool(flags.get("out_of_order_next"))
    serialized = _serialize_payment(payment)

    if payment["status"] == "captured":
        if ooo:
            schedule_webhook("payment.captured", order, payment=serialized, delay_seconds=delay, drop=drop, duplicate=dup)
            schedule_webhook("payment.authorized", order, payment=serialized, delay_seconds=delay + 0.15, drop=drop, duplicate=False)
        else:
            schedule_webhook("payment.authorized", order, payment=serialized, delay_seconds=delay, drop=drop, duplicate=False)
            schedule_webhook("payment.captured", order, payment=serialized, delay_seconds=delay + 0.05, drop=drop, duplicate=dup)
    elif payment["status"] == "failed":
        schedule_webhook("payment.failed", order, payment=serialized, delay_seconds=delay, drop=drop, duplicate=dup)


def _finalize_payment(payment_id: str, success: bool, error_code: str | None = None, error_desc: str | None = None) -> tuple[dict, dict]:
    now = utcnow_iso()
    with get_mpay_conn() as conn:
        pay = row_to_dict(conn.execute("SELECT * FROM mpay_payments WHERE payment_id = ?", (payment_id,)).fetchone())
        order = row_to_dict(conn.execute("SELECT * FROM mpay_orders WHERE order_id = ?", (pay["order_id"],)).fetchone())

        new_status = "captured" if success else "failed"
        new_order_status = "paid" if success else "attempted"
        fee, tax_fee, net = calculate_fees(pay["amount"]) if success else (0, 0, 0)

        conn.execute(
            """
            UPDATE mpay_payments
            SET status = ?, fee_paise = ?, tax_on_fee = ?, net_payout = ?,
                error_code = ?, error_description = ?, updated_at = ?
            WHERE payment_id = ?
            """,
            (new_status, fee, tax_fee, net, error_code, error_desc, now, payment_id),
        )
        conn.execute("UPDATE mpay_orders SET status = ? WHERE order_id = ?", (new_order_status, order["order_id"]))

        updated_pay = row_to_dict(conn.execute("SELECT * FROM mpay_payments WHERE payment_id = ?", (payment_id,)).fetchone())
        updated_order = row_to_dict(conn.execute("SELECT * FROM mpay_orders WHERE order_id = ?", (order["order_id"],)).fetchone())

    flags = consume_control_flags()
    _emit_payment_webhooks(updated_order, updated_pay, flags)
    return updated_order, updated_pay


@router.get("/{order_id}", response_class=HTMLResponse)
def checkout_home(
    request: Request,
    order_id: str,
    failed_payment_id: str | None = None,
    error: str | None = None,
):
    init_mockpay_db()
    templates = request.app.state.templates
    with get_mpay_conn() as conn:
        order = row_to_dict(conn.execute("SELECT * FROM mpay_orders WHERE order_id = ?", (order_id,)).fetchone())
        if not order:
            return templates.TemplateResponse(request=request, name="errors/404.html", status_code=404)
        failed_payment = None
        if failed_payment_id:
            failed_payment = row_to_dict(
                conn.execute("SELECT * FROM mpay_payments WHERE payment_id = ?", (failed_payment_id,)).fetchone()
            )

    expired = is_order_expired(order)
    fee, tax_fee, net = calculate_fees(order["amount"])

    return templates.TemplateResponse(
        request=request,
        name="mockpay/checkout.html",
        context={
            "request": request,
            "order": order,
            "expired": expired,
            "failed_payment": failed_payment,
            "error": error,
            "fee": fee,
            "tax_fee": tax_fee,
            "net_payout": net,
            "banks": [
                "HDFC Bank",
                "State Bank of India",
                "ICICI Bank",
                "Axis Bank",
                "Kotak Mahindra Bank",
                "Demo Down Bank (Outage)",
            ],
        },
    )


# --- UPI Flow ---


@router.post("/{order_id}/upi")
def start_upi_payment(
    request: Request,
    order_id: str,
    upi_id: str = Form(""),
):
    init_mockpay_db()
    clean_upi = upi_id.strip().lower()
    with get_mpay_conn() as conn:
        order = row_to_dict(conn.execute("SELECT * FROM mpay_orders WHERE order_id = ?", (order_id,)).fetchone())
    if not order:
        return RedirectResponse(url="/", status_code=303)
    if is_order_expired(order) or order["status"] == "paid":
        return RedirectResponse(url=f"/mockpay/checkout/{order_id}", status_code=303)

    if "@" not in clean_upi or len(clean_upi) < 5 or " " in clean_upi:
        return RedirectResponse(
            url=f"/mockpay/checkout/{order_id}?error=Please+enter+a+valid+UPI+ID+(e.g.+success@upi)",
            status_code=303,
        )

    forced = consume_forced_outcome()
    scenario = "success"
    delay_sec = 0.4

    if forced != "normal":
        if forced == "always_fail":
            scenario = "declined"
        elif forced == "timeout":
            scenario = "timeout"
        elif forced == "pending_then_success":
            scenario = "pending_success"
            delay_sec = 2.5
        else:
            scenario = "success"
    else:
        if clean_upi.startswith("fail@"):
            scenario = "declined"
        elif clean_upi.startswith("timeout@"):
            scenario = "timeout"
            delay_sec = 1.2
        elif clean_upi.startswith("pending@"):
            scenario = "pending_success"
            delay_sec = 2.5

    payment_id = f"mpay_pay_{secrets.token_hex(6)}"
    now = utcnow_iso()
    ready_at = (_utcnow() + timedelta(seconds=delay_sec)).isoformat()

    with get_mpay_conn() as conn:
        conn.execute(
            """
            INSERT INTO mpay_payments
            (payment_id, order_id, amount, currency, method, status, upi_id, scenario, ready_at, created_at, updated_at)
            VALUES (?, ?, ?, ?, 'upi', 'created', ?, ?, ?, ?, ?)
            """,
            (payment_id, order_id, order["amount"], order["currency"], clean_upi, scenario, ready_at, now, now),
        )
        conn.execute("UPDATE mpay_orders SET status = 'attempted' WHERE order_id = ?", (order_id,))

    return RedirectResponse(url=f"/mockpay/checkout/{order_id}/upi-wait/{payment_id}", status_code=303)


@router.get("/{order_id}/upi-wait/{payment_id}", response_class=HTMLResponse)
def upi_waiting_screen(request: Request, order_id: str, payment_id: str):
    init_mockpay_db()
    with get_mpay_conn() as conn:
        order = row_to_dict(conn.execute("SELECT * FROM mpay_orders WHERE order_id = ?", (order_id,)).fetchone())
        pay = row_to_dict(conn.execute("SELECT * FROM mpay_payments WHERE payment_id = ?", (payment_id,)).fetchone())
    if not order or not pay:
        return request.app.state.templates.TemplateResponse(request=request, name="errors/404.html", status_code=404)

    return request.app.state.templates.TemplateResponse(
        request=request,
        name="mockpay/upi_wait.html",
        context={"request": request, "order": order, "payment": pay},
    )


@router.get("/{order_id}/poll/{payment_id}")
def poll_payment_status(order_id: str, payment_id: str):
    init_mockpay_db()
    with get_mpay_conn() as conn:
        order = row_to_dict(conn.execute("SELECT * FROM mpay_orders WHERE order_id = ?", (order_id,)).fetchone())
        pay = row_to_dict(conn.execute("SELECT * FROM mpay_payments WHERE payment_id = ?", (payment_id,)).fetchone())
    if not order or not pay:
        return JSONResponse(status_code=404, content={"status": "not_found"})

    if pay["status"] in ("captured", "failed"):
        target = (
            _callback_with_params(order["callback_url"], order_id, payment_id)
            if pay["status"] == "captured"
            else f"/mockpay/checkout/{order_id}?failed_payment_id={payment_id}"
        )
        return {"status": pay["status"], "redirect_url": target}

    ready_at = datetime.fromisoformat(pay["ready_at"]) if pay["ready_at"] else _utcnow()
    if _utcnow() < ready_at:
        return {"status": "pending"}

    scenario = pay["scenario"]
    if scenario in ("success", "pending_success"):
        updated_order, updated_pay = _finalize_payment(payment_id, success=True)
        return {
            "status": updated_pay["status"],
            "redirect_url": _callback_with_params(updated_order["callback_url"], order_id, payment_id),
        }

    err_map = {
        "declined": ("UPI_DECLINED", "UPI payment was declined by your bank."),
        "timeout": ("UPI_TIMEOUT", "UPI approval timed out before confirmation."),
    }
    code, desc = err_map.get(scenario, ("PAYMENT_FAILED", "Payment failed."))
    _, updated_pay = _finalize_payment(payment_id, success=False, error_code=code, error_desc=desc)
    return {
        "status": updated_pay["status"],
        "redirect_url": f"/mockpay/checkout/{order_id}?failed_payment_id={payment_id}",
    }


# --- Card + 3DS OTP Flow ---


@router.post("/{order_id}/card")
def start_card_payment(
    order_id: str,
    card_number: str = Form(""),
    expiry: str = Form(""),
    cvv: str = Form(""),
):
    init_mockpay_db()
    with get_mpay_conn() as conn:
        order = row_to_dict(conn.execute("SELECT * FROM mpay_orders WHERE order_id = ?", (order_id,)).fetchone())
    if not order or is_order_expired(order):
        return RedirectResponse(url=f"/mockpay/checkout/{order_id}", status_code=303)

    digits = "".join(ch for ch in card_number if ch.isdigit())
    # Never store full card number or CVV; keep only last4 and network
    last4 = digits[-4:] if len(digits) >= 4 else "0000"
    network = _detect_network(digits)

    # Validate Luhn + expiry + CVV
    if not _luhn_valid(digits):
        return RedirectResponse(
            url=f"/mockpay/checkout/{order_id}?error=Invalid+card+number+(Luhn+check+failed)",
            status_code=303,
        )
    if len(cvv.strip()) not in (3, 4) or not cvv.strip().isdigit():
        return RedirectResponse(
            url=f"/mockpay/checkout/{order_id}?error=Enter+a+valid+3+or+4+digit+CVV",
            status_code=303,
        )

    exp_clean = expiry.strip()
    try:
        mm_s, yy_s = exp_clean.split("/")
        mm_i, yy_i = int(mm_s), int(yy_s)
        if yy_i < 100:
            yy_i += 2000
        if mm_i < 1 or mm_i > 12:
            raise ValueError("month")
        now = _utcnow()
        is_past_exp = (yy_i < now.year) or (yy_i == now.year and mm_i < now.month)
    except Exception:
        return RedirectResponse(
            url=f"/mockpay/checkout/{order_id}?error=Enter+expiry+as+MM/YY",
            status_code=303,
        )

    forced = consume_forced_outcome()
    scenario = "success"
    if forced != "normal":
        scenario = {
            "always_succeed": "success",
            "always_fail": "card_declined",
            "timeout": "timeout",
            "pending_then_success": "pending_success",
        }.get(forced, "success")
    else:
        if digits == "4000000000000069" or is_past_exp:
            scenario = "expired_card"
        elif digits == "4000000000000002":
            scenario = "card_declined"
        elif digits == "4000000000000127":
            scenario = "insufficient_funds"
        elif digits == "5500000000000004":
            scenario = "pending_success"

    payment_id = f"mpay_pay_{secrets.token_hex(6)}"
    now_iso = utcnow_iso()
    with get_mpay_conn() as conn:
        conn.execute(
            """
            INSERT INTO mpay_payments
            (payment_id, order_id, amount, currency, method, status, card_last4, card_network, scenario, ready_at, created_at, updated_at)
            VALUES (?, ?, ?, ?, 'card', 'created', ?, ?, ?, ?, ?, ?)
            """,
            (payment_id, order_id, order["amount"], order["currency"], last4, network, scenario, now_iso, now_iso, now_iso),
        )
        conn.execute("UPDATE mpay_orders SET status = 'attempted' WHERE order_id = ?", (order_id,))

    if scenario == "expired_card":
        _finalize_payment(payment_id, success=False, error_code="EXPIRED_CARD", error_desc="Card has expired.")
        return RedirectResponse(url=f"/mockpay/checkout/{order_id}?failed_payment_id={payment_id}", status_code=303)

    return RedirectResponse(url=f"/mockpay/checkout/{order_id}/otp/{payment_id}", status_code=303)


@router.get("/{order_id}/otp/{payment_id}", response_class=HTMLResponse)
def card_otp_page(request: Request, order_id: str, payment_id: str, msg: str | None = None, err: str | None = None):
    init_mockpay_db()
    with get_mpay_conn() as conn:
        order = row_to_dict(conn.execute("SELECT * FROM mpay_orders WHERE order_id = ?", (order_id,)).fetchone())
        pay = row_to_dict(conn.execute("SELECT * FROM mpay_payments WHERE payment_id = ?", (payment_id,)).fetchone())
    if not order or not pay:
        return request.app.state.templates.TemplateResponse(request=request, name="errors/404.html", status_code=404)

    return request.app.state.templates.TemplateResponse(
        request=request,
        name="mockpay/otp.html",
        context={
            "request": request,
            "order": order,
            "payment": pay,
            "msg": msg,
            "err": err,
            "remaining_attempts": max(0, 3 - pay["otp_attempts"]),
        },
    )


@router.post("/{order_id}/otp/{payment_id}")
def submit_card_otp(
    order_id: str,
    payment_id: str,
    otp: str = Form(""),
    action: str = Form("verify"),
):
    init_mockpay_db()
    with get_mpay_conn() as conn:
        order = row_to_dict(conn.execute("SELECT * FROM mpay_orders WHERE order_id = ?", (order_id,)).fetchone())
        pay = row_to_dict(conn.execute("SELECT * FROM mpay_payments WHERE payment_id = ?", (payment_id,)).fetchone())
    if not order or not pay:
        return RedirectResponse(url="/", status_code=303)

    if action == "resend":
        return RedirectResponse(
            url=f"/mockpay/checkout/{order_id}/otp/{payment_id}?msg=New+OTP+sent+to+your+registered+mobile+(use+123456)",
            status_code=303,
        )

    if action == "abandon":
        _finalize_payment(
            payment_id,
            success=False,
            error_code="USER_ABANDONED",
            error_desc="You cancelled the 3-D Secure OTP verification.",
        )
        return RedirectResponse(url=f"/mockpay/checkout/{order_id}?failed_payment_id={payment_id}", status_code=303)

    if otp.strip() != "123456":
        attempts = pay["otp_attempts"] + 1
        with get_mpay_conn() as conn:
            conn.execute("UPDATE mpay_payments SET otp_attempts = ? WHERE payment_id = ?", (attempts, payment_id))
        if attempts >= 3:
            _finalize_payment(
                payment_id,
                success=False,
                error_code="WRONG_OTP",
                error_desc="Too many wrong OTP attempts.",
            )
            return RedirectResponse(url=f"/mockpay/checkout/{order_id}?failed_payment_id={payment_id}", status_code=303)
        return RedirectResponse(
            url=f"/mockpay/checkout/{order_id}/otp/{payment_id}?err=Incorrect+OTP.+{3 - attempts}+attempt(s)+left+(test+OTP:+123456)",
            status_code=303,
        )

    scenario = pay["scenario"]
    if scenario == "card_declined":
        _finalize_payment(payment_id, success=False, error_code="CARD_DECLINED", error_desc="Your bank declined the card transaction.")
        return RedirectResponse(url=f"/mockpay/checkout/{order_id}?failed_payment_id={payment_id}", status_code=303)
    if scenario == "insufficient_funds":
        _finalize_payment(payment_id, success=False, error_code="INSUFFICIENT_FUNDS", error_desc="Insufficient funds on card.")
        return RedirectResponse(url=f"/mockpay/checkout/{order_id}?failed_payment_id={payment_id}", status_code=303)
    if scenario == "timeout":
        _finalize_payment(payment_id, success=False, error_code="GATEWAY_TIMEOUT", error_desc="Issuer bank timed out.")
        return RedirectResponse(url=f"/mockpay/checkout/{order_id}?failed_payment_id={payment_id}", status_code=303)

    updated_order, _ = _finalize_payment(payment_id, success=True)
    return RedirectResponse(url=_callback_with_params(updated_order["callback_url"], order_id, payment_id), status_code=303)


# --- Netbanking Flow ---


@router.post("/{order_id}/netbanking")
def start_netbanking(
    order_id: str,
    bank_name: str = Form("HDFC Bank"),
):
    init_mockpay_db()
    with get_mpay_conn() as conn:
        order = row_to_dict(conn.execute("SELECT * FROM mpay_orders WHERE order_id = ?", (order_id,)).fetchone())
    if not order or is_order_expired(order):
        return RedirectResponse(url=f"/mockpay/checkout/{order_id}", status_code=303)

    payment_id = f"mpay_pay_{secrets.token_hex(6)}"
    now_iso = utcnow_iso()
    with get_mpay_conn() as conn:
        conn.execute(
            """
            INSERT INTO mpay_payments
            (payment_id, order_id, amount, currency, method, status, bank_name, scenario, created_at, updated_at)
            VALUES (?, ?, ?, ?, 'netbanking', 'created', ?, 'netbanking', ?, ?)
            """,
            (payment_id, order_id, order["amount"], order["currency"], bank_name, now_iso, now_iso),
        )
        conn.execute("UPDATE mpay_orders SET status = 'attempted' WHERE order_id = ?", (order_id,))

    if "Down" in bank_name:
        _finalize_payment(payment_id, success=False, error_code="BANK_DOWN", error_desc=f"{bank_name} is currently unavailable.")
        return RedirectResponse(url=f"/mockpay/checkout/{order_id}?failed_payment_id={payment_id}", status_code=303)

    return RedirectResponse(url=f"/mockpay/checkout/{order_id}/bank/{payment_id}", status_code=303)


@router.get("/{order_id}/bank/{payment_id}", response_class=HTMLResponse)
def netbanking_page(request: Request, order_id: str, payment_id: str):
    init_mockpay_db()
    with get_mpay_conn() as conn:
        order = row_to_dict(conn.execute("SELECT * FROM mpay_orders WHERE order_id = ?", (order_id,)).fetchone())
        pay = row_to_dict(conn.execute("SELECT * FROM mpay_payments WHERE payment_id = ?", (payment_id,)).fetchone())
    if not order or not pay:
        return request.app.state.templates.TemplateResponse(request=request, name="errors/404.html", status_code=404)

    return request.app.state.templates.TemplateResponse(
        request=request,
        name="mockpay/netbanking.html",
        context={"request": request, "order": order, "payment": pay},
    )


@router.post("/{order_id}/bank/{payment_id}")
def submit_netbanking(
    order_id: str,
    payment_id: str,
    decision: str = Form("approve"),
):
    init_mockpay_db()
    with get_mpay_conn() as conn:
        order = row_to_dict(conn.execute("SELECT * FROM mpay_orders WHERE order_id = ?", (order_id,)).fetchone())
    if not order:
        return RedirectResponse(url="/", status_code=303)

    if decision == "approve":
        if consume_forced_outcome() == "always_fail":
            _finalize_payment(payment_id, success=False, error_code="BANK_DECLINED", error_desc="Forced failure via Control Panel.")
            return RedirectResponse(url=f"/mockpay/checkout/{order_id}?failed_payment_id={payment_id}", status_code=303)
        updated_order, _ = _finalize_payment(payment_id, success=True)
        return RedirectResponse(url=_callback_with_params(updated_order["callback_url"], order_id, payment_id), status_code=303)

    err_code = "USER_ABANDONED" if decision == "abandon" else "BANK_DECLINED"
    err_desc = "You cancelled the netbanking payment." if decision == "abandon" else "Bank rejected the authorization."
    _finalize_payment(payment_id, success=False, error_code=err_code, error_desc=err_desc)
    return RedirectResponse(url=f"/mockpay/checkout/{order_id}?failed_payment_id={payment_id}", status_code=303)
