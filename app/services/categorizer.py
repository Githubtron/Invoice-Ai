"""Runtime expense category suggester using the trained TF-IDF + LogisticRegression model."""

import pickle
from pathlib import Path

CATEGORIES = [
    "Kitchen Supplies",
    "Transport",
    "Utilities",
    "Salary",
    "Equipment",
    "Marketing",
    "Rent",
    "Other",
]

DEFAULT_MODEL_PATH = Path(__file__).resolve().parent.parent.parent / "ml" / "model.pkl"
_cached_model = None
_cached_path: Path | None = None


def load_model(model_path: Path | None = None):
    global _cached_model, _cached_path
    target = model_path or DEFAULT_MODEL_PATH
    if _cached_model is not None and _cached_path == target:
        return _cached_model
    if not target.is_file():
        return None
    try:
        with target.open("rb") as f:
            model = pickle.load(f)
        _cached_model = model
        _cached_path = target
        return model
    except Exception:
        return None


def clear_model_cache() -> None:
    global _cached_model, _cached_path
    _cached_model = None
    _cached_path = None


def predict_category(description: str, model_path: Path | None = None) -> str:
    """Predict expense category for a line item description. Falls back to 'Other' if missing."""
    clean = (description or "").strip()
    if not clean:
        return "Other"
    model = load_model(model_path=model_path)
    if model is None:
        return "Other"
    try:
        pred = str(model.predict([clean])[0])
        return pred if pred in CATEGORIES else "Other"
    except Exception:
        return "Other"
