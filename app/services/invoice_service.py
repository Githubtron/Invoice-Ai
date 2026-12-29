import secrets
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from typing import Iterable

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.models import (
    Customer,
    Invoice,
    InvoiceItem,
    PaymentAttempt,
    PaymentEvent,
    PaymentOrder,
    Refund,
    User,
)


def parse_rupees_to_paise(raw: str | float | int | None) -> int:
    """Convert a rupee string/number (e.g. '1250.50') to exact integer paise."""
    if raw is None:
        return 0
    cleaned = str(raw).strip().replace(",", "").replace("₹", "")
    if not cleaned:
        return 0
    try:
        dec = Decimal(cleaned)
    except InvalidOperation:
        return 0
    paise = int((dec * 100).quantize(Decimal("1")))
    return max(0, paise)


def parse_signed_round_off_to_paise(raw: str | float | int | None) -> int:
    """Parse a signed printed round-off rupee amount to integer paise, clamped strictly to ±₹1.00."""
    if raw is None:
        return 0
    cleaned = (
        str(raw)
        .strip()
        .replace(",", "")
        .replace("₹", "")
        .replace("Rs.", "")
        .replace("Rs", "")
        .replace("+", "")
        .strip()
    )
    if not cleaned:
        return 0
    try:
        dec = Decimal(cleaned)
    except InvalidOperation:
        return 0
    paise = int((dec * 100).quantize(Decimal("1")))
    return max(-100, min(100, paise))


def generate_invoice_number(db: Session, user_id: int) -> str:
    """Generate the next unique invoice number like INV-202611-0101."""
    prefix = f"INV-{date.today().strftime('%Y%m')}-{user_id:02d}"
    existing = db.scalars(
        select(Invoice.invoice_number)
        .where(Invoice.invoice_number.like(f"{prefix}%"))
        .order_by(Invoice.invoice_number.desc())
    ).all()

    max_seq = 0
    for num in existing:
        tail = num.replace(prefix, "")
        if tail.isdigit():
            max_seq = max(max_seq, int(tail))
    return f"{prefix}{max_seq + 1:02d}"


def build_invoice_items_from_lists(
    descriptions: list[str],
    quantities: list[str],
    unit_prices_rupees: list[str],
    tax_rates: list[str],
    categories: list[str] | None = None,
    default_tax: float = 18.0,
) -> list[InvoiceItem]:
    items: list[InvoiceItem] = []
    categories = categories or []
    for idx, desc in enumerate(descriptions):
        clean_desc = desc.strip()
        if not clean_desc:
            continue
        try:
            qty = max(0.01, float(quantities[idx])) if idx < len(quantities) and quantities[idx] else 1.0
        except ValueError:
            qty = 1.0

        price_paise = parse_rupees_to_paise(unit_prices_rupees[idx] if idx < len(unit_prices_rupees) else "0")

        try:
            tax = float(tax_rates[idx]) if idx < len(tax_rates) and tax_rates[idx] != "" else default_tax
        except ValueError:
            tax = default_tax
        tax = max(0.0, min(100.0, tax))

        cat = categories[idx].strip() if idx < len(categories) and categories[idx] else ""
        if not cat:
            from app.services.categorizer import predict_category
            cat = predict_category(clean_desc)
        items.append(
            InvoiceItem(
                description=clean_desc,
                quantity=qty,
                unit_price=price_paise,
                tax_rate=tax,
                category=cat,
            )
        )
    return items


def record_manual_payment(
    db: Session,
    invoice: Invoice,
    amount_paise: int,
    method: str = "manual",
    reference: str = "",
) -> PaymentAttempt:
    """Record an offline/manual payment (cash, bank transfer, counter UPI)."""
    order = PaymentOrder(
        invoice_id=invoice.id,
        mockpay_order_id=f"manual_ord_{secrets.token_hex(6)}",
        amount=amount_paise,
        currency="INR",
        receipt=reference.strip() or invoice.invoice_number,
        status="paid",
    )
    db.add(order)
    db.flush()

    attempt = PaymentAttempt(
        order_id=order.id,
        mockpay_payment_id=f"manual_pay_{secrets.token_hex(6)}",
        method=method,
        amount=amount_paise,
        status="captured",
        upi_id=reference.strip() if method == "upi" and reference.strip() else None,
        bank_name=reference.strip() if method == "netbanking" and reference.strip() else None,
    )
    db.add(attempt)
    db.flush()

    db.add(
        PaymentEvent(
            event_id=f"evt_manual_{secrets.token_hex(8)}",
            event_type="payment.captured",
            payment_id=attempt.id,
            order_id=order.id,
            payload=f'{{"order_id": "{order.mockpay_order_id}", "amount": {amount_paise}, "method": "{method}"}}',
            signature="manual",
            processed=True,
        )
    )
    return attempt


def process_manual_refund(
    db: Session,
    attempt: PaymentAttempt,
    amount_paise: int,
    reason: str = "",
) -> Refund:
    """Record a refund against a captured payment attempt."""
    already_refunded = sum(r.amount for r in attempt.refunds if r.status == "processed")
    refundable = max(0, attempt.amount - already_refunded)
    refund_amt = min(amount_paise, refundable)

    refund = Refund(
        payment_id=attempt.id,
        amount=refund_amt,
        reason=reason.strip() or "Merchant refund",
        status="processed",
        mockpay_refund_id=f"manual_rfnd_{secrets.token_hex(6)}",
    )
    db.add(refund)

    if already_refunded + refund_amt >= attempt.amount:
        attempt.status = "refunded"

    db.add(
        PaymentEvent(
            event_id=f"evt_rfnd_{secrets.token_hex(8)}",
            event_type="refund.processed",
            payment_id=attempt.id,
            order_id=attempt.order_id,
            payload=f'{{"payment_id": "{attempt.mockpay_payment_id}", "refund_amount": {refund_amt}}}',
            signature="manual",
            processed=True,
        )
    )
    return refund


def load_user_invoices(db: Session, user_id: int) -> list[Invoice]:
    return db.scalars(
        select(Invoice)
        .where(Invoice.user_id == user_id)
        .options(
            selectinload(Invoice.customer),
            selectinload(Invoice.items),
            selectinload(Invoice.payment_orders)
            .selectinload(PaymentOrder.attempts)
            .selectinload(PaymentAttempt.refunds),
        )
        .order_by(Invoice.issue_date.desc(), Invoice.id.desc())
    ).all()


def get_dashboard_metrics(db: Session, user: User) -> dict:
    invoices = load_user_invoices(db, user.id)
    today = date.today()
    month_start = today.replace(day=1)

    owed_paise = 0
    paid_this_month_paise = 0
    overdue_count = 0
    overdue_paise = 0
    draft_count = 0

    status_totals = {
        "paid": {"label": "Paid", "count": 0, "amount": 0, "color": "#15803d"},
        "partially_paid": {"label": "Partial", "count": 0, "amount": 0, "color": "#0369a1"},
        "unpaid": {"label": "Unpaid", "count": 0, "amount": 0, "color": "#d97706"},
        "overdue": {"label": "Overdue", "count": 0, "amount": 0, "color": "#b91c1c"},
        "draft": {"label": "Draft", "count": 0, "amount": 0, "color": "#64748b"},
    }

    who_owes_me = []

    for inv in invoices:
        st = inv.status
        if st in ("unpaid", "partially_paid", "overdue"):
            bal = inv.balance_due_paise
            owed_paise += bal
            who_owes_me.append(inv)
        if st == "overdue":
            overdue_count += 1
            overdue_paise += inv.balance_due_paise
        if st == "draft":
            draft_count += 1

        if st in status_totals:
            status_totals[st]["count"] += 1
            status_totals[st]["amount"] += inv.total_paise

        # Payments captured this month
        for order in inv.payment_orders:
            for attempt in order.attempts:
                if attempt.status in ("captured", "refunded") and attempt.created_at.date() >= month_start:
                    refunded = sum(r.amount for r in attempt.refunds if r.status == "processed")
                    paid_this_month_paise += max(0, attempt.amount - refunded)

    max_chart_amount = max([v["amount"] for v in status_totals.values()] + [1])
    chart_bars = []
    for key, info in status_totals.items():
        pct = int(round((info["amount"] / max_chart_amount) * 100)) if info["amount"] > 0 else 0
        chart_bars.append(
            {
                "status": key,
                "label": info["label"],
                "count": info["count"],
                "amount": info["amount"],
                "pct": max(4, pct) if info["amount"] > 0 else 0,
                "color": info["color"],
            }
        )

    # Sort "Who owes me" by overdue first, then highest balance due
    who_owes_me.sort(key=lambda i: (0 if i.status == "overdue" else 1, -i.balance_due_paise))

    return {
        "owed_paise": owed_paise,
        "paid_this_month_paise": paid_this_month_paise,
        "overdue_count": overdue_count,
        "overdue_paise": overdue_paise,
        "draft_count": draft_count,
        "chart_bars": chart_bars,
        "who_owes_me": who_owes_me[:6],
        "invoice_count": len(invoices),
    }
