import os
from dataclasses import dataclass
from dotenv import load_dotenv

load_dotenv()


@dataclass(frozen=True)
class Settings:
    app_name: str = os.getenv("APP_NAME", "InvoiceAI")
    secret_key: str = os.getenv("SECRET_KEY", "dev-insecure-secret-key-change-me")
    database_url: str = os.getenv("DATABASE_URL", "sqlite:///./invoiceai.db")
    debug: bool = os.getenv("DEBUG", "true").lower() in ("1", "true", "yes")
    cookie_secure: bool = os.getenv("COOKIE_SECURE", "false").lower() in ("1", "true", "yes")
    host: str = os.getenv("HOST", "")
    port: int = int(os.getenv("PORT", "8000") or "8000")

    # MockPay configuration
    mockpay_key_id: str = os.getenv("MOCKPAY_KEY_ID", "mpay_key_test")
    mockpay_key_secret: str = os.getenv("MOCKPAY_KEY_SECRET", "mpay_secret_test")
    mockpay_webhook_secret: str = os.getenv("MOCKPAY_WEBHOOK_SECRET", "mpay_whsec_test")

    # Tesseract OCR
    tesseract_cmd: str = os.getenv("TESSERACT_CMD", "")

    # Optional AI Assistant & Vision Bill Extractor
    litellm_model: str = os.getenv("LITELLM_MODEL", "groq/qwen/qwen3.8-27b")
    litellm_vision_model: str = os.getenv(
        "LITELLM_VISION_MODEL",
        os.getenv("LITELLM_MODEL", "groq/qwen/qwen3.8-27b"),
    )
    litellm_vision_fallback: str = os.getenv("LITELLM_VISION_FALLBACK", "")
    groq_api_key: str = os.getenv("GROQ_API_KEY", "")

    # Public URL (BASE_URL preferred; APP_BASE_URL kept for backward compatibility)
    base_url: str = (os.getenv("BASE_URL") or os.getenv("APP_BASE_URL") or "").strip().rstrip("/")
    app_base_url: str = (
        os.getenv("BASE_URL") or os.getenv("APP_BASE_URL") or "http://127.0.0.1:8000"
    ).strip().rstrip("/")

    # Scheduler: 'internal' (APScheduler, local dev) | 'external' (POST /internal/cron, free hosting)
    scheduler_mode: str = os.getenv("SCHEDULER_MODE", "internal").strip().lower()
    cron_secret: str = os.getenv("CRON_SECRET", "").strip()

    # Optional SMTP email reminders
    smtp_host: str = os.getenv("SMTP_HOST", "")
    smtp_port: int = int(os.getenv("SMTP_PORT", "587") or "587")
    smtp_username: str = os.getenv("SMTP_USERNAME", "")
    smtp_password: str = os.getenv("SMTP_PASSWORD", "")
    smtp_from: str = os.getenv("SMTP_FROM", "")
    smtp_use_tls: bool = os.getenv("SMTP_USE_TLS", "true").lower() in ("1", "true", "yes")
    smtp_test_recipient: str = os.getenv("SMTP_TEST_RECIPIENT", "")
    reminder_cooldown_days: int = int(os.getenv("REMINDER_COOLDOWN_DAYS", "3") or "3")


settings = Settings()


def get_configured_base_url() -> str:
    """Return BASE_URL (or APP_BASE_URL) from env/settings, or empty string if unset."""
    env_val = (os.getenv("BASE_URL") or os.getenv("APP_BASE_URL") or "").strip().rstrip("/")
    if env_val:
        return env_val
    return settings.base_url


def get_base_url(request=None) -> str:
    """Return public base URL for payment, webhook, share, and reminder links."""
    configured = get_configured_base_url()
    if configured:
        return configured
    if request is not None:
        return str(request.base_url).rstrip("/")
    return settings.app_base_url


def get_scheduler_mode() -> str:
    """Return 'internal' or 'external' (dynamic so env changes take effect immediately)."""
    raw = os.getenv("SCHEDULER_MODE")
    val = (raw if raw is not None else settings.scheduler_mode).strip().lower()
    return val if val in ("internal", "external") else "internal"


def get_cron_secret() -> str:
    """Return CRON_SECRET dynamically from env/settings."""
    if "CRON_SECRET" in os.environ:
        return os.environ["CRON_SECRET"].strip()
    return settings.cron_secret.strip()
