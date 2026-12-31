from pathlib import Path

from sqlalchemy import create_engine, event
from sqlalchemy.engine import make_url
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from app.config import settings


class Base(DeclarativeBase):
    pass


def _build_engine(database_url: str):
    if database_url.startswith("postgres://"):
        database_url = database_url.replace("postgres://", "postgresql://", 1)

    connect_args = {}
    if database_url.startswith("sqlite"):
        connect_args["check_same_thread"] = False
        url = make_url(database_url)
        if url.database and url.database != ":memory:":
            Path(url.database).parent.mkdir(parents=True, exist_ok=True)

    eng = create_engine(database_url, connect_args=connect_args, future=True)

    if database_url.startswith("sqlite"):
        @event.listens_for(eng, "connect")
        def _set_sqlite_pragma(dbapi_connection, _connection_record):
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

    return eng


engine = _build_engine(settings.database_url)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)


def _ensure_column(conn, table: str, column: str, ddl_type: str) -> None:
    """Idempotently add a column to an existing SQLite table."""
    if not str(conn.engine.url).startswith("sqlite"):
        return
    rows = conn.exec_driver_sql(f"PRAGMA table_info({table})").fetchall()
    existing = {row[1] for row in rows}
    if column not in existing:
        conn.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN {column} {ddl_type}")


def init_db() -> None:
    """Create all database tables if they do not exist and apply lightweight migrations."""
    import app.models  # noqa: F401 - ensure models are registered on Base.metadata
    Base.metadata.create_all(bind=engine)
    with engine.begin() as conn:
        _ensure_column(conn, "users", "allow_cloud_extraction", "BOOLEAN NOT NULL DEFAULT 1")
        _ensure_column(conn, "users", "scan_confidence_threshold", "REAL NOT NULL DEFAULT 0.80")
        _ensure_column(conn, "customers", "auto_reminders_enabled", "BOOLEAN NOT NULL DEFAULT 1")
        _ensure_column(conn, "invoices", "direction", "VARCHAR(16) NOT NULL DEFAULT 'sales'")
        _ensure_column(conn, "invoices", "created_from_scan", "BOOLEAN NOT NULL DEFAULT 0")
        _ensure_column(conn, "invoices", "auto_created", "BOOLEAN NOT NULL DEFAULT 0")
        _ensure_column(conn, "invoices", "round_off_paise", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "reminder_logs", "reminder_key", "VARCHAR(128)")
        if str(conn.engine.url).startswith("sqlite"):
            conn.exec_driver_sql(
                "CREATE UNIQUE INDEX IF NOT EXISTS ix_reminder_logs_reminder_key ON reminder_logs (reminder_key)"
            )


def get_db():
    """FastAPI dependency yielding a SQLAlchemy session."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
