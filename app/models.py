from datetime import date, datetime, timezone
from decimal import Decimal, ROUND_HALF_EVEN
from typing import Iterable, Optional

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def compute_cgst_sgst_paise(taxable_paise: int, tax_rate: float) -> tuple[int, int]:
    """Compute Indian intra-state CGST and SGST paise (each half of tax_rate, ROUND_HALF_EVEN)."""
    if not taxable_paise or not tax_rate or tax_rate <= 0:
        return 0, 0
    half_rate = Decimal(str(tax_rate)) / Decimal("2")
    half_tax = int(
        (Decimal(int(taxable_paise)) * half_rate / Decimal("100")).quantize(
            Decimal("1"), rounding=ROUND_HALF_EVEN
        )
    )
    return half_tax, half_tax


def compute_slab_tax_paise(pairs: Iterable[tuple[int, float]]) -> int:
    """Group taxable amounts by GST slab and sum (CGST + SGST) per slab."""
    slabs: dict[Decimal, int] = {}
    for taxable_paise, tax_rate in pairs:
        if not taxable_paise or not tax_rate or tax_rate <= 0:
            continue
        rate_dec = Decimal(str(tax_rate)).normalize()
        slabs[rate_dec] = slabs.get(rate_dec, 0) + int(taxable_paise)
    total_tax = 0
    for rate_dec, taxable in slabs.items():
        cgst, sgst = compute_cgst_sgst_paise(taxable, float(rate_dec))
        total_tax += cgst + sgst
    return total_tax


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    email: Mapped[str] = mapped_column(String(255), unique=True, nullable=False, index=True)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    business_name: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    gst_number: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    address: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    phone: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    default_tax_rate: Mapped[float] = mapped_column(Float, default=18.0, nullable=False)
    allow_cloud_extraction: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    scan_confidence_threshold: Mapped[float] = mapped_column(Float, default=0.80, nullable=False)
    onboarding_done: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)

    customers: Mapped[list["Customer"]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )
    items: Mapped[list["Item"]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )
    invoices: Mapped[list["Invoice"]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )
    llm_logs: Mapped[list["LLMLog"]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )


class Customer(Base):
    __tablename__ = "customers"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    email: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    phone: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    address: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    gst_number: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    auto_reminders_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)

    user: Mapped["User"] = relationship(back_populates="customers")
    invoices: Mapped[list["Invoice"]] = relationship(back_populates="customer")


class Item(Base):
    """Saved product or service in the user's catalogue (price stored in integer paise)."""

    __tablename__ = "items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    default_price: Mapped[int] = mapped_column(Integer, nullable=False, default=0)  # paise
    tax_rate: Mapped[float] = mapped_column(Float, nullable=False, default=18.0)
    unit: Mapped[str] = mapped_column(String(32), nullable=False, default="unit")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)

    user: Mapped["User"] = relationship(back_populates="items")


class Invoice(Base):
    __tablename__ = "invoices"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    customer_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("customers.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    invoice_number: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    issue_date: Mapped[date] = mapped_column(Date, nullable=False, default=date.today)
    due_date: Mapped[date] = mapped_column(Date, nullable=False, default=date.today)
    discount_paise: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    round_off_paise: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    share_token: Mapped[Optional[str]] = mapped_column(String(64), unique=True, nullable=True, index=True)
    share_token_expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    is_draft: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    direction: Mapped[str] = mapped_column(String(16), nullable=False, default="sales")  # sales | purchase
    created_from_scan: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    auto_created: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, onupdate=utcnow, nullable=False
    )

    user: Mapped["User"] = relationship(back_populates="invoices")
    customer: Mapped["Customer"] = relationship(back_populates="invoices")
    items: Mapped[list["InvoiceItem"]] = relationship(
        back_populates="invoice", cascade="all, delete-orphan", order_by="InvoiceItem.id"
    )
    payment_orders: Mapped[list["PaymentOrder"]] = relationship(
        back_populates="invoice", cascade="all, delete-orphan", order_by="PaymentOrder.created_at.desc()"
    )
    scan_records: Mapped[list["ScanRecord"]] = relationship(back_populates="invoice")

    @property
    def subtotal_paise(self) -> int:
        return sum(item.amount_paise for item in self.items)

    @property
    def tax_paise(self) -> int:
        return compute_slab_tax_paise((item.amount_paise, item.tax_rate or 0.0) for item in self.items)

    @property
    def total_paise(self) -> int:
        raw = self.subtotal_paise + self.tax_paise - (self.discount_paise or 0) + (self.round_off_paise or 0)
        return max(0, raw)

    @property
    def captured_paise(self) -> int:
        total = 0
        for order in self.payment_orders:
            for attempt in order.attempts:
                if attempt.status in ("captured", "refunded"):
                    total += attempt.amount
        return total

    @property
    def refunded_paise(self) -> int:
        total = 0
        for order in self.payment_orders:
            for attempt in order.attempts:
                for ref in attempt.refunds:
                    if ref.status == "processed":
                        total += ref.amount
        return total

    @property
    def paid_paise(self) -> int:
        """Net captured amount after subtracting processed refunds."""
        return max(0, self.captured_paise - self.refunded_paise)

    @property
    def balance_due_paise(self) -> int:
        return max(0, self.total_paise - self.paid_paise)

    @property
    def status(self) -> str:
        """Derive invoice status from draft flag, payments, refunds, and due date."""
        if self.is_draft:
            return "draft"

        captured = self.captured_paise
        refunded = self.refunded_paise
        net_paid = self.paid_paise
        total = self.total_paise

        if captured > 0 and refunded >= captured:
            return "refunded"

        if total > 0 and net_paid >= total:
            return "paid"

        if 0 < net_paid < total:
            return "partially_paid"

        if self.due_date < date.today():
            return "overdue"

        return "unpaid"


class InvoiceItem(Base):
    __tablename__ = "invoice_items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    invoice_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("invoices.id", ondelete="CASCADE"), nullable=False, index=True
    )
    description: Mapped[str] = mapped_column(String(255), nullable=False)
    quantity: Mapped[float] = mapped_column(Float, nullable=False, default=1.0)
    unit_price: Mapped[int] = mapped_column(Integer, nullable=False, default=0)  # paise
    tax_rate: Mapped[float] = mapped_column(Float, nullable=False, default=18.0)
    category: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)

    invoice: Mapped["Invoice"] = relationship(back_populates="items")

    @property
    def amount_paise(self) -> int:
        return int(round((self.quantity or 0) * (self.unit_price or 0)))

    @property
    def tax_paise(self) -> int:
        cgst, sgst = compute_cgst_sgst_paise(self.amount_paise, self.tax_rate or 0.0)
        return cgst + sgst

    @property
    def total_paise(self) -> int:
        return self.amount_paise + self.tax_paise


class PaymentOrder(Base):
    __tablename__ = "payment_orders"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    invoice_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("invoices.id", ondelete="CASCADE"), nullable=False, index=True
    )
    mockpay_order_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    amount: Mapped[int] = mapped_column(Integer, nullable=False)  # paise
    currency: Mapped[str] = mapped_column(String(8), nullable=False, default="INR")
    receipt: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="created")
    expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)

    invoice: Mapped["Invoice"] = relationship(back_populates="payment_orders")
    attempts: Mapped[list["PaymentAttempt"]] = relationship(
        back_populates="order", cascade="all, delete-orphan", order_by="PaymentAttempt.created_at.desc()"
    )
    events: Mapped[list["PaymentEvent"]] = relationship(
        back_populates="order", cascade="all, delete-orphan", order_by="PaymentEvent.created_at.asc()"
    )


class PaymentAttempt(Base):
    __tablename__ = "payment_attempts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    order_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("payment_orders.id", ondelete="CASCADE"), nullable=False, index=True
    )
    mockpay_payment_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    method: Mapped[str] = mapped_column(String(32), nullable=False)  # upi, card, netbanking, manual
    amount: Mapped[int] = mapped_column(Integer, nullable=False)  # paise
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="created"
    )  # created, authorized, captured, failed, refunded
    card_last4: Mapped[Optional[str]] = mapped_column(String(4), nullable=True)
    card_network: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    upi_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    bank_name: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    fee_paise: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    tax_on_fee: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error_code: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    error_description: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, onupdate=utcnow, nullable=False
    )

    order: Mapped["PaymentOrder"] = relationship(back_populates="attempts")
    events: Mapped[list["PaymentEvent"]] = relationship(
        back_populates="payment", cascade="all, delete-orphan", order_by="PaymentEvent.created_at.asc()"
    )
    refunds: Mapped[list["Refund"]] = relationship(
        back_populates="payment", cascade="all, delete-orphan", order_by="Refund.created_at.desc()"
    )


class PaymentEvent(Base):
    __tablename__ = "payment_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    event_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    payment_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("payment_attempts.id", ondelete="CASCADE"), nullable=True, index=True
    )
    order_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("payment_orders.id", ondelete="CASCADE"), nullable=True, index=True
    )
    payload: Mapped[str] = mapped_column(Text, nullable=False)
    signature: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    processed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)

    payment: Mapped[Optional["PaymentAttempt"]] = relationship(back_populates="events")
    order: Mapped[Optional["PaymentOrder"]] = relationship(back_populates="events")


class Refund(Base):
    __tablename__ = "refunds"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    payment_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("payment_attempts.id", ondelete="CASCADE"), nullable=False, index=True
    )
    amount: Mapped[int] = mapped_column(Integer, nullable=False)  # paise
    reason: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="created")
    mockpay_refund_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)

    payment: Mapped["PaymentAttempt"] = relationship(back_populates="refunds")


class LLMLog(Base):
    __tablename__ = "llm_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    prompt: Mapped[str] = mapped_column(Text, nullable=False)
    response: Mapped[str] = mapped_column(Text, nullable=False)
    model: Mapped[str] = mapped_column(String(100), nullable=False)
    tokens_used: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cache_hit: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)

    user: Mapped["User"] = relationship(back_populates="llm_logs")


class ScanRecord(Base):
    """Stores source bill metadata, extraction JSON, confidence, and link to any created invoice."""

    __tablename__ = "scan_records"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    invoice_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("invoices.id", ondelete="SET NULL"), nullable=True, index=True
    )
    image_hash: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    original_filename: Mapped[str] = mapped_column(String(255), nullable=False)
    stored_path: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    image_data: Mapped[Optional[bytes]] = mapped_column(LargeBinary, nullable=True)
    image_size_bytes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    content_type: Mapped[str] = mapped_column(String(64), nullable=False, default="image/jpeg")
    direction: Mapped[str] = mapped_column(String(16), nullable=False, default="purchase")
    extractor_used: Mapped[str] = mapped_column(String(32), nullable=False, default="tesseract_fallback")
    model_used: Mapped[str] = mapped_column(String(120), nullable=False, default="")
    cache_hit: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    overall_confidence: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    latency_ms: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    totals_reconciled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    extracted_bill_number: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    extracted_total_paise: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    extraction_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="needs_review"
    )  # auto_created | needs_review | reviewed_saved | undone | failed
    auto_created_customer_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)

    invoice: Mapped[Optional["Invoice"]] = relationship(back_populates="scan_records")


class ScanExtractionCache(Base):
    """Caches raw bill extraction results keyed by (user_id, image_hash, extractor_mode)."""

    __tablename__ = "scan_extraction_cache"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    image_hash: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    extractor_mode: Mapped[str] = mapped_column(String(16), nullable=False, default="cloud")
    extractor_used: Mapped[str] = mapped_column(String(32), nullable=False, default="vision_llm")
    model_used: Mapped[str] = mapped_column(String(120), nullable=False, default="")
    result_json: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class RecurringInvoice(Base):
    """Template for scheduled recurring invoices managed by APScheduler."""

    __tablename__ = "recurring_invoices"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    customer_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("customers.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    template_name: Mapped[str] = mapped_column(String(200), nullable=False)
    frequency: Mapped[str] = mapped_column(String(24), nullable=False, default="monthly")  # weekly | monthly | quarterly
    start_date: Mapped[date] = mapped_column(Date, nullable=False, default=date.today)
    end_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    next_run_date: Mapped[date] = mapped_column(Date, nullable=False, default=date.today, index=True)
    due_days: Mapped[int] = mapped_column(Integer, nullable=False, default=15)
    items_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    discount_paise: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    auto_finalize: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    last_run_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    last_invoice_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("invoices.id", ondelete="SET NULL"), nullable=True
    )
    run_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, onupdate=utcnow, nullable=False
    )

    user: Mapped["User"] = relationship()
    customer: Mapped["Customer"] = relationship()
    last_invoice: Mapped[Optional["Invoice"]] = relationship(foreign_keys=[last_invoice_id])


class RecurringInvoiceRun(Base):
    """Unique run-ledger enforcing restart-safe deduplication per (template, scheduled_date)."""

    __tablename__ = "recurring_invoice_runs"
    __table_args__ = (
        UniqueConstraint("recurring_invoice_id", "scheduled_date", name="uq_recurring_run_period"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    recurring_invoice_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("recurring_invoices.id", ondelete="CASCADE"), nullable=False, index=True
    )
    scheduled_date: Mapped[date] = mapped_column(Date, nullable=False)
    invoice_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("invoices.id", ondelete="SET NULL"), nullable=True
    )
    trigger: Mapped[str] = mapped_column(String(24), nullable=False, default="scheduled")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class ReminderLog(Base):
    """Sent log for overdue invoice reminders (email via SMTP + WhatsApp share link)."""

    __tablename__ = "reminder_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    invoice_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("invoices.id", ondelete="CASCADE"), nullable=False, index=True
    )
    customer_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("customers.id", ondelete="CASCADE"), nullable=False, index=True
    )
    channel: Mapped[str] = mapped_column(String(32), nullable=False, default="whatsapp")  # email | email+whatsapp | whatsapp
    recipient: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="whatsapp_only")  # sent | whatsapp_only | failed
    message: Mapped[str] = mapped_column(Text, nullable=False, default="")
    whatsapp_url: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    error_detail: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    sent_by: Mapped[str] = mapped_column(String(24), nullable=False, default="auto")  # auto | manual
    reminder_key: Mapped[Optional[str]] = mapped_column(String(128), nullable=True, unique=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False, index=True)

    invoice: Mapped["Invoice"] = relationship()
    customer: Mapped["Customer"] = relationship()


class ActivityLog(Base):
    """Chronological automation & workspace activity feed shown on the dashboard."""

    __tablename__ = "activity_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    event_type: Mapped[str] = mapped_column(String(48), nullable=False, index=True)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    detail: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    link_url: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False, index=True)


class CronRunLog(Base):
    """Audit log of external cron invocations (POST /internal/cron)."""

    __tablename__ = "cron_run_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    trigger: Mapped[str] = mapped_column(String(32), nullable=False, default="external_cron")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="ok")
    recurring_created: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    reminders_sent: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    webhooks_retried: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    orders_reconciled: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    duration_ms: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    detail: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False, index=True)
