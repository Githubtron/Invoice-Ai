"""Sequential batch bill upload queue with rate-limit pacing, 429 backoff, and live progress."""

import secrets
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Optional

from app.database import SessionLocal
from app.models import User
from app.services.scan_automation import process_scanned_bill


@dataclass
class BatchItemResult:
    filename: str
    content_type: str
    status: str = "pending"  # pending | processing | created | needs_review | failed
    invoice_id: Optional[int] = None
    invoice_number: str = ""
    scan_record_id: Optional[int] = None
    model_used: str = ""
    cache_hit: bool = False
    message: str = ""


@dataclass
class BatchJob:
    job_id: str
    user_id: int
    total: int
    completed: int = 0
    done: bool = False
    items: list[BatchItemResult] = field(default_factory=list)
    _payloads: list[bytes] = field(default_factory=list, repr=False)


_LOCK = threading.Lock()
_JOBS: dict[str, BatchJob] = {}


def create_batch_job(user_id: int, staged_files: list[tuple[str, str, bytes]]) -> BatchJob:
    """Register a batch upload job and return it."""
    job_id = secrets.token_hex(8)
    items = [BatchItemResult(filename=fn, content_type=ct) for fn, ct, _b in staged_files]
    payloads = [b for _fn, _ct, b in staged_files]
    job = BatchJob(job_id=job_id, user_id=user_id, total=len(items), items=items, _payloads=payloads)
    with _LOCK:
        _JOBS[job_id] = job
    return job


def get_batch_job(user_id: int, job_id: str) -> Optional[BatchJob]:
    with _LOCK:
        job = _JOBS.get(job_id)
        if not job or job.user_id != user_id:
            return None
        return job


def process_batch_job(
    job_id: str,
    *,
    db_factory=SessionLocal,
    sleep_fn: Callable[[float], None] = time.sleep,
    inter_item_delay: float = 3.0,
    allow_llm_in_tests: bool = False,
    ocr_fn: Callable[[bytes], str] | None = None,
) -> Optional[BatchJob]:
    """Process staged batch files sequentially with rate-limit pacing and 429 backoff."""
    with _LOCK:
        job = _JOBS.get(job_id)
    if not job:
        return None

    for idx, item in enumerate(job.items):
        raw_bytes = job._payloads[idx]
        with _LOCK:
            item.status = "processing"

        if not raw_bytes:
            with _LOCK:
                item.status = "failed"
                item.message = "Empty file."
                job.completed += 1
            continue

        used_cloud = False
        cache_hit = False
        try:
            with db_factory() as db:
                user = db.get(User, job.user_id)
                if not user:
                    raise RuntimeError("User not found.")
                out = process_scanned_bill(
                    db,
                    user,
                    raw_bytes=raw_bytes,
                    filename=item.filename,
                    content_type=item.content_type,
                    ocr_fn=ocr_fn,
                    allow_llm_in_tests=allow_llm_in_tests,
                    sleep_fn=sleep_fn,
                    max_rate_limit_retries=3,
                )
                res = out["result"]
                used_cloud = res.extractor_used == "vision_llm"
                cache_hit = bool(res.cache_hit)
                with _LOCK:
                    item.scan_record_id = out["scan_record"].id
                    item.model_used = res.model_used
                    item.cache_hit = cache_hit
                    if out["outcome"] == "auto_created":
                        inv = out["invoice"]
                        item.status = "created"
                        item.invoice_id = inv.id
                        item.invoice_number = inv.invoice_number
                        item.message = f"Draft {inv.invoice_number} created."
                    else:
                        item.status = "needs_review"
                        reasons = out.get("blocking_reasons") or []
                        item.message = reasons[0] if reasons else "Review required."
        except Exception as exc:
            with _LOCK:
                item.status = "failed"
                item.message = str(exc)[:180]
        finally:
            with _LOCK:
                job.completed += 1

        # Pace subsequent cloud LLM calls to stay under Groq free-tier TPM limits
        if idx < job.total - 1 and used_cloud and not cache_hit and inter_item_delay > 0:
            sleep_fn(inter_item_delay)

    with _LOCK:
        job.done = True
        job._payloads = []
    return job


def start_batch_job_async(job_id: str) -> None:
    t = threading.Thread(target=process_batch_job, args=(job_id,), daemon=True)
    t.start()
