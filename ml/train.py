# train.py — baseline models + honest offline evaluation on a SMALL dataset
#
# Usage:  python train.py [--target spotify_opened|liked]
#
# Small-data discipline:
# - Stratified k-fold cross-validation (no single lucky split)
# - Always compared against a majority-class dummy baseline
# - Simple, regularised models only — no deep nets on 100 rows
# Outputs: ml/artifacts/model.joblib + metrics.json (MLflow slots in here
# in phase 2: replace the json dump with mlflow.log_metrics/log_model).

import argparse
import json
from pathlib import Path

import joblib
import numpy as np
import pandas as pd
from sklearn.compose import ColumnTransformer
from sklearn.dummy import DummyClassifier
from sklearn.ensemble import GradientBoostingClassifier
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression
from sklearn.model_selection import StratifiedKFold, cross_val_score
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import OneHotEncoder, StandardScaler

HERE = Path(__file__).parent
LABELS = {"spotify_opened": "label_spotify_opened", "liked": "label_liked"}
DROP = ["session_id", "label_mean_rating", "label_liked", "label_spotify_opened"]


def build_pipeline(model, num_cols, cat_cols):
    return Pipeline([
        ("prep", ColumnTransformer([
            ("num", Pipeline([("imp", SimpleImputer(strategy="median")),
                              ("sc", StandardScaler())]), num_cols),
            ("cat", OneHotEncoder(handle_unknown="ignore"), cat_cols),
        ])),
        ("model", model),
    ])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--target", choices=LABELS, default="spotify_opened")
    args = ap.parse_args()

    df = pd.read_parquet(HERE / "data" / "dataset.parquet")
    label_col = LABELS[args.target]
    df = df[df[label_col].notna()]
    y = df[label_col].astype(int)
    X = df.drop(columns=DROP)

    cat_cols = ["language"]
    num_cols = [c for c in X.columns if c not in cat_cols]

    n, pos = len(df), int(y.sum())
    print(f"target={args.target}  n={n}  positives={pos} ({pos/max(n,1):.0%})")
    if n < 30 or min(pos, n - pos) < 5:
        print("⚠️  Not enough data for meaningful evaluation yet — "
              "collect more sessions; results below are indicative only.")

    k = max(2, min(5, min(pos, n - pos)))  # folds bounded by minority class
    cv = StratifiedKFold(n_splits=k, shuffle=True, random_state=42)

    candidates = {
        "dummy_majority": DummyClassifier(strategy="most_frequent"),
        "logistic_l2": LogisticRegression(max_iter=2000, C=0.5),
        "gboost": GradientBoostingClassifier(random_state=42),
    }

    metrics = {"target": args.target, "n": n, "positives": pos, "cv_folds": k}
    best_name, best_auc = None, -1.0
    for name, model in candidates.items():
        pipe = build_pipeline(model, num_cols, cat_cols)
        try:
            auc = cross_val_score(pipe, X, y, cv=cv, scoring="roc_auc")
            acc = cross_val_score(pipe, X, y, cv=cv, scoring="accuracy")
        except ValueError as e:
            print(f"{name}: skipped ({e})")
            continue
        metrics[name] = {"roc_auc_mean": round(float(np.mean(auc)), 3),
                         "roc_auc_std": round(float(np.std(auc)), 3),
                         "accuracy_mean": round(float(np.mean(acc)), 3)}
        print(f"{name:16s} AUC {np.mean(auc):.3f} ±{np.std(auc):.3f} | "
              f"acc {np.mean(acc):.3f}")
        if name != "dummy_majority" and np.mean(auc) > best_auc:
            best_name, best_auc = name, float(np.mean(auc))

    out = HERE / "artifacts"
    out.mkdir(exist_ok=True)
    if best_name:
        final = build_pipeline(candidates[best_name], num_cols, cat_cols).fit(X, y)
        joblib.dump(final, out / "model.joblib")
        metrics["selected_model"] = best_name
        print(f"saved {best_name} → ml/artifacts/model.joblib")
    (out / "metrics.json").write_text(json.dumps(metrics, indent=2))
    print("metrics → ml/artifacts/metrics.json")


if __name__ == "__main__":
    main()
