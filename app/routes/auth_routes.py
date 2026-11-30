from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth import (
    add_flash,
    check_login_rate_limit,
    clear_failed_logins,
    clear_session_cookie,
    get_current_user_optional,
    get_or_create_csrf_token,
    pop_flashes,
    record_failed_login,
    require_csrf,
    safe_next_url,
    set_session_cookie,
)
from app.database import get_db
from app.models import User
from app.utils import hash_password, verify_password

router = APIRouter(tags=["auth"])


def _render(request: Request, template_name: str, context: dict, status_code: int = 200):
    templates = request.app.state.templates
    base_ctx = {
        "request": request,
        "csrf_token": get_or_create_csrf_token(request),
        "flashes": pop_flashes(request),
    }
    base_ctx.update(context)
    return templates.TemplateResponse(request=request, name=template_name, context=base_ctx, status_code=status_code)


@router.get("/login", response_class=HTMLResponse)
def login_page(
    request: Request,
    next: str = "/dashboard",
    user: User | None = Depends(get_current_user_optional),
):
    target = safe_next_url(next)
    if user:
        return RedirectResponse(url=target, status_code=303)
    return _render(request, "auth/login.html", {"next_url": target, "error": None, "email": ""})


@router.post("/login", response_class=HTMLResponse, dependencies=[Depends(require_csrf)])
def login_submit(
    request: Request,
    email: str = Form(""),
    password: str = Form(""),
    next: str = Form("/dashboard"),
    db: Session = Depends(get_db),
):
    target = safe_next_url(next)
    clean_email = email.strip().lower()
    client_host = request.client.host if request.client else "unknown"
    rate_key = f"{client_host}:{clean_email}"

    wait_seconds = check_login_rate_limit(rate_key)
    if wait_seconds is not None:
        return _render(
            request,
            "auth/login.html",
            {
                "next_url": target,
                "email": email,
                "error": f"Too many failed login attempts. Please wait {wait_seconds} seconds before trying again.",
            },
            status_code=429,
        )

    user = db.scalar(select(User).where(User.email == clean_email))
    if not user or not verify_password(password, user.password_hash):
        record_failed_login(rate_key)
        return _render(
            request,
            "auth/login.html",
            {
                "next_url": target,
                "email": email,
                "error": "Incorrect email or password. Please check your details and try again.",
            },
            status_code=400,
        )

    clear_failed_logins(rate_key)
    resp = RedirectResponse(url=target, status_code=303)
    set_session_cookie(resp, user.id)
    add_flash(resp, f"Welcome back, {user.name}!", "success")
    return resp


@router.get("/signup", response_class=HTMLResponse)
def signup_page(
    request: Request,
    user: User | None = Depends(get_current_user_optional),
):
    if user:
        return RedirectResponse(url="/dashboard", status_code=303)
    return _render(
        request,
        "auth/signup.html",
        {"error": None, "name": "", "business_name": "", "email": ""},
    )


@router.post("/signup", response_class=HTMLResponse, dependencies=[Depends(require_csrf)])
def signup_submit(
    request: Request,
    name: str = Form(""),
    business_name: str = Form(""),
    email: str = Form(""),
    password: str = Form(""),
    db: Session = Depends(get_db),
):
    clean_name = name.strip()
    clean_biz = business_name.strip() or None
    clean_email = email.strip().lower()

    if not clean_name or not clean_email or "@" not in clean_email:
        return _render(
            request,
            "auth/signup.html",
            {
                "error": "Please enter your name and a valid email address.",
                "name": name,
                "business_name": business_name,
                "email": email,
            },
            status_code=400,
        )

    if len(password) < 6:
        return _render(
            request,
            "auth/signup.html",
            {
                "error": "Password must be at least 6 characters long.",
                "name": name,
                "business_name": business_name,
                "email": email,
            },
            status_code=400,
        )

    existing = db.scalar(select(User).where(User.email == clean_email))
    if existing:
        return _render(
            request,
            "auth/signup.html",
            {
                "error": "An account with this email already exists. Try signing in instead.",
                "name": name,
                "business_name": business_name,
                "email": email,
            },
            status_code=400,
        )

    user = User(
        name=clean_name,
        business_name=clean_biz,
        email=clean_email,
        password_hash=hash_password(password),
        onboarding_done=False,
    )
    db.add(user)
    db.commit()
    db.refresh(user)

    resp = RedirectResponse(url="/dashboard", status_code=303)
    set_session_cookie(resp, user.id)
    add_flash(resp, "Account created! Follow the checklist below to get started.", "success")
    return resp


@router.post("/logout", dependencies=[Depends(require_csrf)])
def logout_submit():
    resp = RedirectResponse(url="/login", status_code=303)
    clear_session_cookie(resp)
    add_flash(resp, "You have been signed out.", "info")
    return resp
