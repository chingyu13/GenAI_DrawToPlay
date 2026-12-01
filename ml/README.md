# DrawToPlay ML — MLOps capstone extension

Turns the live app's session data into a supervised ML pipeline:
**can we predict whether a user will like the recommended song, from their
drawing and behaviour alone?**

Labels come for free from the product: star ratings (`song_ratings`) and
click-through (`spotify_opened`).

## Phase 1 (this folder) — feature pipeline → dataset → offline eval

```
RDS sessions table
      ↓  build_dataset.py   (filters dev test rows, extracts features)
ml/data/dataset.parquet
      ↓  train.py           (CV baselines vs dummy, honest small-n eval)
ml/artifacts/model.joblib + metrics.json
```

Run:

```bash
cd ml
pip install -r requirements.txt
python build_dataset.py          # pulls from RDS via ../backend/.env
python train.py --target spotify_opened
python train.py --target liked   # needs enough rated sessions
```

### Feature groups (see features.py)

| Group | Examples | Rationale |
|---|---|---|
| Colour | bg hue / saturation / lightness, manual-pick flag | Wilms & Oberfeld 2018: saturation→arousal, lightness→valence |
| Stroke geometry | count, path length, bbox coverage, centroid offset, aspect | size/placement psychology (Weng 2024, Ma 2025) |
| Telemetry | colorLockTime, undoRatio, idleGaps, coverage… | behaviour→personality signals (Hedge 2020) |
| Context | device, language, drawing/chat duration, chat count | engagement proxies |

**Leakage rule:** nothing generated after the song reveal is a feature
(`user_like_likelihood`, ai_keywords etc. are excluded).

## Phase 2 — orchestration & tracking (roadmap)

- **Airflow DAG** (daily): `extract → validate → build_features → train → evaluate → register`.
  Each step already exists as a callable script; the DAG is thin.
- **MLflow**: swap the `metrics.json` dump in train.py for
  `mlflow.log_metrics` / `mlflow.sklearn.log_model`; registry gates
  promotion on beating the dummy baseline by a margin.
- **Feature/data storage**: write Parquet to the existing
  `drawtoplay-sessions` S3 bucket (already provisioned, unused).
- **Data quality**: Great Expectations / pandera checks between extract
  and features (nulls, ranges, test-row filter applied).
- **Serving loop**: model reranks Spotify candidate tracks in
  `/song-result`; log model-vs-GPT pick and compare CTR (A/B story).
- **Monitoring**: feature drift report (evidently) on each DAG run.

## Known data-collection gaps (frontend TODOs to improve features later)

- Stroke points have no timestamps → add per-point `t` to unlock speed /
  acceleration / hesitation features (one-line change in app.js).
- Only ~one row per drawing: consider logging tool-switch events.
