"""AI Assistant service using LiteLLM, safe user-scoped read-only tools, exact-match cache, and SSE."""

import json
import os
from datetime import date
from typing import AsyncGenerator

os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")

import litellm
from dotenv import load_dotenv
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.config import settings
from app.models import Customer, Invoice, LLMLog, PaymentAttempt, PaymentOrder, User
from app.utils import format_inr


def _refresh_env() -> None:
    if "PYTEST_CURRENT_TEST" not in os.environ:
        load_dotenv(override=True)


def _get_openrouter_key() -> str:
    _refresh_env()
    return os.getenv("OPENROUTER_API_KEY", "").strip()


def is_llm_configured() -> bool:
    return bool(_get_openrouter_key())


# --- Safe, read-only, strictly user-scoped tool functions (NO raw SQL) ---


def tool_get_overdue_invoices(db: Session, user_id: int) -> dict:
    invoices = db.scalars(
        select(Invoice)
        .where(Invoice.user_id == user_id, Invoice.is_draft.is_(False))
        .options(
            selectinload(Invoice.customer),
            selectinload(Invoice.items),
            selectinload(Invoice.payment_orders)
            .selectinload(PaymentOrder.attempts)
            .selectinload(PaymentAttempt.refunds),
        )
    ).all()
    overdue = [inv for inv in invoices if inv.status == "overdue"]
    return {
        "count": len(overdue),
        "total_overdue_inr": format_inr(sum(i.balance_due_paise for i in overdue)),
        "invoices": [
            {
                "invoice_number": inv.invoice_number,
                "invoice_url": f"/invoices/{inv.id}",
                "customer_name": inv.customer.name,
                "customer_url": f"/customers/{inv.customer.id}",
                "due_date": inv.due_date.isoformat(),
                "balance_due": format_inr(inv.balance_due_paise),
            }
            for inv in overdue[:10]
        ],
    }


def tool_get_unpaid_summary(db: Session, user_id: int, this_month_only: bool = False) -> dict:
    month_start = date.today().replace(day=1)
    invoices = db.scalars(
        select(Invoice)
        .where(Invoice.user_id == user_id, Invoice.is_draft.is_(False))
        .options(
            selectinload(Invoice.customer),
            selectinload(Invoice.items),
            selectinload(Invoice.payment_orders)
            .selectinload(PaymentOrder.attempts)
            .selectinload(PaymentAttempt.refunds),
        )
    ).all()

    open_statuses = ("unpaid", "partially_paid", "overdue")
    matched = [
        inv
        for inv in invoices
        if inv.status in open_statuses and (not this_month_only or inv.issue_date >= month_start)
    ]
    return {
        "scope": "this_month" if this_month_only else "all_time",
        "count": len(matched),
        "total_unpaid_inr": format_inr(sum(i.balance_due_paise for i in matched)),
        "invoices": [
            {
                "invoice_number": inv.invoice_number,
                "invoice_url": f"/invoices/{inv.id}",
                "customer_name": inv.customer.name,
                "customer_url": f"/customers/{inv.customer.id}",
                "status": inv.status,
                "balance_due": format_inr(inv.balance_due_paise),
            }
            for inv in matched[:10]
        ],
    }


def tool_get_revenue_summary(db: Session, user_id: int) -> dict:
    month_start = date.today().replace(day=1)
    invoices = db.scalars(
        select(Invoice)
        .where(Invoice.user_id == user_id, Invoice.is_draft.is_(False))
        .options(
            selectinload(Invoice.items),
            selectinload(Invoice.payment_orders)
            .selectinload(PaymentOrder.attempts)
            .selectinload(PaymentAttempt.refunds),
        )
    ).all()
    total_billed = sum(i.total_paise for i in invoices)
    total_paid = sum(i.paid_paise for i in invoices)
    paid_this_month = 0
    for inv in invoices:
        for order in inv.payment_orders:
            for att in order.attempts:
                if att.status in ("captured", "refunded") and att.created_at.date() >= month_start:
                    ref = sum(r.amount for r in att.refunds if r.status == "processed")
                    paid_this_month += max(0, att.amount - ref)
    return {
        "invoice_count": len(invoices),
        "total_billed_inr": format_inr(total_billed),
        "total_paid_inr": format_inr(total_paid),
        "paid_this_month_inr": format_inr(paid_this_month),
        "total_outstanding_inr": format_inr(sum(i.balance_due_paise for i in invoices)),
    }


def tool_search_customer(db: Session, user_id: int, query: str) -> dict:
    customers = db.scalars(
        select(Customer)
        .where(Customer.user_id == user_id, Customer.name.ilike(f"%{query.strip()}%"))
        .options(selectinload(Customer.invoices).selectinload(Invoice.items))
        .limit(5)
    ).all()
    return {
        "customers": [
            {
                "name": c.name,
                "customer_url": f"/customers/{c.id}",
                "invoice_count": len(c.invoices),
                "invoices": [
                    {"invoice_number": i.invoice_number, "invoice_url": f"/invoices/{i.id}", "status": i.status}
                    for i in c.invoices[:5]
                ],
            }
            for c in customers
        ]
    }


TOOL_SCHEMAS = [
    {
        "type": "function",
        "function": {
            "name": "get_overdue_invoices",
            "description": "Get all overdue invoices and customers who owe overdue amounts.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_unpaid_summary",
            "description": "Get unpaid, partially paid, and overdue invoices summary.",
            "parameters": {
                "type": "object",
                "properties": {
                    "this_month_only": {
                        "type": "boolean",
                        "description": "If true, filter to invoices issued this month.",
                    }
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_revenue_summary",
            "description": "Get overall revenue, paid this month, and outstanding totals.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_customer",
            "description": "Search customers by name and list their invoices.",
            "parameters": {
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "required": ["query"],
            },
        },
    },
]


def _execute_tool(db: Session, user_id: int, name: str, args: dict) -> dict:
    if name == "get_overdue_invoices":
        return tool_get_overdue_invoices(db, user_id)
    if name == "get_unpaid_summary":
        return tool_get_unpaid_summary(db, user_id, bool(args.get("this_month_only", False)))
    if name == "get_revenue_summary":
        return tool_get_revenue_summary(db, user_id)
    if name == "search_customer":
        return tool_search_customer(db, user_id, str(args.get("query", "")))
    return {"error": f"Unknown tool: {name}"}


def _log_llm_call(
    db: Session,
    user_id: int,
    prompt: str,
    response_text: str,
    model: str,
    tokens_used: int = 0,
    cache_hit: bool = False,
) -> None:
    db.add(
        LLMLog(
            user_id=user_id,
            prompt=prompt,
            response=response_text,
            model=model,
            tokens_used=tokens_used,
            cache_hit=cache_hit,
        )
    )
    db.commit()


def _completion_with_retry(**kwargs):
    """Retry transient timeouts/errors without relying on LiteLLM's optional tenacity dependency."""
    last_exc: Exception | None = None
    for _ in range(2):
        try:
            return litellm.completion(timeout=25, num_retries=0, **kwargs)
        except Exception as exc:
            last_exc = exc
    assert last_exc is not None
    raise last_exc


def run_assistant_query(db: Session, user: User, prompt: str) -> tuple[str, bool]:
    """Return (markdown_response, cache_hit) using exact-match cache and LiteLLM tool calling."""
    clean_prompt = prompt.strip()
    if not clean_prompt:
        return "Please type a question about your invoices or customers.", False

    # Exact-match cache check scoped to user (never return cached error or unconfigured notices)
    cached = db.scalar(
        select(LLMLog)
        .where(
            LLMLog.user_id == user.id,
            LLMLog.prompt == clean_prompt,
            LLMLog.cache_hit.is_(False),
            LLMLog.model != "none",
            ~LLMLog.model.like("%:error"),
        )
        .order_by(LLMLog.id.desc())
    )
    if cached:
        _log_llm_call(db, user.id, clean_prompt, cached.response, cached.model, tokens_used=0, cache_hit=True)
        return cached.response, True

    api_key = _get_openrouter_key()
    if not api_key:
        msg = (
            "No AI API key is configured in `.env` (`OPENROUTER_API_KEY`). "
            "Add your key to enable live AI responses. Meanwhile, you can view "
            "[Overdue Invoices](/invoices?status=overdue), [All Open Dues](/invoices?status=unpaid_all), "
            "or your [Dashboard](/dashboard)."
        )
        _log_llm_call(db, user.id, clean_prompt, msg, "none", tokens_used=0, cache_hit=False)
        return msg, False

    if not os.getenv("OPENROUTER_API_KEY"):
        os.environ["OPENROUTER_API_KEY"] = api_key

    messages = [
        {
            "role": "system",
            "content": (
                "You are InvoiceAI Assistant for an Indian MSME owner. "
                "Use the provided read-only tools to answer questions accurately. "
                "Always include clickable markdown links like [INV-123](/invoices/1) or [Customer](/customers/1) "
                "using the exact URLs returned by the tools. Keep answers concise and plain-language."
            ),
        },
        {"role": "user", "content": clean_prompt},
    ]

    total_tokens = 0
    model_name = (os.getenv("LITELLM_MODEL") or settings.litellm_model).strip()
    try:
        # Up to 2 tool-calling rounds
        for _ in range(2):
            resp = _completion_with_retry(
                model=model_name,
                messages=messages,
                tools=TOOL_SCHEMAS,
            )
            usage = getattr(resp, "usage", None)
            if usage and getattr(usage, "total_tokens", None):
                total_tokens += int(usage.total_tokens)

            choice_msg = resp.choices[0].message
            tool_calls = getattr(choice_msg, "tool_calls", None)
            if not tool_calls:
                text = (choice_msg.content or "").strip() or "I could not find an answer."
                _log_llm_call(db, user.id, clean_prompt, text, model_name, tokens_used=total_tokens, cache_hit=False)
                return text, False

            messages.append(choice_msg)
            for tc in tool_calls:
                fn_name = tc.function.name
                try:
                    fn_args = json.loads(tc.function.arguments or "{}")
                except json.JSONDecodeError:
                    fn_args = {}
                tool_result = _execute_tool(db, user.id, fn_name, fn_args)
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "content": json.dumps(tool_result),
                    }
                )

        final_resp = _completion_with_retry(model=model_name, messages=messages)
        text = (final_resp.choices[0].message.content or "").strip() or "Done."
        _log_llm_call(db, user.id, clean_prompt, text, model_name, tokens_used=total_tokens, cache_hit=False)
        return text, False
    except Exception as exc:
        status = getattr(exc, "status_code", "")
        code_suffix = f" {status}" if status else ""
        err_msg = (
            f"The AI assistant could not complete the request ({type(exc).__name__}{code_suffix}). "
            "Please check LITELLM_MODEL and OPENROUTER_API_KEY in .env and try again."
        )
        _log_llm_call(db, user.id, clean_prompt, err_msg, f"{model_name}:error", tokens_used=total_tokens, cache_hit=False)
        return err_msg, False


async def sse_stream_text(text: str, cache_hit: bool) -> AsyncGenerator[str, None]:
    """Yield Server-Sent Events chunks word-by-word so the UI streams smoothly."""
    meta = json.dumps({"cache_hit": cache_hit})
    yield f"event: meta\ndata: {meta}\n\n"

    words = text.split(" ")
    for idx, word in enumerate(words):
        chunk = word if idx == len(words) - 1 else word + " "
        yield f"data: {json.dumps({'chunk': chunk})}\n\n"

    yield "event: done\ndata: {}\n\n"
