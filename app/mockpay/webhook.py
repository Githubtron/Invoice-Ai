"""MockPay asynchronous HMAC-SHA256 webhook signer & delivery engine."""

import asyncio
import hashlib
import hmac
import json
import secrets
from typing import Any

import httpx

from app.config import get_configured_base_url, settings
from app.mockpay.store import get_mpay_conn, init_mockpay_db, utcnow_iso

# FastAPI app reference set at startup so webhooks deliver cleanly in-process via ASGI
_asgi_app: Any = None


def set_webhook_app(app: Any) -> None:
    global _asgi_app
    _asgi_app = app


def sign_payload(raw_body: bytes, secret: str | None = None) -> str:
    sec = (secret or settings.mockpay_webhook_secret).encode("utf-8")
    return hmac.new(sec, raw_body, hashlib.sha256).hexdigest()


def verify_signature(raw_body: bytes, signature: str, secret: str | None = None) -> bool:
    expected = sign_payload(raw_body, secret=secret)
    return hmac.compare_digest(expected, signature or "")


async def _post_with_retries(
    target_url: str,
    raw_body: bytes,
    signature: str,
    log_id: int,
    max_attempts: int = 3,
    attempt_offset: int = 0,
) -> bool:
    delay = 0.25
    configured_base = get_configured_base_url()
    relative_target: str | None = None
    if target_url.startswith("/"):
        relative_target = target_url
    elif configured_base and target_url.startswith(configured_base + "/"):
        relative_target = target_url[len(configured_base) :]

    for attempt in range(1, max_attempts + 1):
        status_code = 0
        try:
            if relative_target is not None and _asgi_app is not None:
                transport = httpx.ASGITransport(app=_asgi_app)
                async with httpx.AsyncClient(transport=transport, base_url="http://invoiceai.local") as client:
                    resp = await client.post(
                        relative_target,
                        content=raw_body,
                        headers={
                            "Content-Type": "application/json",
                            "X-MockPay-Signature": signature,
                        },
                        timeout=5.0,
                    )
                    status_code = resp.status_code
            else:
                async with httpx.AsyncClient() as client:
                    resp = await client.post(
                        target_url,
                        content=raw_body,
                        headers={
                            "Content-Type": "application/json",
                            "X-MockPay-Signature": signature,
                        },
                        timeout=5.0,
                    )
                    status_code = resp.status_code
        except Exception:
            status_code = 0

        delivered = 1 if 200 <= status_code < 300 else 0
        with get_mpay_conn() as conn:
            conn.execute(
                "UPDATE mpay_webhook_logs SET attempt_count = ?, delivered = ?, last_status = ? WHERE id = ?",
                (attempt_offset + attempt, delivered, status_code, log_id),
            )
        if delivered:
            return True
        if attempt < max_attempts:
            await asyncio.sleep(delay)
            delay *= 2
    return False


async def retry_pending_webhooks(max_attempts: int = 1) -> int:
    """Retry all undelivered MockPay webhooks idempotently; returns count newly delivered."""
    init_mockpay_db()
    with get_mpay_conn() as conn:
        rows = [
            dict(r)
            for r in conn.execute(
                "SELECT id, target_url, payload, signature, attempt_count "
                "FROM mpay_webhook_logs WHERE delivered = 0 ORDER BY id ASC"
            ).fetchall()
        ]
    delivered_count = 0
    for row in rows:
        ok = await _post_with_retries(
            row["target_url"],
            row["payload"].encode("utf-8"),
            row["signature"],
            row["id"],
            max_attempts=max_attempts,
            attempt_offset=int(row["attempt_count"] or 0),
        )
        if ok:
            delivered_count += 1
    return delivered_count


def _build_event(event_type: str, order: dict, payment: dict | None = None, refund: dict | None = None) -> tuple[str, bytes, str]:
    event_id = f"evt_mpay_{secrets.token_hex(8)}"
    payload = {
        "event_id": event_id,
        "event_type": event_type,
        "created_at": utcnow_iso(),
        "order": {
            "order_id": order["order_id"],
            "amount": order["amount"],
            "currency": order["currency"],
            "receipt": order["receipt"],
            "status": order["status"],
        },
        "payment": payment,
        "refund": refund,
    }
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    sig = sign_payload(raw)
    return event_id, raw, sig


async def dispatch_webhook(
    event_type: str,
    order: dict,
    payment: dict | None = None,
    refund: dict | None = None,
    *,
    delay_seconds: float = 0.0,
    drop: bool = False,
    duplicate: bool = False,
) -> None:
    target_url = order.get("webhook_url") or "/webhooks/mockpay"
    event_id, raw, sig = _build_event(event_type, order, payment=payment, refund=refund)

    with get_mpay_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO mpay_webhook_logs
            (event_id, event_type, order_id, payment_id, target_url, payload, signature, attempt_count, delivered, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 0, 0, ?)
            """,
            (
                event_id,
                event_type,
                order["order_id"],
                payment["payment_id"] if payment else None,
                target_url,
                raw.decode("utf-8"),
                sig,
                utcnow_iso(),
            ),
        )
        log_id = cur.lastrowid

    if drop:
        return

    if delay_seconds > 0:
        await asyncio.sleep(delay_seconds)

    await _post_with_retries(target_url, raw, sig, log_id)
    if duplicate:
        await _post_with_retries(target_url, raw, sig, log_id)


def schedule_webhook(
    event_type: str,
    order: dict,
    payment: dict | None = None,
    refund: dict | None = None,
    *,
    delay_seconds: float = 0.0,
    drop: bool = False,
    duplicate: bool = False,
) -> None:
    """Schedule webhook delivery asynchronously without blocking the checkout HTTP response."""
    try:
        loop = asyncio.get_running_loop()
        loop.create_task(
            dispatch_webhook(
                event_type,
                order,
                payment=payment,
                refund=refund,
                delay_seconds=delay_seconds,
                drop=drop,
                duplicate=duplicate,
            )
        )
    except RuntimeError:
        # Outside async event loop (e.g. direct sync call)
        asyncio.run(
            dispatch_webhook(
                event_type,
                order,
                payment=payment,
                refund=refund,
                delay_seconds=delay_seconds,
                drop=drop,
                duplicate=duplicate,
            )
        )
