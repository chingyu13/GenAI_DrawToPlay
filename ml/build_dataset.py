# build_dataset.py — RDS sessions table → training dataset (Parquet + CSV)
#
# Usage:  python build_dataset.py [--include-test-rows]
# Reads DB credentials from ../backend/.env (same as the backend).
# This is the script an Airflow DAG will call in phase 2.

import argparse
import os
from pathlib import Path

import pandas as pd
import psycopg2
import psycopg2.extras
from dotenv import load_dotenv

from features import extract_features

HERE = Path(__file__).parent
load_dotenv(HERE.parent / "backend" / ".env")

# Developer test rows use this timezone by convention (see project-details.md)
TEST_TIMEZONE = "Australia/Sydney"


def fetch_sessions(include_test_rows: bool) -> list[dict]:
    conn = psycopg2.connect(
        host=os.getenv("DB_HOST"), port=os.getenv("DB_PORT"),
        dbname=os.getenv("DB_NAME"), user=os.getenv("DB_USER"),
        password=os.getenv("DB_PASSWORD"),
    )
    with conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        q = "SELECT * FROM sessions"
        if not include_test_rows:
            q += " WHERE user_timezone IS DISTINCT FROM %(tz)s"
        cur.execute(q, {"tz": TEST_TIMEZONE})
        rows = [dict(r) for r in cur.fetchall()]
    conn.close()
    return rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--include-test-rows", action="store_true",
                    help="keep developer test sessions (excluded by default)")
    args = ap.parse_args()

    rows = fetch_sessions(args.include_test_rows)
    print(f"fetched {len(rows)} sessions"
          f" ({'incl.' if args.include_test_rows else 'excl.'} test rows)")

    df = pd.DataFrame([extract_features(r) for r in rows])

    out_dir = HERE / "data"
    out_dir.mkdir(exist_ok=True)
    df.to_parquet(out_dir / "dataset.parquet", index=False)
    df.to_csv(out_dir / "dataset.csv", index=False)

    n_rated = df["label_mean_rating"].notna().sum() if len(df) else 0
    print(f"wrote {len(df)} rows → ml/data/dataset.parquet|csv")
    print(f"labels: {n_rated} rated sessions, "
          f"{int(df['label_spotify_opened'].sum()) if len(df) else 0} opened Spotify")


if __name__ == "__main__":
    main()
