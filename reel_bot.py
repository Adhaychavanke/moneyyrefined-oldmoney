"""MoneyyRefined reel bot: beat-cut old-money reels from your Drive clips and music.

At each reel time:
  1. pick the next theme (mafia -> old money -> classy -> ...)
  2. pick a track from music/<theme> in Drive (newest first, every track used equally, tracks older
     than 2 months are retired unless that folder has nothing newer)
  3. find the beats, pick one good shot per beat from clips_index.json (theme matches, categories
     balanced, max 2 pieces per clip, and an order of shots never used before)
  4. download just those clips, cut, add the text line, post as a Reel

Separate from the photo bot: a problem here never stops the photos, and the other way round.
Modes (env MODE): normal (default) | test (3 sample reels into reel_test/, nothing posted) | now (post one now)
"""
import json
import os
import random
import re
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from common import HERE, Dedup, ai_text, due_slot, post_reel
from drive import download, list_folder, subfolders
from make_reel import beat_pieces, pick_shots, render

REEL_SLOTS = ["00:07", "01:37", "02:37", "04:37", "06:37", "07:37", "09:37", "18:37", "19:37", "22:37"]
MUSIC_FOLDER = os.environ.get("MUSIC_FOLDER_ID") or "1eAU1bSGyVgAehLhCDpsUduzSAn2l4c8G"
THEMES = ["mafia", "old money", "classy"]
TRACK_LIFE_DAYS = 60
MAX_LEN = 15.0                         # longest reel, seconds (shorter tracks give shorter reels)
INDEX = HERE / "clips_index.json"
STATE = HERE / "reel_state.json"
USED = HERE / "reel_used.txt"          # every shot order ever posted (never repeat)
LINES = HERE / "reel_lines.json"       # waiting text lines per theme
LINES_HISTORY = HERE / "reel_lines_history.txt"
STYLE = HERE / "reel_style.txt"
CAPTION = HERE / "reel_caption.txt"
TEST_DIR = HERE / "reel_test"
LINES_BELOW = 6


def load_json(p, default):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


# ---------- text lines ----------
def parse_lines(text):
    out = []
    for raw in (text or "").splitlines():
        l = re.sub(r'^[\s\-\*\d\.\)"“]+|["”\s]+$', "", raw).strip()
        parts = [p.strip() for p in l.split("||") if p.strip()]
        if not parts or len(parts) > 2 or "#" in l:
            continue
        if all(1 <= len(p.split()) <= 10 for p in parts):
            out.append(parts)
    return out


def next_line(theme, lines, dedup):
    pool = lines.setdefault(theme, [])
    if len(pool) < LINES_BELOW:
        recent = "\n".join(f"- {x}" for x in dedup.seen[-60:])
        prompt = (f"{STYLE.read_text(encoding='utf-8')}\n\nWrite 15 NEW lines for the THEME {theme}. "
                  f"One per line, nothing else. Do not repeat or reword these:\n{recent}")
        for parts in ai_text(prompt, parse_lines):
            key = " / ".join(parts)
            if not dedup.is_repeat(key):
                dedup.add(key); pool.append(parts)
    if not pool:
        return None
    return pool.pop(0)


# ---------- music ----------
def pick_track(theme, state):
    folders = subfolders(MUSIC_FOLDER)
    fid = folders.get(theme)
    if not fid:
        raise RuntimeError(f"No '{theme}' folder inside music")
    tracks = [f for f in list_folder(fid, recursive=False)
              if f["mimeType"].startswith("audio/") or f["name"].lower().endswith((".mp3", ".m4a", ".wav", ".aac"))]
    if not tracks:
        raise RuntimeError(f"music/{theme} has no audio files")
    now = datetime.now(timezone.utc)
    fresh = [t for t in tracks if now - datetime.fromisoformat(t["createdTime"].replace("Z", "+00:00"))
             <= timedelta(days=TRACK_LIFE_DAYS) or t["id"] in state.get("keep_tracks", [])]
    pool = fresh or tracks
    counts = state.setdefault("track_uses", {})
    ts = lambda t: datetime.fromisoformat(t["createdTime"].replace("Z", "+00:00")).timestamp()
    pool.sort(key=lambda t: (counts.get(t["id"], 0), -ts(t)))      # least used first, then newest
    pick = pool[0]
    counts[pick["id"]] = counts.get(pick["id"], 0) + 1
    return pick


# ---------- shots ----------
BORROW = {"classy": "old money", "mafia": None, "old money": None}   # classy is the smallest group
MIN_POOL = 150


def theme_shots(theme):
    idx = load_json(INDEX, {})
    out, extra = [], []
    for fid, rec in idx.items():
        for s in rec.get("shots", []):
            if not (s.get("keep") and s.get("ok", True)):
                continue
            th = s.get("themes", [])
            if theme in th:
                out.append(dict(s, file=fid))
            elif BORROW.get(theme) in th and s.get("cat") in ("men", "houses", "details"):
                extra.append(dict(s, file=fid))          # calm, elegant old-money shots suit classy reels too
    if len(out) < MIN_POOL:
        out += extra
    return out


def build_reel(theme, state, used, lines, dedup, out_path, rng):
    shots = theme_shots(theme)
    if len(shots) < 25:
        raise RuntimeError(f"Only {len(shots)} usable '{theme}' shots - run the clip scan first")
    track = pick_track(theme, state)
    print(f"Theme {theme}: track {track['name']}, {len(shots)} shots to choose from")
    tmp = Path(tempfile.mkdtemp())
    audio = download(track["id"], tmp / ("track" + Path(track["name"]).suffix.lower()))
    pieces, dur = beat_pieces(str(audio), MAX_LEN)
    chosen, key = pick_shots(shots, pieces, rng, used)
    paths = {}
    for fid in {s["file"] for s, _, _ in chosen}:
        paths[fid] = str(download(fid, tmp / f"{fid}.mp4"))
    text = next_line(theme, lines, dedup) or ["Rich Class"]
    total = render(chosen, str(audio), text, str(out_path), paths)
    cats = {}
    for s, _, _ in chosen:
        cats[s.get("cat")] = cats.get(s.get("cat"), 0) + 1
    print(f"Made {total:.1f}s reel, {len(chosen)} cuts {cats}, text: {' / '.join(text)}")
    return text, key


def caption(text):
    tpl = CAPTION.read_text(encoding="utf-8").strip() if CAPTION.exists() else "{text}"
    return tpl.replace("{text}", " ".join(text)).strip()


def main():
    mode = (os.environ.get("MODE") or "normal").strip().lower()
    now = datetime.now(timezone.utc)
    state = load_json(STATE, {})
    used = set(USED.read_text().split()) if USED.exists() else set()
    lines = load_json(LINES, {})
    hist = LINES_HISTORY.read_text(encoding="utf-8").splitlines() if LINES_HISTORY.exists() else []
    dedup = Dedup(hist + [" / ".join(p) for v in lines.values() for p in v])
    rng = random.Random()

    def save():
        STATE.write_text(json.dumps(state, indent=1))
        USED.write_text("\n".join(sorted(used)) + "\n")
        LINES.write_text(json.dumps(lines, indent=1, ensure_ascii=False))
        LINES_HISTORY.write_text("\n".join(hist) + "\n", encoding="utf-8")

    if mode == "test":
        TEST_DIR.mkdir(exist_ok=True)
        for old in TEST_DIR.glob("*"):
            old.unlink()
        for theme in THEMES:
            try:
                text, _ = build_reel(theme, state, used, lines, dedup, TEST_DIR / f"{theme.replace(' ', '_')}.mp4", rng)
                (TEST_DIR / f"{theme.replace(' ', '_')}.txt").write_text(" / ".join(text))
            except Exception as e:
                print(f"Test reel for {theme} failed: {e}")
        state.pop("track_uses", None)            # tests don't count towards track rotation
        save()
        print("Test reels saved in reel_test/ - nothing was posted")
        return

    live = HERE / "reels_live.txt"
    if mode == "normal" and not (live.exists() and live.read_text().strip().lower() == "yes"):
        print("Reels are not switched on yet: create reels_live.txt containing yes to start posting")
        return
    slot = due_slot(now, REEL_SLOTS)
    if mode != "now":
        if not slot:
            print("No reel slot due now")
            return
        if state.get("last_slot") == slot.isoformat():
            print("This slot was already posted")
            return
    theme = THEMES[state.get("theme_i", 0) % len(THEMES)]
    out = HERE / "reel.mp4"
    try:
        text, key = build_reel(theme, state, used, lines, dedup, out, rng)
    except Exception as e:
        save()
        print(f"Could not make a reel: {e}")
        sys.exit(1)
    post_reel(out, caption(text))
    hist.append(" / ".join(text))
    state["theme_i"] = state.get("theme_i", 0) + 1
    if slot:
        state["last_slot"] = slot.isoformat()
    save()
    print(f"Posted a {theme} reel")


if __name__ == "__main__":
    main()
