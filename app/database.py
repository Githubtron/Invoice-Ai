import logging
import time
from pathlib import Path

from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError, DisconnectionError, InterfaceError, OperationalError
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from app.config import settings

logger = logging.getLogger("invoiceai.database")

_TRANSIENT_DB_MARKERS = (
    "starting up",
    "resuming",
    "waking",
    "connection",
    "timeout",
    "timed out",
    "closed",
    "could not connect",
    "too many clients",
    "server terminated",
    "broken pipe",
    "ssl syscall",
)


class Base(DeclarativeBase):
    pass


def normalize_database_url(database_url: str) -> str:
    """Normalize PostgreSQL URLs to SQLAlchemy + psycopg (v3) driver."""
    url = (database_url or "").strip()
    if url.startswith("postgres://"):
        return "postgresql+psycopg://" + url[len("postgres://") :]
    if url.startswith("postgresql://"):
        return "postgresql+psycopg://" + url[len("postgresql://") :]
    return url


def is_transient_db_error(exc: Exception) -> bool:
    """True when an error likely indicates a sleeping/resuming database or dropped connection."""
    if isinstance(exc, (OperationalError, InterfaceError, DisconnectionError, TimeoutError)):
        return True
    if isinstance(exc, DBAPIError):
        if getattr(exc, "connection_invalidated", False):
            return True
        msg = str(exc).lower()
        return any(marker in msg for marker in _TRANSIENT_DB_MARKERS)
    return False


def _build_engine(database_url: str):
    normalized = normalize_database_url(database_url)
    is_sqlite = normalized.startswith("sqlite")

    if is_sqlite:
        url = make_url(normalized)
        if url.database and url.database != ":memory:":
            Path(url.database).parent.mkdir(parents=True, exist_ok=True)
        eng = create_engine(
            normalized,
            connect_args={"check_same_thread": False},
            future=True,
        )

        @event.listens_for(eng, "connect")
        def _set_sqlite_pragma(dbapi_connection, _connection_record):
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

        return eng

    return create_engine(
        normalized,
        pool_pre_ping=True,
        pool_recycle=280,
        pool_size=5,
        max_overflow=5,
        connect_args={"connect_timeout": 10},
        future=True,
    )


engine = _build_engine(settings.database_url)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)


def wait_for_db_ready(
    eng=None,
    *,
    max_attempts: int = 4,
    base_delay: float = 0.5,
    sleep_fn=time.sleep,
) -> None:
    """Retry SELECT 1 with exponential backoff so sleeping serverless Postgres can resume."""
    target = eng or engine
    last_exc: Exception | None = None
    for attempt in range(max_attempts):
        try:
            with target.connect() as conn:
                conn.execute(text("SELECT 1"))
            return
        except Exception as exc:
            if not is_transient_db_error(exc) or attempt == max_attempts - 1:
                raise
            last_exc = exc
            delay = base_delay * (2**attempt)
            logger.warning(
                "Database not ready (attempt %d/%d): %s — retrying in %.1fs",
                attempt + 1,
                max_attempts,
                exc,
                delay,
            )
            sleep_fn(delay)
    if last_exc is not None:
        raise last_exc


def _ensure_column(conn, table: str, column: str, sqlite_ddl: str, pg_ddl: str | None = None) -> None:
    """Idempotently add a missing column using portable SQLAlchemy schema inspection."""
    insp = inspect(conn)
    if not insp.has_table(table):
        return
    existing = {col["name"] for col in insp.get_columns(table)}
    if column in existing:
        return
    ddl = (pg_ddl or sqlite_ddl) if conn.dialect.name == "postgresql" else sqlite_ddl
    conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}"))


def _ensure_unique_index(conn, table: str, index_name: str, column: str) -> None:
    """Idempotently create a unique index if neither index nor unique constraint covers the column."""
    insp = inspect(conn)
    if not insp.has_table(table):
        return
    for idx in insp.get_indexes(table):
        if idx.get("name") == index_name:
            return
        if idx.get("unique") and idx.get("column_names") == [column]:
            return
    for uq in insp.get_unique_constraints(table):
        if uq.get("column_names") == [column]:
            return
    conn.execute(text(f"CREATE UNIQUE INDEX IF NOT EXISTS {index_name} ON {table} ({column})"))


def init_db() -> None:
    """Create missing database tables and apply portable create-if-missing column/index migrations."""
    import app.models  # noqa: F401 - ensure models are registered on Base.metadata

    wait_for_db_ready(engine)
    Base.metadata.create_all(bind=engine)
    with engine.begin() as conn:
        _ensure_column(
            conn,
            "users",
            "allow_cloud_extraction",
            "BOOLEAN NOT NULL DEFAULT 1",
            "BOOLEAN NOT NULL DEFAULT TRUE",
        )
        _ensure_column(
            conn,
            "users",
            "scan_confidence_threshold",
            "REAL NOT NULL DEFAULT 0.80",
            "DOUBLE PRECISION NOT NULL DEFAULT 0.80",
        )
        _ensure_column(
            conn,
            "customers",
            "auto_reminders_enabled",
            "BOOLEAN NOT NULL DEFAULT 1",
            "BOOLEAN NOT NULL DEFAULT TRUE",
        )
        _ensure_column(conn, "invoices", "direction", "VARCHAR(16) NOT NULL DEFAULT 'sales'")
        _ensure_column(
            conn,
            "invoices",
            "created_from_scan",
            "BOOLEAN NOT NULL DEFAULT 0",
            "BOOLEAN NOT NULL DEFAULT FALSE",
        )
        _ensure_column(
            conn,
            "invoices",
            "auto_created",
            "BOOLEAN NOT NULL DEFAULT 0",
            "BOOLEAN NOT NULL DEFAULT FALSE",
        )
        _ensure_column(conn, "invoices", "round_off_paise", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "reminder_logs", "reminder_key", "VARCHAR(128)")
        _ensure_column(conn, "scan_records", "image_data", "BLOB", "BYTEA")
        _ensure_column(conn, "scan_records", "image_size_bytes", "INTEGER NOT NULL DEFAULT 0")
        _ensure_unique_index(conn, "reminder_logs", "ix_reminder_logs_reminder_key", "reminder_key")


def get_db():
    """FastAPI dependency yielding a SQLAlchemy session with cold-start retry on transient errors."""
    db = SessionLocal()
    try:
        if db.bind is not None and db.bind.dialect.name != "sqlite":
            last_exc: Exception | None = None
            for attempt in range(3):
                try:
                    db.execute(text("SELECT 1"))
                    last_exc = None
                    break
                except Exception as exc:
                    db.rollback()
                    if not is_transient_db_error(exc) or attempt == 2:
                        raise
                    last_exc = exc
                    time.sleep(0.4 * (2**attempt))
            if last_exc is not None:
                raise last_exc
        yield db
    finally:
        db.close()
