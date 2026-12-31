"""Standalone SQLite persistence for the MockPay gateway (separate from InvoiceAI DB)."""

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path


def _db_path() -> str:
    return os.getenv("MOCKPAY_DB_PATH", str(Path(__file__).resolve().parent.parent.parent / "mockpay_gateway.db"))


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).replace(tzinfo=None).isoformat()


def init_mockpay_db() -> None:
    Path(_db_path()).parent.mkdir(parents=True, exist_ok=True)
    with get_mpay_conn() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS mpay_orders (
                order_id TEXT PRIMARY KEY,
                amount INTEGER NOT NULL,
                currency TEXT NOT NULL DEFAULT 'INR',
                receipt TEXT,
                callback_url TEXT,
                webhook_url TEXT,
                status TEXT NOT NULL DEFAULT 'created',
                expires_at TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS mpay_payments (
                payment_id TEXT PRIMARY KEY,
                order_id TEXT NOT NULL,
                amount INTEGER NOT NULL,
                currency TEXT NOT NULL DEFAULT 'INR',
                method TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'created',
                card_last4 TEXT,
                card_network TEXT,
                upi_id TEXT,
                bank_name TEXT,
                fee_paise INTEGER NOT NULL DEFAULT 0,
                tax_on_fee INTEGER NOT NULL DEFAULT 0,
                net_payout INTEGER NOT NULL DEFAULT 0,
                amount_refunded INTEGER NOT NULL DEFAULT 0,
                error_code TEXT,
                error_description TEXT,
                otp_attempts INTEGER NOT NULL DEFAULT 0,
                scenario TEXT NOT NULL DEFAULT 'success',
                ready_at TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS mpay_refunds (
                refund_id TEXT PRIMARY KEY,
                payment_id TEXT NOT NULL,
                amount INTEGER NOT NULL,
                reason TEXT,
                status TEXT NOT NULL DEFAULT 'processed',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS mpay_webhook_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_id TEXT NOT NULL,
                event_type TEXT NOT NULL,
                order_id TEXT,
                payment_id TEXT,
                target_url TEXT NOT NULL,
                payload TEXT NOT NULL,
                signature TEXT NOT NULL,
                attempt_count INTEGER NOT NULL DEFAULT 0,
                delivered INTEGER NOT NULL DEFAULT 0,
                last_status INTEGER,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS mpay_control (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                forced_outcome TEXT NOT NULL DEFAULT 'normal',
                webhook_delay_seconds REAL NOT NULL DEFAULT 0.0,
                drop_next_webhook INTEGER NOT NULL DEFAULT 0,
                duplicate_next_webhook INTEGER NOT NULL DEFAULT 0,
                out_of_order_next INTEGER NOT NULL DEFAULT 0
            );

            INSERT OR IGNORE INTO mpay_control (id) VALUES (1);
            """
        )


@contextmanager
def get_mpay_conn():
    conn = sqlite3.connect(_db_path(), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def calculate_fees(amount_paise: int) -> tuple[int, int, int]:
    """2% gateway fee + 18% GST on the fee -> (fee, tax_on_fee, net_payout)."""
    fee = int(round(amount_paise * 0.02))
    tax = int(round(fee * 0.18))
    net = max(0, amount_paise - fee - tax)
    return fee, tax, net


def get_control_settings() -> dict:
    init_mockpay_db()
    with get_mpay_conn() as conn:
        row = conn.execute("SELECT * FROM mpay_control WHERE id = 1").fetchone()
        return dict(row) if row else {
            "forced_outcome": "normal",
            "webhook_delay_seconds": 0.0,
            "drop_next_webhook": 0,
            "duplicate_next_webhook": 0,
            "out_of_order_next": 0,
        }


def update_control_settings(
    forced_outcome: str,
    webhook_delay_seconds: float,
    drop_next_webhook: bool,
    duplicate_next_webhook: bool,
    out_of_order_next: bool,
) -> None:
    init_mockpay_db()
    with get_mpay_conn() as conn:
        conn.execute(
            """
            UPDATE mpay_control
            SET forced_outcome = ?,
                webhook_delay_seconds = ?,
                drop_next_webhook = ?,
                duplicate_next_webhook = ?,
                out_of_order_next = ?
            WHERE id = 1
            """,
            (
                forced_outcome,
                max(0.0, min(30.0, float(webhook_delay_seconds))),
                1 if drop_next_webhook else 0,
                1 if duplicate_next_webhook else 0,
                1 if out_of_order_next else 0,
            ),
        )


def consume_forced_outcome() -> str:
    """Read and reset only the one-shot forced_outcome flag."""
    init_mockpay_db()
    with get_mpay_conn() as conn:
        row = conn.execute("SELECT forced_outcome FROM mpay_control WHERE id = 1").fetchone()
        outcome = row["forced_outcome"] if row else "normal"
        conn.execute("UPDATE mpay_control SET forced_outcome = 'normal' WHERE id = 1")
    return outcome


def consume_control_flags() -> dict:
    """Read and reset one-shot webhook delivery flags."""
    init_mockpay_db()
    with get_mpay_conn() as conn:
        row = dict(conn.execute("SELECT * FROM mpay_control WHERE id = 1").fetchone())
        conn.execute(
            """
            UPDATE mpay_control
            SET drop_next_webhook = 0,
                duplicate_next_webhook = 0,
                out_of_order_next = 0
            WHERE id = 1
            """
        )
    return row


def is_order_expired(order_row: dict | sqlite3.Row) -> bool:
    exp = datetime.fromisoformat(order_row["expires_at"])
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    return now > exp


def default_expiry_iso(minutes: int = 15) -> str:
    return (datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(minutes=minutes)).isoformat()


def row_to_dict(row: sqlite3.Row | None) -> dict | None:
    return dict(row) if row is not None else None
