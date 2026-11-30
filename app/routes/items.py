from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth import add_flash, get_current_user, require_csrf
from app.database import get_db
from app.models import Item, User
from app.routes.dashboard import render_app_page
from app.services.categorizer import predict_category
from app.services.invoice_service import parse_rupees_to_paise

router = APIRouter(prefix="/items", tags=["items"])


@router.get("/suggest-category")
def suggest_item_category(q: str = "", _user: User = Depends(get_current_user)):
    return {"category": predict_category(q)}


@router.get("", response_class=HTMLResponse)
def list_items(
    request: Request,
    q: str = "",
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    stmt = select(Item).where(Item.user_id == user.id).order_by(Item.name.asc())
    query = q.strip()
    if query:
        stmt = stmt.where(Item.name.ilike(f"%{query}%") | Item.description.ilike(f"%{query}%"))
    items = db.scalars(stmt).all()

    return render_app_page(
        request,
        "items/list.html",
        user,
        active_nav="items",
        context={
            "breadcrumbs": [{"label": "Dashboard", "href": "/dashboard"}, {"label": "Catalogue"}],
            "items": items,
            "q": query,
            "edit_item": None,
        },
    )


@router.post("", dependencies=[Depends(require_csrf)])
def create_item(
    name: str = Form(""),
    description: str = Form(""),
    default_price: str = Form("0"),
    tax_rate: float = Form(18.0),
    unit: str = Form("unit"),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    clean_name = name.strip()
    if not clean_name:
        resp = RedirectResponse(url="/items", status_code=303)
        add_flash(resp, "Item name is required.", "error")
        return resp

    item = Item(
        user_id=user.id,
        name=clean_name,
        description=description.strip() or None,
        default_price=parse_rupees_to_paise(default_price),
        tax_rate=max(0.0, min(100.0, float(tax_rate))),
        unit=unit.strip() or "unit",
    )
    db.add(item)
    db.commit()

    resp = RedirectResponse(url="/items", status_code=303)
    add_flash(resp, f"Added '{item.name}' to catalogue.", "success")
    return resp


@router.get("/{item_id}/edit", response_class=HTMLResponse)
def edit_item_page(
    request: Request,
    item_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    edit_item = db.scalar(select(Item).where(Item.id == item_id, Item.user_id == user.id))
    if not edit_item:
        return request.app.state.templates.TemplateResponse(request=request, name="errors/404.html", status_code=404)

    items = db.scalars(select(Item).where(Item.user_id == user.id).order_by(Item.name.asc())).all()
    return render_app_page(
        request,
        "items/list.html",
        user,
        active_nav="items",
        context={
            "breadcrumbs": [
                {"label": "Dashboard", "href": "/dashboard"},
                {"label": "Catalogue", "href": "/items"},
                {"label": f"Edit {edit_item.name}"},
            ],
            "items": items,
            "q": "",
            "edit_item": edit_item,
        },
    )


@router.post("/{item_id}", dependencies=[Depends(require_csrf)])
def update_item(
    item_id: int,
    name: str = Form(""),
    description: str = Form(""),
    default_price: str = Form("0"),
    tax_rate: float = Form(18.0),
    unit: str = Form("unit"),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    item = db.scalar(select(Item).where(Item.id == item_id, Item.user_id == user.id))
    if not item:
        resp = RedirectResponse(url="/items", status_code=303)
        add_flash(resp, "Item not found.", "error")
        return resp

    if not name.strip():
        resp = RedirectResponse(url=f"/items/{item_id}/edit", status_code=303)
        add_flash(resp, "Item name cannot be empty.", "error")
        return resp

    item.name = name.strip()
    item.description = description.strip() or None
    item.default_price = parse_rupees_to_paise(default_price)
    item.tax_rate = max(0.0, min(100.0, float(tax_rate)))
    item.unit = unit.strip() or "unit"
    db.commit()

    resp = RedirectResponse(url="/items", status_code=303)
    add_flash(resp, f"Updated '{item.name}'.", "success")
    return resp


@router.post("/{item_id}/delete", dependencies=[Depends(require_csrf)])
def delete_item(
    item_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    item = db.scalar(select(Item).where(Item.id == item_id, Item.user_id == user.id))
    if item:
        name = item.name
        db.delete(item)
        db.commit()
        resp = RedirectResponse(url="/items", status_code=303)
        add_flash(resp, f"Removed '{name}' from catalogue.", "success")
        return resp

    resp = RedirectResponse(url="/items", status_code=303)
    add_flash(resp, "Item not found.", "error")
    return resp
