"""One-time (and then daily) clip scan for the reel bot.

For every clip in the Drive clips folder that isn't indexed yet:
  1. download it, split it into its real shots, score each shot's quality (scan.py)
  2. show Gemini a frame of each good shot -> theme (mafia / old money / classy) and category
     (men, cars, houses, jets, details), and whether it looks blurry/low quality or has text/logos on it
  3. save everything in clips_index.json, then delete the video

It stops after TIME_BUDGET minutes and carries on next run, so 549 clips are done over a few runs.
At the end it draws review sheets in review/ so you can check what was kept and how it was tagged.
"""
import base64
import io
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path

import cv2
from PIL import Image, ImageDraw, ImageFont

from common import HERE, gemini_text
from drive import Blocked, download, list_folder
from scan import keep, scan

CLIPS_FOLDER = os.environ.get("CLIPS_FOLDER_ID") or "1ZGHlH8fLWC8l_R77BWpODhHZmGvf107e"
INDEX = HERE / "clips_index.json"
REVIEW = HERE / "review"
TIME_BUDGET = float(os.environ.get("TIME_BUDGET_MIN") or 45) * 60
BATCH = 16                                   # shots per Gemini request
TAG_VERSION = 2                              # raise this to make every clip get tagged again with the newest rules
THEMES = ["mafia", "old money", "classy"]
CATS = ["men", "cars", "houses", "jets", "details"]
VIDEO_TYPES = ("video/",)

TAG_PROMPT = f"""You are sorting short video shots for an old-money / luxury Facebook page.
For each numbered image, decide:
- "themes": one or more of {THEMES}
    mafia = masculine power: convoys and black cars/SUVs, men smoking cigars, black suits, serious groups of men,
            bodyguards, smoky lounges, money, watches (day or night)
    old money = daylight wealth: mansions, estates, castles, yachts, jets, helicopters, supercars, Riviera views
    classy = elegance and people: women in gowns, couples, linen/white suits, tea, fine dining, libraries, horses, tennis, pools
- "cat": exactly one of {CATS}
    men = people are the main subject (men or women); cars = a car is the main subject; houses = buildings,
    rooms, interiors, gardens, landscapes; jets = private jets, helicopters, yachts, boats; details = close-ups
    (watch, hands, drinks, food, cigars, money, keys)
- "ok": false if the frame is blurry, pixelated, very dark/black, a logo/end card, or has big text/subtitles/watermark on it; else true
Answer ONLY with a JSON list, one object per image in order, like:
[{{"i": 0, "themes": ["old money"], "cat": "houses", "ok": true}}]"""


def load_index():
    return json.loads(INDEX.read_text()) if INDEX.exists() else {}


def save_index(idx):
    INDEX.write_text(json.dumps(idx, separators=(",", ":")))


def thumb(path, t, w=256):
    cap = cv2.VideoCapture(str(path))
    cap.set(cv2.CAP_PROP_POS_MSEC, t * 1000)
    ok, f = cap.read()
    cap.release()
    if not ok:
        return None
    h = int(f.shape[0] * w / f.shape[1])
    f = cv2.resize(f, (w, h), interpolation=cv2.INTER_AREA)
    return cv2.imencode(".jpg", f, [cv2.IMWRITE_JPEG_QUALITY, 80])[1].tobytes()


def tag_batch(jpgs):
    parts = [("image/jpeg", base64.b64encode(j).decode()) for j in jpgs]
    prompt = TAG_PROMPT + f"\nThere are {len(jpgs)} images, numbered 0 to {len(jpgs) - 1}."
    for attempt in range(3):
        text = gemini_text(prompt, parts)
        m = re.search(r"\[.*\]", text or "", re.S)
        if m:
            try:
                items = json.loads(m.group(0))
                if len(items) == len(jpgs):
                    return items
            except ValueError:
                pass
        print(f"Gemini tagging gave no usable answer (try {attempt + 1}/3)")
        time.sleep(20)
    return None


def process(f, tmp):
    path = download(f["id"], Path(tmp) / "clip.mp4")
    shots = scan(str(path))
    for s in shots:
        s.pop("file", None)
        s["keep"] = keep(s)
    good = [s for s in shots if s["keep"]]
    for s in [s for s in shots if not s["keep"]][:2]:          # a few quality-filter rejects for the review sheet
        j = thumb(path, (s["start"] + s["end"]) / 2)
        if j:
            add_to_sheet("rejected", j, "blur/dark")
    for i in range(0, len(good), BATCH):
        chunk = good[i:i + BATCH]
        jpgs = [thumb(path, (s["start"] + s["end"]) / 2) for s in chunk]
        if any(j is None for j in jpgs):
            continue
        tags = tag_batch(jpgs)
        if tags is None:
            return None                      # Gemini is down: leave this clip for the next run
        for s, t in zip(chunk, tags):
            th = [x for x in t.get("themes", []) if x in THEMES]
            s["themes"] = th or ["old money"]
            s["cat"] = t.get("cat") if t.get("cat") in CATS else "houses"
            s["ok"] = bool(t.get("ok", True))
        for s, j in zip(chunk, jpgs):
            if s["ok"]:
                add_to_sheet(s["themes"][0], j, s["cat"])
            else:
                add_to_sheet("rejected", j, "AI: bad")
        time.sleep(4)                        # stay under Gemini's free per-minute limit
    path.unlink(missing_ok=True)
    return {"name": f["name"], "folder": f.get("folder", ""), "shots": shots, "tag_v": TAG_VERSION}


SHEET_COLS, TILE_W, TILE_H, SHEET_MAX = 10, 128, 228, 80


def add_to_sheet(name, jpg, label=""):
    """Add one small picture to review/<name>.jpg (up to 80 per sheet) so you can check the sorting by eye."""
    REVIEW.mkdir(exist_ok=True)
    path = REVIEW / f"{name.replace(' ', '_')}.jpg"
    count_file = REVIEW / "counts.json"
    counts = json.loads(count_file.read_text()) if count_file.exists() else {}
    k = counts.get(name, 0)
    if k >= SHEET_MAX:
        return
    rows = SHEET_MAX // SHEET_COLS
    sheet = Image.open(path).convert("RGB") if path.exists() else \
        Image.new("RGB", (SHEET_COLS * TILE_W, rows * (TILE_H + 14)), "black")
    im = Image.open(io.BytesIO(jpg)).convert("RGB").resize((TILE_W - 4, TILE_H - 4))
    x, y = (k % SHEET_COLS) * TILE_W, (k // SHEET_COLS) * (TILE_H + 14)
    sheet.paste(im, (x + 2, y + 2))
    ImageDraw.Draw(sheet).text((x + 3, y + TILE_H), label, fill="white", font=ImageFont.load_default())
    sheet.save(path, quality=80)
    counts[name] = k + 1
    count_file.write_text(json.dumps(counts))


def main():
    t0 = time.time()
    idx = load_index()
    files = [f for f in list_folder(CLIPS_FOLDER) if f["mimeType"].startswith(VIDEO_TYPES)]
    # clips whose download failed are tried again on every run until they work (they are never given up on)
    todo = [f for f in files if f["id"] not in idx or idx[f["id"]].get("error")]
    todo.sort(key=lambda f: 1 if idx.get(f["id"], {}).get("error") else 0)      # new clips first, then retries
    print(f"{len(files)} clips in Drive, {len(todo)} still to scan")
    gone = set(idx) - {f["id"] for f in files}
    for g in gone:                           # clips deleted from Drive are forgotten
        idx.pop(g)
    done = 0
    with tempfile.TemporaryDirectory() as tmp:
        for f in todo:
            if time.time() - t0 > TIME_BUDGET:
                print("Time budget used - the rest will be scanned next run")
                break
            try:
                rec = process(f, tmp)
            except Blocked as e:
                print(f"{e} - stopping this run, the rest is tried next run")
                break
            except Exception as e:
                print(f"Skipping {f['name']} for now: {e}")
                tries = idx.get(f["id"], {}).get("tries", 0) + 1
                idx[f["id"]] = {"name": f["name"], "folder": f.get("folder", ""), "shots": [],
                                "error": str(e)[:300], "tries": tries}
                continue
            if rec is None:
                print("Gemini unavailable - stopping for now")
                break
            idx[f["id"]] = rec
            done += 1
            if done % 10 == 0:
                save_index(idx)
                print(f"{done} clips scanned this run")
    # second look: shots the older, stricter filter threw away, and clips tagged with older rules (re-tag)
    with tempfile.TemporaryDirectory() as tmp:
        for fid, rec in idx.items():
            if time.time() - t0 > TIME_BUDGET:
                break
            stale = rec.get("tag_v", 1) < TAG_VERSION
            redo = [s for s in rec.get("shots", []) if keep(dict(s)) and (stale or "themes" not in s)]
            if not redo:
                if stale:
                    rec["tag_v"] = TAG_VERSION
                continue
            try:
                path = download(fid, Path(tmp) / "clip.mp4")
            except Blocked as e:
                print(f"{e} - stopping the re-check for this run")
                break
            except Exception as e:
                print(f"Re-check of {rec.get('name')} failed: {e}")
                continue
            for i in range(0, len(redo), BATCH):
                chunk = redo[i:i + BATCH]
                jpgs = [thumb(path, (s["start"] + s["end"]) / 2) for s in chunk]
                if any(j is None for j in jpgs):
                    continue
                tags = tag_batch(jpgs)
                if tags is None:
                    break
                for s, t, j in zip(chunk, tags, jpgs):
                    s["keep"] = True
                    s["themes"] = [x for x in t.get("themes", []) if x in THEMES] or ["old money"]
                    s["cat"] = t.get("cat") if t.get("cat") in CATS else "houses"
                    s["ok"] = bool(t.get("ok", True))
                time.sleep(4)
            else:
                rec["tag_v"] = TAG_VERSION        # every batch went through: this clip is up to date
            path.unlink(missing_ok=True)
            print(f"Re-checked {len(redo)} shots of {rec.get('name')}")
            rechecked = locals().get("rechecked", 0) + 1
            if rechecked % 10 == 0:
                save_index(idx)
    save_index(idx)
    shots = [s for r in idx.values() for s in r.get("shots", [])]
    usable = [s for s in shots if s.get("keep") and s.get("ok", True) and "themes" in s]
    print(f"Index: {len(idx)} clips, {len(shots)} shots, {len(usable)} usable")
    for t in THEMES:
        sub = [s for s in usable if t in s["themes"]]
        cats = {c: sum(s["cat"] == c for s in sub) for c in CATS}
        print(f"  {t}: {len(sub)} shots {cats}")


if __name__ == "__main__":
    main()
