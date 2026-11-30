"""Seed script for InvoiceAI demo data.

Usage:
    python seed.py
"""

import secrets
from datetime import date, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database import SessionLocal, init_db
from app.models import (
    Customer,
    Invoice,
    InvoiceItem,
    Item,
    PaymentAttempt,
    PaymentEvent,
    PaymentOrder,
    Refund,
    User,
)
from app.utils import hash_password


def _calculate_gateway_fee(amount_paise: int) -> tuple[int, int]:
    """2% gateway fee + 18% GST on fee."""
    fee = int(round(amount_paise * 0.02))
    tax = int(round(fee * 0.18))
    return fee, tax


def seed_for_user(db: Session, user: User) -> dict[str, int]:
    """Populate realistic Indian MSME sample data for a given user."""
    customers_data = [
        {
            "name": "Sharma Kirana & General Store",
            "email": "sharma.kirana@example.com",
            "phone": "9811223344",
            "address": "Shop 12, Sadar Bazaar, New Delhi 110006",
            "gst_number": "07AABCS1429B1Z1",
        },
        {
            "name": "Mehta Tech Solutions Pvt Ltd",
            "email": "accounts@mehtatech.example.com",
            "phone": "9820445566",
            "address": "402 Cyber Park, Andheri East, Mumbai 400069",
            "gst_number": "27AAACM9912K1Z5",
        },
        {
            "name": "Priya Verma Designs",
            "email": "priya@verma.example.com",
            "phone": "9900112233",
            "address": "18 Indiranagar 2nd Stage, Bengaluru 560038",
            "gst_number": "29ABCPV3321M1Z8",
        },
        {
            "name": "Patel Hardware & Electricals",
            "email": "patel.hw@example.com",
            "phone": "9879001122",
            "address": "Plot 45, GIDC Estate, Ahmedabad 382445",
            "gst_number": "24AABFP7741D1Z2",
        },
        {
            "name": "Gupta Catering Services",
            "email": "orders@guptacatering.example.com",
            "phone": "9830556677",
            "address": "78 Park Street, Kolkata 700016",
            "gst_number": "19AADFG6610N1Z9",
        },
        {
            "name": "Nair Logistics & Traders",
            "email": "billing@nairlogistics.example.com",
            "phone": "9847009988",
            "address": "MG Road, Ernakulam, Kochi 682016",
            "gst_number": "32AAACN5512P1Z4",
        },
    ]

    customers: list[Customer] = []
    for c in customers_data:
        cust = Customer(user_id=user.id, **c)
        db.add(cust)
        customers.append(cust)

    items_data = [
        {"name": "Website Maintenance (Monthly)", "description": "Hosting, backups, and security updates", "default_price": 1500000, "tax_rate": 18.0, "unit": "month"},
        {"name": "GST Filing & Bookkeeping", "description": "Monthly GSTR-1 & GSTR-3B reconciliation", "default_price": 500000, "tax_rate": 18.0, "unit": "month"},
        {"name": "Thermal Billing Paper Rolls (Pack of 20)", "description": "80mm POS receipt paper", "default_price": 120000, "tax_rate": 12.0, "unit": "pack"},
        {"name": "Custom Logo & Brand Kit", "description": "Vector logo, palette, and visiting card layout", "default_price": 1250000, "tax_rate": 18.0, "unit": "project"},
        {"name": "LED Floodlight 50W", "description": "Commercial waterproof outdoor light", "default_price": 85000, "tax_rate": 18.0, "unit": "piece"},
        {"name": "Packaging Cartons (100 pcs)", "description": "3-ply corrugated shipping boxes", "default_price": 320000, "tax_rate": 12.0, "unit": "bundle"},
    ]

    for it in items_data:
        db.add(Item(user_id=user.id, **it))

    db.flush()

    today = date.today()
    prefix = f"INV-{today.strftime('%Y%m')}"

    # 20 invoices in mixed states:
    # 6 paid, 4 unpaid, 4 overdue, 3 partially_paid, 2 draft, 1 refunded
    specs = [
        ("paid", 0, -25, -10, 0, [("Website Maintenance (Monthly)", 1, 1500000, 18.0, "Utilities")]),
        ("paid", 1, -22, -7, 0, [("GST Filing & Bookkeeping", 2, 500000, 18.0, "Salary"), ("Thermal Billing Paper Rolls (Pack of 20)", 3, 120000, 12.0, "Equipment")]),
        ("paid", 2, -18, -3, 50000, [("Custom Logo & Brand Kit", 1, 1250000, 18.0, "Marketing")]),
        ("paid", 3, -15, 0, 0, [("LED Floodlight 50W", 10, 85000, 18.0, "Equipment")]),
        ("paid", 4, -12, 3, 0, [("Packaging Cartons (100 pcs)", 4, 320000, 12.0, "Kitchen Supplies")]),
        ("paid", 5, -8, 7, 0, [("Website Maintenance (Monthly)", 1, 1500000, 18.0, "Utilities")]),

        ("unpaid", 0, -3, 12, 0, [("Thermal Billing Paper Rolls (Pack of 20)", 5, 120000, 12.0, "Equipment")]),
        ("unpaid", 1, -2, 13, 100000, [("Website Maintenance (Monthly)", 1, 1500000, 18.0, "Utilities")]),
        ("unpaid", 2, -1, 14, 0, [("Custom Logo & Brand Kit", 1, 1250000, 18.0, "Marketing")]),
        ("unpaid", 5, 0, 15, 0, [("Packaging Cartons (100 pcs)", 2, 320000, 12.0, "Transport")]),

        ("overdue", 0, -35, -20, 0, [("Thermal Billing Paper Rolls (Pack of 20)", 4, 120000, 12.0, "Equipment")]),
        ("overdue", 3, -30, -15, 0, [("LED Floodlight 50W", 6, 85000, 18.0, "Equipment")]),
        ("overdue", 4, -28, -13, 0, [("Packaging Cartons (100 pcs)", 3, 320000, 12.0, "Kitchen Supplies")]),
        ("overdue", 1, -21, -6, 0, [("GST Filing & Bookkeeping", 1, 500000, 18.0, "Other")]),

        ("partially_paid", 2, -14, 1, 0, [("Custom Logo & Brand Kit", 1, 1250000, 18.0, "Marketing")]),
        ("partially_paid", 3, -10, 5, 0, [("LED Floodlight 50W", 12, 85000, 18.0, "Equipment")]),
        ("partially_paid", 5, -5, 10, 0, [("Website Maintenance (Monthly)", 2, 1500000, 18.0, "Utilities")]),

        ("draft", 0, 0, 15, 0, [("Thermal Billing Paper Rolls (Pack of 20)", 2, 120000, 12.0, "Equipment")]),
        ("draft", 4, 0, 15, 0, [("Packaging Cartons (100 pcs)", 5, 320000, 12.0, "Kitchen Supplies")]),

        ("refunded", 1, -20, -5, 0, [("GST Filing & Bookkeeping", 1, 500000, 18.0, "Other")]),
    ]

    payment_count = 0
    for idx, (target_state, cust_idx, issue_off, due_off, discount, lines) in enumerate(specs, start=1):
        inv = Invoice(
            user_id=user.id,
            customer_id=customers[cust_idx].id,
            invoice_number=f"{prefix}-{user.id:02d}{idx:02d}",
            issue_date=today + timedelta(days=issue_off),
            due_date=today + timedelta(days=due_off),
            discount_paise=discount,
            notes="Thank you for your business. Please pay by due date.",
            share_token=secrets.token_urlsafe(16),
            is_draft=(target_state == "draft"),
        )
        for desc, qty, price, tax, cat in lines:
            inv.items.append(
                InvoiceItem(
                    description=desc,
                    quantity=qty,
                    unit_price=price,
                    tax_rate=tax,
                    category=cat,
                )
            )
        db.add(inv)
        db.flush()

        total = inv.total_paise

        if target_state == "paid":
            method = ["upi", "card", "netbanking"][idx % 3]
            fee, tax_fee = _calculate_gateway_fee(total)
            order = PaymentOrder(
                invoice_id=inv.id,
                mockpay_order_id=f"mpay_order_{secrets.token_hex(6)}",
                amount=total,
                currency="INR",
                receipt=inv.invoice_number,
                status="paid",
            )
            db.add(order)
            db.flush()

            attempt = PaymentAttempt(
                order_id=order.id,
                mockpay_payment_id=f"mpay_pay_{secrets.token_hex(6)}",
                method=method,
                amount=total,
                status="captured",
                upi_id="customer@upi" if method == "upi" else None,
                card_last4="1111" if method == "card" else None,
                card_network="Visa" if method == "card" else None,
                bank_name="HDFC Bank" if method == "netbanking" else None,
                fee_paise=fee,
                tax_on_fee=tax_fee,
            )
            db.add(attempt)
            db.flush()

            db.add(
                PaymentEvent(
                    event_id=f"evt_{secrets.token_hex(8)}",
                    event_type="payment.captured",
                    payment_id=attempt.id,
                    order_id=order.id,
                    payload=f'{{"order_id": "{order.mockpay_order_id}", "amount": {total}}}',
                    signature="seeded",
                    processed=True,
                )
            )
            payment_count += 1

        elif target_state == "partially_paid":
            partial = total // 2
            fee, tax_fee = _calculate_gateway_fee(partial)
            order = PaymentOrder(
                invoice_id=inv.id,
                mockpay_order_id=f"mpay_order_{secrets.token_hex(6)}",
                amount=partial,
                currency="INR",
                receipt=inv.invoice_number,
                status="paid",
            )
            db.add(order)
            db.flush()

            attempt = PaymentAttempt(
                order_id=order.id,
                mockpay_payment_id=f"mpay_pay_{secrets.token_hex(6)}",
                method="upi",
                amount=partial,
                status="captured",
                upi_id="advance@upi",
                fee_paise=fee,
                tax_on_fee=tax_fee,
            )
            db.add(attempt)
            db.flush()

            db.add(
                PaymentEvent(
                    event_id=f"evt_{secrets.token_hex(8)}",
                    event_type="payment.captured",
                    payment_id=attempt.id,
                    order_id=order.id,
                    payload=f'{{"order_id": "{order.mockpay_order_id}", "amount": {partial}}}',
                    signature="seeded",
                    processed=True,
                )
            )
            payment_count += 1

        elif target_state == "refunded":
            fee, tax_fee = _calculate_gateway_fee(total)
            order = PaymentOrder(
                invoice_id=inv.id,
                mockpay_order_id=f"mpay_order_{secrets.token_hex(6)}",
                amount=total,
                currency="INR",
                receipt=inv.invoice_number,
                status="paid",
            )
            db.add(order)
            db.flush()

            attempt = PaymentAttempt(
                order_id=order.id,
                mockpay_payment_id=f"mpay_pay_{secrets.token_hex(6)}",
                method="card",
                amount=total,
                status="refunded",
                card_last4="1111",
                card_network="Visa",
                fee_paise=fee,
                tax_on_fee=tax_fee,
            )
            db.add(attempt)
            db.flush()

            db.add(
                Refund(
                    payment_id=attempt.id,
                    amount=total,
                    reason="Order cancelled by customer",
                    status="processed",
                    mockpay_refund_id=f"mpay_rfnd_{secrets.token_hex(6)}",
                )
            )
            db.add(
                PaymentEvent(
                    event_id=f"evt_{secrets.token_hex(8)}",
                    event_type="refund.processed",
                    payment_id=attempt.id,
                    order_id=order.id,
                    payload=f'{{"order_id": "{order.mockpay_order_id}", "refund_amount": {total}}}',
                    signature="seeded",
                    processed=True,
                )
            )
            payment_count += 1

    db.commit()
    return {"customers": len(customers), "items": len(items_data), "invoices": len(specs), "payments": payment_count}


def main() -> None:
    init_db()
    with SessionLocal() as db:
        existing = db.scalar(select(User).where(User.email == "demo@example.com"))
        if existing:
            print("Demo user demo@example.com already exists. Skipping seed.")
            return

        demo_user = User(
            email="demo@example.com",
            password_hash=hash_password("password123"),
            name="Aarav Traders",
            business_name="Aarav Enterprises & Services",
            gst_number="27AABCA1234F1Z5",
            address="14 MG Road, Fort, Mumbai 400001",
            phone="9820012345",
            default_tax_rate=18.0,
            onboarding_done=True,
        )
        db.add(demo_user)
        db.flush()

        counts = seed_for_user(db, demo_user)
        print(
            f"Seeded demo user demo@example.com (password: password123): "
            f"{counts['customers']} customers, {counts['items']} items, "
            f"{counts['invoices']} invoices, {counts['payments']} payments."
        )


if __name__ == "__main__":
    main()
