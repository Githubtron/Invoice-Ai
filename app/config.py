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

    # MockPay configuration
    mockpay_key_id: str = os.getenv("MOCKPAY_KEY_ID", "mpay_key_test")
    mockpay_key_secret: str = os.getenv("MOCKPAY_KEY_SECRET", "mpay_secret_test")
    mockpay_webhook_secret: str = os.getenv("MOCKPAY_WEBHOOK_SECRET", "mpay_whsec_test")

    # Tesseract OCR
    tesseract_cmd: str = os.getenv("TESSERACT_CMD", "")

    # Optional AI Assistant
    litellm_model: str = os.getenv("LITELLM_MODEL", "openrouter/openai/gpt-4o-mini")
    openrouter_api_key: str = os.getenv("OPENROUTER_API_KEY", "")


settings = Settings()
