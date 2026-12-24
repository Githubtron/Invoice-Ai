"""Customer matching for scanned bills: GSTIN -> phone -> fuzzy name similarity."""

import re
from difflib import SequenceMatcher
from typing import Iterable, Optional, Tuple

from app.models import Customer

_LEGAL_SUFFIX_RE = re.compile(
    r"\b(pvt\.?|private|ltd\.?|limited|llp|inc\.?|corp\.?|corporation|co\.?|company|enterprises?|services?|traders?)\b",
    re.IGNORECASE,
)


def normalize_gstin(value: str | None) -> str:
    if not value:
        return ""
    return re.sub(r"[^A-Z0-9]", "", value.upper())


def normalize_phone(value: str | None) -> str:
    if not value:
        return ""
    digits = re.sub(r"\D", "", value)
    if len(digits) > 10:
        digits = digits[-10:]
    return digits


def normalize_party_name(value: str | None) -> str:
    if not value:
        return ""
    s = value.lower()
    s = s.replace("&", " and ")
    s = _LEGAL_SUFFIX_RE.sub(" ", s)
    s = re.sub(r"[^a-z0-9\s]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def name_similarity(a: str, b: str) -> float:
    na = normalize_party_name(a)
    nb = normalize_party_name(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    seq_ratio = SequenceMatcher(None, na, nb).ratio()
    tokens_a = set(na.split())
    tokens_b = set(nb.split())
    if tokens_a and tokens_b:
        jaccard = len(tokens_a & tokens_b) / len(tokens_a | tokens_b)
        overlap = len(tokens_a & tokens_b) / min(len(tokens_a), len(tokens_b))
    else:
        jaccard = 0.0
        overlap = 0.0
    blended = 0.50 * seq_ratio + 0.30 * jaccard + 0.20 * overlap
    return round(min(1.0, blended), 4)


def match_customer(
    customers: Iterable[Customer],
    *,
    party_name: str = "",
    gstin: str = "",
    phone: str = "",
    name_threshold: float = 0.72,
) -> Tuple[Optional[Customer], str, float]:
    """Return (matched_customer, reason, score) where reason is 'gstin', 'phone', 'name', or ''."""
    cust_list = list(customers)
    if not cust_list:
        return None, "", 0.0

    target_gstin = normalize_gstin(gstin)
    if len(target_gstin) == 15:
        for c in cust_list:
            if normalize_gstin(c.gst_number) == target_gstin:
                return c, "gstin", 1.0

    target_phone = normalize_phone(phone)
    if len(target_phone) == 10:
        for c in cust_list:
            if normalize_phone(c.phone) == target_phone:
                return c, "phone", 0.98

    if party_name and party_name.strip():
        best_cust: Optional[Customer] = None
        best_score = 0.0
        for c in cust_list:
            score = name_similarity(party_name, c.name)
            if score > best_score:
                best_score = score
                best_cust = c
        if best_cust is not None and best_score >= name_threshold:
            return best_cust, "name", best_score

    return None, "", 0.0
