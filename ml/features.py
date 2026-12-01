# features.py — pure functions: one DB session row → one flat feature dict
#
# Design rules:
# - Pure functions, no I/O: unit-testable, reusable from Airflow later.
# - Every feature is derived ONLY from data available BEFORE the song reveal
#   (drawing + telemetry + session context). `user_like_likelihood` and
#   anything AI-generated after the reveal is EXCLUDED to avoid label leakage.
# - Stroke coordinates are in the frontend's reference space; we normalise
#   by canvas_width/height so features are resolution-independent.

import json
import math
import re


# ── Background colour → HSL components ──────────────────────────────
# bg_color is either "hsl(H, S%, L%)" (auto hue) or "#rrggbb" (manual pick)

def parse_bg_color(bg: str):
    """Return (hue 0-360, saturation 0-100, lightness 0-100) or Nones."""
    if not bg:
        return None, None, None
    m = re.match(r"hsl\(\s*([\d.]+)\s*,\s*([\d.]+)%\s*,\s*([\d.]+)%\s*\)", bg)
    if m:
        return float(m.group(1)), float(m.group(2)), float(m.group(3))
    m = re.match(r"#([0-9a-fA-F]{6})", bg)
    if m:
        r, g, b = (int(m.group(1)[i:i+2], 16) / 255 for i in (0, 2, 4))
        mx, mn = max(r, g, b), min(r, g, b)
        l = (mx + mn) / 2
        if mx == mn:
            return 0.0, 0.0, l * 100
        d = mx - mn
        s = d / (1 - abs(2 * l - 1))
        if mx == r:
            h = ((g - b) / d) % 6
        elif mx == g:
            h = (b - r) / d + 2
        else:
            h = (r - g) / d + 4
        return h * 60, s * 100, l * 100
    return None, None, None


# ── Stroke-level features ────────────────────────────────────────────

def _path_length(points):
    return sum(
        math.hypot(points[i + 1]["x"] - points[i]["x"],
                   points[i + 1]["y"] - points[i]["y"])
        for i in range(len(points) - 1)
    )


def stroke_features(strokes, canvas_w, canvas_h):
    """Aggregate geometry features from the strokes JSONB array."""
    out = {
        "stroke_count": 0, "pen_stroke_count": 0, "eraser_stroke_count": 0,
        "total_points": 0, "total_path_len_norm": 0.0,
        "mean_stroke_len_norm": None, "mean_points_per_stroke": None,
        "bbox_area_frac": None, "centroid_dx": None, "centroid_dy": None,
        "aspect_ratio": None,
    }
    if not strokes or not canvas_w or not canvas_h:
        return out
    if isinstance(strokes, str):
        strokes = json.loads(strokes)

    diag = math.hypot(canvas_w, canvas_h)
    xs, ys, lengths = [], [], []
    for s in strokes:
        pts = s.get("points") or []
        out["stroke_count"] += 1
        if s.get("type") == "eraser":
            out["eraser_stroke_count"] += 1
        else:
            out["pen_stroke_count"] += 1
        out["total_points"] += len(pts)
        lengths.append(_path_length(pts) if len(pts) > 1 else 0.0)
        xs.extend(p["x"] for p in pts)
        ys.extend(p["y"] for p in pts)

    if not xs:
        return out
    total_len = sum(lengths)
    out["total_path_len_norm"] = total_len / diag
    out["mean_stroke_len_norm"] = (total_len / len(lengths)) / diag
    out["mean_points_per_stroke"] = out["total_points"] / out["stroke_count"]
    w, h = max(xs) - min(xs), max(ys) - min(ys)
    out["bbox_area_frac"] = (w * h) / (canvas_w * canvas_h)
    out["aspect_ratio"] = (w / h) if h > 0 else None
    # centroid offset from canvas centre, normalised to [-0.5, 0.5]
    out["centroid_dx"] = (sum(xs) / len(xs)) / canvas_w - 0.5
    out["centroid_dy"] = (sum(ys) / len(ys)) / canvas_h - 0.5
    return out


# ── Full row → features + labels ─────────────────────────────────────

TELEMETRY_FIELDS = [
    "colorLockTime", "colorAdjustments", "penSizeChanges", "drawDurationSec",
    "drawingCoverage", "idleGaps", "sessionOpenCount", "undoRatio", "eraserRatio",
]


def extract_features(row: dict) -> dict:
    """row: dict of a sessions-table record (JSONB already dict or str)."""
    tele = row.get("telemetry") or {}
    if isinstance(tele, str):
        tele = json.loads(tele)

    hue, sat, light = parse_bg_color(row.get("bg_color"))

    f = {
        "session_id": row.get("frontend_session_id"),
        # context
        "device_mobile": 1 if row.get("device_type") == "mobile" else 0,
        "language": row.get("language") or "en",
        "drawing_duration_sec": row.get("drawing_duration_sec"),
        "conversation_duration_sec": row.get("conversation_duration_sec"),
        "chat_count": row.get("chat_count"),
        # colour psychology (Wilms & Oberfeld: sat→arousal, light→valence)
        "bg_hue": hue, "bg_saturation": sat, "bg_lightness": light,
        "bg_manual_pick": 1 if str(row.get("bg_color", "")).startswith("#") else 0,
    }
    for k in TELEMETRY_FIELDS:
        f[f"t_{k}"] = tele.get(k)
    f.update(stroke_features(row.get("strokes"),
                             row.get("canvas_width"), row.get("canvas_height")))

    # ── labels (never use as features) ──
    ratings = row.get("song_ratings") or []
    if isinstance(ratings, str):
        ratings = json.loads(ratings)
    scores = [r["score"] for r in ratings if isinstance(r, dict) and "score" in r]
    f["label_mean_rating"] = sum(scores) / len(scores) if scores else None
    f["label_liked"] = (1 if f["label_mean_rating"] >= 4 else 0) if scores else None
    f["label_spotify_opened"] = 1 if row.get("spotify_opened") else 0
    return f
