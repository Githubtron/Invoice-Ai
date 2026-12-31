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

    # Optional SMTP email reminders & public base URL (Phase 4)
    app_base_url: str = os.getenv("APP_BASE_URL", "http://127.0.0.1:8000")
    smtp_host: str = os.getenv("SMTP_HOST", "")
    smtp_port: int = int(os.getenv("SMTP_PORT", "587") or "587")
    smtp_username: str = os.getenv("SMTP_USERNAME", "")
    smtp_password: str = os.getenv("SMTP_PASSWORD", "")
    smtp_from: str = os.getenv("SMTP_FROM", "")
    smtp_use_tls: bool = os.getenv("SMTP_USE_TLS", "true").lower() in ("1", "true", "yes")
    smtp_test_recipient: str = os.getenv("SMTP_TEST_RECIPIENT", "")
    reminder_cooldown_days: int = int(os.getenv("REMINDER_COOLDOWN_DAYS", "3") or "3")


settings = Settings()
