"""Split each clip into its real shots and score each shot's quality.

Usage: python scan.py <clip> [<clip> ...]  -> prints JSON list of shots
"""
import json, sys
import cv2
import numpy as np
from scenedetect import detect, ContentDetector, AdaptiveDetector

EDGE = 0.06          # seconds kept away from each cut
MIN_SHOT = 0.25      # shorter shots are ignored


def shots_in(path):
    cap = cv2.VideoCapture(path)
    fps = cap.get(cv2.CAP_PROP_FPS) or 30
    n = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    cap.release()
    dur = n / fps
    scenes = detect(path, AdaptiveDetector(adaptive_threshold=2.5, min_scene_len=4))
    cuts = [(s.seconds, e.seconds) for s, e in scenes] or [(0.0, dur)]
    out = []
    for s, e in cuts:
        s2, e2 = s + EDGE, e - EDGE
        if e2 - s2 >= MIN_SHOT:
            out.append((round(s2, 3), round(e2, 3)))
    return out


def frame_at(cap, t):
    cap.set(cv2.CAP_PROP_POS_MSEC, t * 1000)
    ok, f = cap.read()
    return f if ok else None


def quality(cap, s, e):
    """Sharpness on the steadiest of 3 frames, normalised to 720 px wide."""
    scores, bright = [], []
    for k in (0.25, 0.5, 0.75):
        f = frame_at(cap, s + (e - s) * k)
        if f is None:
            continue
        h, w = f.shape[:2]
        f = cv2.resize(f, (720, int(720 * h / w)), interpolation=cv2.INTER_AREA)
        g = cv2.cvtColor(f, cv2.COLOR_BGR2GRAY)
        g = g[int(g.shape[0] * .15):int(g.shape[0] * .85)]   # ignore borders/text bands
        scores.append(cv2.Laplacian(g, cv2.CV_64F).var())
        bright.append(float(g.mean()))
    if not scores:
        return 0.0, 0.0
    return float(max(scores)), float(np.mean(bright))


def scan(path):
    cap = cv2.VideoCapture(path)
    h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    res = []
    for s, e in shots_in(path):
        sharp, bright = quality(cap, s, e)
        res.append({"file": path, "start": s, "end": e, "len": round(e - s, 3),
                    "height": h, "sharp": round(sharp, 1), "bright": round(bright, 1)})
    cap.release()
    return res


def keep(shot):
    """Dark shots are judged against a lower bar, so night footage survives."""
    if shot["height"] < 700 or shot["bright"] < 12:   # low-res, or black/fade frames
        return False
    bar = 35 if shot["bright"] < 60 else 60       # loosened after the first review: 110 threw away good 720p shots
    return shot["sharp"] >= bar


if __name__ == "__main__":
    allshots = []
    for p in sys.argv[1:]:
        allshots += scan(p)
    for s in allshots:
        s["keep"] = keep(s)
    json.dump(allshots, sys.stdout, indent=1)
