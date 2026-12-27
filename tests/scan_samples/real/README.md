# Real Phone Bill Samples (`tests/scan_samples/real/`)

Drop your real phone photos / PDFs of bills here (`.jpg`, `.jpeg`, `.png`, `.webp`, `.pdf`), along with a `ground_truth.json` array matching this schema:

```json
[
  {
    "file": "my_bill_01.jpg",
    "type": "Real phone photo (printed GST)",
    "party_name": "Sharma Kirana & General Store",
    "gstin": "27AABCS1429B1Z5",
    "invoice_number": "SK-2026-108",
    "issue_date": "2026-11-14",
    "items": [
      {"description": "Basmati Rice 5kg", "qty": 2, "rate": 450.0, "amount": 900.0}
    ],
    "subtotal": 900.0,
    "tax": 162.0,
    "total": 1062.0
  }
]
```

`python eval_scan.py` automatically discovers and evaluates all samples inside both `tests/scan_samples/synthetic/` and `tests/scan_samples/real/` (if `ground_truth.json` exists).
