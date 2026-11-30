"""Train the TF-IDF + LogisticRegression expense categorizer and save to ml/model.pkl."""

import csv
import pickle
from pathlib import Path

from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import accuracy_score
from sklearn.model_selection import train_test_split
from sklearn.pipeline import FeatureUnion, Pipeline

ML_DIR = Path(__file__).resolve().parent
DATA_PATH = ML_DIR / "expenses.csv"
MODEL_PATH = ML_DIR / "model.pkl"


def train_and_save() -> float:
    descriptions: list[str] = []
    categories: list[str] = []

    with DATA_PATH.open("r", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            desc = (row.get("description") or "").strip()
            cat = (row.get("category") or "").strip()
            if desc and cat:
                descriptions.append(desc)
                categories.append(cat)

    X_train, X_test, y_train, y_test = train_test_split(
        descriptions,
        categories,
        test_size=0.2,
        random_state=42,
        stratify=categories,
    )

    features = FeatureUnion(
        [
            ("word", TfidfVectorizer(ngram_range=(1, 2), lowercase=True, sublinear_tf=True)),
            ("char", TfidfVectorizer(analyzer="char_wb", ngram_range=(3, 5), lowercase=True, sublinear_tf=True)),
        ]
    )

    pipeline = Pipeline(
        [
            ("features", features),
            ("clf", LogisticRegression(max_iter=1000, C=5.0)),
        ]
    )
    pipeline.fit(X_train, y_train)

    preds = pipeline.predict(X_test)
    acc = accuracy_score(y_test, preds)
    print(f"Loaded {len(descriptions)} samples ({len(X_train)} train, {len(X_test)} held-out test).")
    print(f"Held-out accuracy: {acc:.2%}")

    with MODEL_PATH.open("wb") as f:
        pickle.dump(pipeline, f)
    print(f"Saved model to {MODEL_PATH}")
    return acc


if __name__ == "__main__":
    train_and_save()
