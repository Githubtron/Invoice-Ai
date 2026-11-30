"""PaymentProvider interface and MockPay API client implementation."""

from abc import ABC, abstractmethod
from typing import Any

from fastapi.testclient import TestClient

from app.config import settings


class PaymentProvider(ABC):
    @abstractmethod
    def create_order(
        self,
        amount_paise: int,
        currency: str,
        receipt: str,
        callback_url: str,
        webhook_url: str = "/webhooks/mockpay",
    ) -> dict[str, Any]:
        raise NotImplementedError

    @abstractmethod
    def fetch_order(self, order_id: str) -> dict[str, Any]:
        raise NotImplementedError

    @abstractmethod
    def fetch_payment(self, payment_id: str) -> dict[str, Any]:
        raise NotImplementedError

    @abstractmethod
    def refund_payment(self, payment_id: str, amount_paise: int, reason: str = "") -> dict[str, Any]:
        raise NotImplementedError


class MockPayProvider(PaymentProvider):
    """Talks to MockPay exclusively through its authenticated HTTP API."""

    def __init__(self, asgi_app: Any):
        self._app = asgi_app
        self._headers = {
            "X-MockPay-Key": settings.mockpay_key_id,
            "X-MockPay-Secret": settings.mockpay_key_secret,
        }

    def _client(self) -> TestClient:
        # Calling TestClient without 'with' sends ASGI HTTP requests without re-running lifespan
        return TestClient(self._app)

    def create_order(
        self,
        amount_paise: int,
        currency: str,
        receipt: str,
        callback_url: str,
        webhook_url: str = "/webhooks/mockpay",
    ) -> dict[str, Any]:
        resp = self._client().post(
            "/mockpay/api/v1/orders",
            json={
                "amount": amount_paise,
                "currency": currency,
                "receipt": receipt,
                "callback_url": callback_url,
                "webhook_url": webhook_url,
            },
            headers=self._headers,
        )
        resp.raise_for_status()
        return resp.json()

    def fetch_order(self, order_id: str) -> dict[str, Any]:
        resp = self._client().get(f"/mockpay/api/v1/orders/{order_id}", headers=self._headers)
        resp.raise_for_status()
        return resp.json()

    def fetch_payment(self, payment_id: str) -> dict[str, Any]:
        resp = self._client().get(f"/mockpay/api/v1/payments/{payment_id}", headers=self._headers)
        resp.raise_for_status()
        return resp.json()

    def refund_payment(self, payment_id: str, amount_paise: int, reason: str = "") -> dict[str, Any]:
        resp = self._client().post(
            f"/mockpay/api/v1/payments/{payment_id}/refund",
            json={"amount": amount_paise, "reason": reason or "Merchant refund"},
            headers=self._headers,
        )
        resp.raise_for_status()
        return resp.json()
