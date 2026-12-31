import json
import secrets
import time
from collections import defaultdict
from typing import Optional
from urllib.parse import quote

from fastapi import Depends, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.database import get_db
from app.models import User

SESSION_COOKIE = "invoiceai_session"
CSRF_COOKIE = "invoiceai_csrf"
FLASH_COOKIE = "invoiceai_flash"
SESSION_MAX_AGE = 60 * 60 * 24  # 24 hours

_session_serializer = URLSafeTimedSerializer(settings.secret_key, salt="invoiceai-session")
_csrf_serializer = URLSafeTimedSerializer(settings.secret_key, salt="invoiceai-csrf")
_flash_serializer = URLSafeTimedSerializer(settings.secret_key, salt="invoiceai-flash")

# Simple in-memory login rate limiter: key -> list of failed attempt timestamps
_login_attempts: dict[str, list[float]] = defaultdict(list)
LOGIN_WINDOW_SECONDS = 300
LOGIN_MAX_ATTEMPTS = 10


class AuthRedirectException(Exception):
    """Raised when a protected route needs the user to sign in."""

    def __init__(self, next_url: str, expired: bool = False):
        self.next_url = next_url
        self.expired = expired


def safe_next_url(next_url: Optional[str], default: str = "/dashboard") -> str:
    """Allow only relative internal paths to prevent open-redirect vulnerabilities."""
    if not next_url:
        return default
    cleaned = next_url.strip()
    if not cleaned.startswith("/") or cleaned.startswith("//"):
        return default
    return cleaned


def set_session_cookie(response: Response, user_id: int) -> None:
    token = _session_serializer.dumps({"uid": user_id})
    response.set_cookie(
        key=SESSION_COOKIE,
        value=token,
        max_age=SESSION_MAX_AGE,
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure,
    )


def clear_session_cookie(response: Response) -> None:
    response.delete_cookie(key=SESSION_COOKIE, httponly=True, samesite="lax", secure=settings.cookie_secure)


def read_session_user_id(request: Request, max_age: int = SESSION_MAX_AGE) -> tuple[Optional[int], bool]:
    """Return (user_id, was_expired)."""
    raw = request.cookies.get(SESSION_COOKIE)
    if not raw:
        return None, False
    try:
        data = _session_serializer.loads(raw, max_age=max_age)
        uid = data.get("uid")
        return (int(uid) if uid is not None else None), False
    except SignatureExpired:
        return None, True
    except (BadSignature, ValueError, TypeError):
        return None, False


def get_current_user_optional(
    request: Request,
    db: Session = Depends(get_db),
) -> Optional[User]:
    uid, _ = read_session_user_id(request)
    if uid is None:
        return None
    return db.scalar(select(User).where(User.id == uid))


def get_current_user(
    request: Request,
    db: Session = Depends(get_db),
) -> User:
    uid, expired = read_session_user_id(request)
    next_path = request.url.path
    if request.url.query:
        next_path = f"{next_path}?{request.url.query}"

    if uid is None:
        raise AuthRedirectException(next_url=safe_next_url(next_path), expired=expired)

    user = db.scalar(select(User).where(User.id == uid))
    if not user:
        raise AuthRedirectException(next_url=safe_next_url(next_path), expired=False)
    return user


# --- CSRF Helpers ---


def get_or_create_csrf_token(request: Request) -> str:
    """Return the signed CSRF token for this request, creating one if absent."""
    cached = getattr(request.state, "csrf_token", None)
    if cached:
        return cached

    raw_cookie = request.cookies.get(CSRF_COOKIE)
    if raw_cookie:
        try:
            _csrf_serializer.loads(raw_cookie, max_age=SESSION_MAX_AGE * 7)
            request.state.csrf_token = raw_cookie
            request.state.set_csrf_cookie = False
            return raw_cookie
        except (SignatureExpired, BadSignature):
            pass

    token = _csrf_serializer.dumps({"nonce": secrets.token_urlsafe(24)})
    request.state.csrf_token = token
    request.state.set_csrf_cookie = True
    return token


async def require_csrf(request: Request) -> None:
    """Validate CSRF token from X-CSRF-Token header or form field."""
    cookie_token = request.cookies.get(CSRF_COOKIE)
    submitted = request.headers.get("X-CSRF-Token")

    if not submitted:
        content_type = request.headers.get("content-type", "")
        if "application/x-www-form-urlencoded" in content_type or "multipart/form-data" in content_type:
            form = await request.form()
            val = form.get("csrf_token")
            submitted = str(val) if val is not None else None

    if not cookie_token or not submitted or not secrets.compare_digest(cookie_token, submitted):
        raise HTTPException(
            status_code=403,
            detail="Security check failed (invalid or missing CSRF token). Please reload the page and try again.",
        )

    try:
        _csrf_serializer.loads(cookie_token, max_age=SESSION_MAX_AGE * 7)
    except (SignatureExpired, BadSignature):
        raise HTTPException(
            status_code=403,
            detail="Your security token expired. Please reload the page and try again.",
        )


# --- Flash Messages ---


def add_flash(response: Response, message: str, category: str = "info") -> None:
    """Store a one-time flash toast in a signed cookie."""
    payload = _flash_serializer.dumps([{"type": category, "message": message}])
    response.set_cookie(
        key=FLASH_COOKIE,
        value=payload,
        max_age=120,
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure,
    )


def pop_flashes(request: Request) -> list[dict[str, str]]:
    """Read flash messages from request cookie and mark for deletion."""
    raw = request.cookies.get(FLASH_COOKIE)
    if not raw:
        return []
    try:
        data = _flash_serializer.loads(raw, max_age=120)
        request.state.clear_flash_cookie = True
        if isinstance(data, list):
            return data
    except (SignatureExpired, BadSignature, json.JSONDecodeError):
        request.state.clear_flash_cookie = True
    return []


# --- Rate Limiting ---


def check_login_rate_limit(key: str) -> Optional[int]:
    """Return remaining seconds to wait if rate-limited, else None."""
    now = time.monotonic()
    cutoff = now - LOGIN_WINDOW_SECONDS
    recent = [ts for ts in _login_attempts[key] if ts > cutoff]
    _login_attempts[key] = recent
    if len(recent) >= LOGIN_MAX_ATTEMPTS:
        wait_sec = int(max(1, LOGIN_WINDOW_SECONDS - (now - recent[0])))
        return wait_sec
    return None


def record_failed_login(key: str) -> None:
    _login_attempts[key].append(time.monotonic())


def clear_failed_logins(key: str) -> None:
    _login_attempts.pop(key, None)


def build_login_redirect(next_url: str, expired: bool = False) -> RedirectResponse:
    encoded = quote(safe_next_url(next_url), safe="/")
    target = f"/login?next={encoded}"
    resp = RedirectResponse(url=target, status_code=303)
    if expired:
        add_flash(resp, "Your session expired. Please sign in again to continue.", "warning")
    return resp
