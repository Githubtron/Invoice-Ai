import json
import re
from types import SimpleNamespace
from fastapi.testclient import TestClient
from sqlalchemy import select

from app import create_app
from app.database import Base, SessionLocal, engine
from app.models import LLMLog, User
from app.services.assistant_service import tool_get_overdue_invoices
from seed import main as run_seed


def _csrf(html: str) -> str:
    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', html)
    assert m
    return m.group(1)


def _decode_sse(body: str) -> str:
    parts = []
    for line in body.splitlines():
        if line.startswith("data: "):
            obj = json.loads(line[6:])
            if "chunk" in obj:
                parts.append(obj["chunk"])
    return "".join(parts)


def test_assistant_without_api_key_is_friendly_and_streams(monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    run_seed()

    app = create_app()
    with TestClient(app) as client:
        lp = client.get("/login")
        client.post(
            "/login",
            data={"csrf_token": _csrf(lp.text), "email": "demo@example.com", "password": "password123"},
            follow_redirects=True,
        )
        page = client.get("/assistant")
        assert page.status_code == 200
        assert "No LLM API key is set" in page.text
        assert "OPENROUTER_API_KEY" in page.text
        csrf = _csrf(page.text)

        sse = client.post(
            "/assistant/stream",
            data={"prompt": "Which customers have overdue invoices?"},
            headers={"X-CSRF-Token": csrf},
        )
        assert sse.status_code == 200
        assert "text/event-stream" in sse.headers["content-type"]
        full = _decode_sse(sse.text)
        assert "No AI API key" in full
        assert "OPENROUTER_API_KEY" in full
        assert "/invoices?status=overdue" in full


def test_openrouter_settings_and_env_detection(monkeypatch):
    from app.config import settings
    from app.services.assistant_service import is_llm_configured

    assert settings.litellm_model.startswith("openrouter/")
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    assert is_llm_configured() is False

    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-test-key")
    assert is_llm_configured() is True


def test_assistant_tool_calling_cache_and_llm_logs(monkeypatch):
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    run_seed()

    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.email == "demo@example.com"))
        overdue = tool_get_overdue_invoices(db, user.id)
        assert overdue["count"] == 4
        # Other user has 0 overdue invoices (strict user scoping)
        assert tool_get_overdue_invoices(db, 999)["count"] == 0

    calls = {"count": 0}

    def fake_completion(**kwargs):
        calls["count"] += 1
        if calls["count"] == 1:
            tc = SimpleNamespace(
                id="call_1",
                function=SimpleNamespace(name="get_overdue_invoices", arguments="{}"),
            )
            msg = SimpleNamespace(content=None, tool_calls=[tc])
            return SimpleNamespace(
                choices=[SimpleNamespace(message=msg)],
                usage=SimpleNamespace(total_tokens=40),
            )
        msg = SimpleNamespace(
            content="You have 4 overdue invoices including [Sharma Kirana](/customers/1).",
            tool_calls=None,
        )
        return SimpleNamespace(
            choices=[SimpleNamespace(message=msg)],
            usage=SimpleNamespace(total_tokens=60),
        )

    import app.services.assistant_service as asst_mod
    monkeypatch.setattr(asst_mod, "is_llm_configured", lambda: True)
    monkeypatch.setattr(asst_mod.litellm, "completion", fake_completion)

    app = create_app()
    with TestClient(app) as client:
        lp = client.get("/login")
        client.post(
            "/login",
            data={"csrf_token": _csrf(lp.text), "email": "demo@example.com", "password": "password123"},
            follow_redirects=True,
        )
        csrf = _csrf(client.get("/assistant").text)

        # First call invokes LiteLLM + tool
        r1 = client.post(
            "/assistant/stream",
            data={"prompt": "Who is overdue?"},
            headers={"X-CSRF-Token": csrf},
        )
        assert r1.status_code == 200
        assert "Sharma Kirana" in _decode_sse(r1.text)
        assert calls["count"] == 2

        # Second identical call hits exact-match cache without calling LiteLLM
        r2 = client.post(
            "/assistant/stream",
            data={"prompt": "Who is overdue?"},
            headers={"X-CSRF-Token": csrf},
        )
        assert r2.status_code == 200
        assert '"cache_hit": true' in r2.text
        assert calls["count"] == 2

    with SessionLocal() as db:
        logs = db.scalars(select(LLMLog).order_by(LLMLog.id.asc())).all()
        assert len(logs) == 2
        assert logs[0].cache_hit is False
        assert logs[1].cache_hit is True


def test_assistant_errors_are_not_cached(monkeypatch):
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    run_seed()

    attempts = {"n": 0}

    def flaky_completion(**kwargs):
        attempts["n"] += 1
        if attempts["n"] <= 2:
            raise RuntimeError("transient gateway error")
        msg = SimpleNamespace(content="Recovered answer with [Dashboard](/dashboard).", tool_calls=None)
        return SimpleNamespace(choices=[SimpleNamespace(message=msg)], usage=SimpleNamespace(total_tokens=15))

    import app.services.assistant_service as asst_mod
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-test")
    monkeypatch.setattr(asst_mod.litellm, "completion", flaky_completion)

    app = create_app()
    with TestClient(app) as client:
        lp = client.get("/login")
        client.post(
            "/login",
            data={"csrf_token": _csrf(lp.text), "email": "demo@example.com", "password": "password123"},
            follow_redirects=True,
        )
        csrf = _csrf(client.get("/assistant").text)

        first = client.post("/assistant/stream", data={"prompt": "Retry check?"}, headers={"X-CSRF-Token": csrf})
        assert first.status_code == 200
        assert "could not complete the request" in _decode_sse(first.text)

        second = client.post("/assistant/stream", data={"prompt": "Retry check?"}, headers={"X-CSRF-Token": csrf})
        assert second.status_code == 200
        assert "Recovered answer" in _decode_sse(second.text)
        assert attempts["n"] == 3
