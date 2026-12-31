"""Test-only ASGI app for deterministic Playwright Phase 5 E2E auto-create verification.

Patches ONLY `app.services.bill_extractor.litellm.completion` inside this isolated test server
process so upload -> preprocessing -> Pydantic -> reconciliation -> safety gate -> auto-create
draft -> ScanRecord -> ActivityLog all execute for real without hitting external rate limits.
"""

import json
import os
from types import SimpleNamespace

os.environ.pop("PYTEST_CURRENT_TEST", None)
os.environ["GROQ_API_KEY"] = "e2e-test-key"

from app import create_app
from app.services import bill_extractor, scan_automation

if os.getenv("E2E_UPLOADS_ROOT"):
    from pathlib import Path
    scan_automation.UPLOADS_ROOT = Path(os.getenv("E2E_UPLOADS_ROOT"))

# Prevent load_dotenv(override=True) inside the uvicorn subprocess from overwriting the test key
bill_extractor.load_dotenv = lambda *_a, **_kw: False
bill_extractor._get_vision_config = lambda: ("e2e-vision-model", "", "e2e-test-key")
bill_extractor.is_vision_llm_configured = lambda: True


def _deterministic_completion(**_kw):
    payload = {
        "party_name": "Sharma Kirana & General Store",
        "gstin": "27AABCS1429B1Z5",
        "phone": "9000012345",
        "buyer_phone": "",
        "address": "MG Road, Bengaluru",
        "buyer_name": "",
        "buyer_gstin": "",
        "bill_number": "SK-2026-108",
        "issue_date": "2026-11-14",
        "due_date": "2026-11-29",
        "line_items": [
            {"description": "Basmati Rice 5kg", "qty": 2.0, "rate": 450.0, "gst_percent": 18.0, "amount": 900.0, "confidence": 0.97},
            {"description": "Sunflower Oil 5L", "qty": 1.0, "rate": 750.0, "gst_percent": 18.0, "amount": 750.0, "confidence": 0.97},
            {"description": "Toor Dal 2kg", "qty": 3.0, "rate": 250.0, "gst_percent": 18.0, "amount": 750.0, "confidence": 0.97},
        ],
        "subtotal": 2400.0,
        "tax": 432.0,
        "discount": 0.0,
        "round_off": None,
        "total": 2832.0,
        "field_confidence": {
            "party_name": 0.97,
            "gstin": 0.96,
            "phone": 0.95,
            "address": 0.94,
            "bill_number": 0.97,
            "issue_date": 0.98,
            "due_date": 0.95,
            "line_items": 0.97,
            "tax": 0.97,
            "total": 0.98,
        },
    }
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload)))]
    )


bill_extractor.litellm.completion = _deterministic_completion
app = create_app()
