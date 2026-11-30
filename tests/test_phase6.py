import csv
import re
from pathlib import Path
from fastapi.testclient import TestClient

from app import create_app
from app.database import Base, engine
from app.services.categorizer import CATEGORIES, clear_model_cache, predict_category
from ml.train import DATA_PATH, MODEL_PATH, train_and_save


def _csrf(html: str) -> str:
    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', html)
    assert m
    return m.group(1)


def test_dataset_size_and_training_accuracy():
    with DATA_PATH.open("r", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    assert len(rows) >= 300
    assert set(r["category"] for r in rows) == set(CATEGORIES)

    acc = train_and_save()
    assert acc >= 0.80
    assert MODEL_PATH.is_file()


def test_categorizer_predictions_and_missing_model_fallback():
    clear_model_cache()
    # Missing model falls back cleanly to "Other"
    assert predict_category("Basmati Rice 25kg", model_path=Path("ml/does_not_exist.pkl")) == "Other"

    # Trained model predicts realistic categories
    clear_model_cache()
    assert predict_category("Shop Monthly Rent lease") == "Rent"
    assert predict_category("Facebook Ads campaign") == "Marketing"
    assert predict_category("Diesel Fuel delivery van") == "Transport"


def test_suggest_category_endpoint():
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    app = create_app()
    with TestClient(app) as client:
        sp = client.get("/signup")
        client.post(
            "/signup",
            data={"csrf_token": _csrf(sp.text), "name": "Cat User", "email": "cat@example.com", "password": "password123"},
            follow_redirects=True,
        )
        res = client.get("/items/suggest-category?q=Electricity+Bill+BSES")
        assert res.status_code == 200
        assert res.json()["category"] == "Utilities"
