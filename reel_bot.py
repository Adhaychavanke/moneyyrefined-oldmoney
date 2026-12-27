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

from common import HERE, due_slot, post_reel, post_reel_instagram
from drive import download, list_folder, subfolders
from make_reel import beat_pieces, pick_shots, render

# Which Page this run is for: "" = MoneyyRefined, "2" = the second old-money Page. Each Page keeps its own
# schedule position, theme rotation and on/off switch, but BOTH share reel_used.txt, so a shot order
# posted on one Page can never be posted on the other.
PAGE = (os.environ.get("PAGE") or "").strip()
SUFFIX = f"_{PAGE}" if PAGE else ""
REEL_SLOTS = [t.strip() for t in os.environ.get("REEL_SLOTS", "").split(",") if t.strip()] or \
    ["00:07", "01:37", "02:37", "04:37", "06:37", "07:37", "09:37", "18:37", "19:37", "22:37"]
MUSIC_FOLDER = os.environ.get("MUSIC_FOLDER_ID") or "1eAU1bSGyVgAehLhCDpsUduzSAn2l4c8G"
THEMES = ["mafia", "old money", "classy"]
TRACK_LIFE_DAYS = 60
MAX_LEN = 15.0                         # longest reel, seconds (shorter tracks give shorter reels)
INDEX = HERE / "clips_index.json"
STATE = HERE / f"reel_state{SUFFIX}.json"
USED = HERE / "reel_used.txt"          # every shot order ever posted (never repeat)
LINES_FILE = HERE / "reel_lines.txt"   # the text lines you choose, per theme
CAPTION = HERE / "reel_caption.txt"
TEST_DIR = HERE / f"reel_test{SUFFIX}"


def load_json(p, default):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


# ---------- text lines (from reel_lines.txt, repeats are fine) ----------
def read_lines():
    out, theme = {}, None
    for raw in LINES_FILE.read_text(encoding="utf-8").splitlines():
        l = raw.strip()
        if not l or l.startswith("#"):
            continue
        if l.startswith("[") and l.endswith("]"):
            theme = l[1:-1].strip().lower(); out.setdefault(theme, []); continue
        if theme:
            out[theme].append([p.strip() for p in l.split("||") if p.strip()][:2])
    return out


def next_line(theme, state, rng):
    pool = read_lines().get(theme) or [["Rich Class"]]
    last = state.setdefault("last_line", {}).get(theme)
    choices = [p for p in pool if " / ".join(p) != last] or pool
    pick = rng.choice(choices)
    state["last_line"][theme] = " / ".join(pick)
    return pick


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
CATS = ["men", "cars", "houses", "jets", "details"]
MIN_PER_CAT = 12          # if a theme has fewer shots than this in a category, it borrows that category


PREFER_FOLDER = "nstopwealth"   # clips from this Drive folder are picked 3x as often (better quality)
PREFER_WEIGHT = 3


def borrowable(theme, s):
    """Shots from other themes that still fit this theme's mood."""
    th = s.get("themes", [])
    if theme == "mafia":                    # masculine and powerful: cars/convoys, close-ups (cigars, watches)
        if s.get("cat") in ("cars", "details"):
            return True
        return s.get("cat") == "houses" and s.get("bright", 255) < 90   # only dim interiors / night places,
                                                                        # not sunny terraces or ski slopes
    if theme == "classy":                   # calm, elegant old-money shots fit classy
        return "old money" in th
    if theme == "old money":
        return "classy" in th
    return False


def theme_shots(theme):
    """Shots for this theme. Categories the theme is short of are filled from other themes,
    so every reel can be spread across men / cars / houses / jets / details."""
    idx = load_json(INDEX, {})
    own = {c: [] for c in CATS}
    other = {c: [] for c in CATS}
    only = (os.environ.get("CLIP_FOLDER") or "").strip().lower()      # e.g. Page 2 uses only "nstopwealth"
    for fid, rec in idx.items():
        if only and not rec.get("folder", "").lower().startswith(only):
            continue
        for s in rec.get("shots", []):
            if not (s.get("keep") and s.get("ok", True)) or s.get("cat") not in CATS:
                continue
            w = PREFER_WEIGHT if rec.get("folder", "").lower().startswith(PREFER_FOLDER) else 1
            if theme in s.get("themes", []):
                own[s["cat"]].append(dict(s, file=fid, w=w))
            elif borrowable(theme, s):
                other[s["cat"]].append(dict(s, file=fid, w=w))
    out = []
    for c in CATS:
        out += own[c]
        if len(own[c]) < MIN_PER_CAT:
            out += sorted(other[c], key=lambda x: -x["w"])[:max(0, 40 - len(own[c]))]
    return out


def build_reel(theme, state, used, out_path, rng):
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
    text = next_line(theme, state, rng)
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
    rng = random.Random()

    def save():
        STATE.write_text(json.dumps(state, indent=1))
        USED.write_text("\n".join(sorted(used)) + "\n")

    if mode == "test":
        TEST_DIR.mkdir(exist_ok=True)
        for old in TEST_DIR.glob("*"):
            old.unlink()
        for theme in THEMES:
            try:
                text, _ = build_reel(theme, state, used, TEST_DIR / f"{theme.replace(' ', '_')}.mp4", rng)
                (TEST_DIR / f"{theme.replace(' ', '_')}.txt").write_text(" / ".join(text))
            except Exception as e:
                print(f"Test reel for {theme} failed: {e}")
        state.pop("track_uses", None)            # tests don't count towards track rotation
        save()
        print("Test reels saved in reel_test/ - nothing was posted")
        return

    live = HERE / f"reels_live{SUFFIX}.txt"
    if mode == "normal" and not (live.exists() and live.read_text().strip().lower() == "yes"):
        print(f"Reels are not switched on yet: create {live.name} containing yes to start posting")
        return
    slot = due_slot(now, REEL_SLOTS)
    if mode != "now":
        if not slot:
            print("No reel slot due now")
            return
        if state.get("last_slot") == slot.isoformat():
            print("This slot was already posted")
            return
    start = 1 if PAGE == "2" else 0          # Page 2 runs one theme ahead, so the two Pages differ at the same hour
    theme = THEMES[state.get("theme_i", start) % len(THEMES)]
    out = HERE / "reel.mp4"
    try:
        text, key = build_reel(theme, state, used, out, rng)
    except Exception as e:
        save()
        print(f"Could not make a reel: {e}")
        sys.exit(1)
    # Facebook first, then Instagram. If one fails, the other still posts.
    posted_any = False
    try:
        post_reel(out, caption(text))
        print("Posted on Facebook")
        posted_any = True
    except Exception as e:
        print(f"Facebook post failed (Instagram still goes ahead): {e}")
    if os.environ.get("IG_TOKEN", "").strip():
        try:
            print(f"Posted on Instagram: {post_reel_instagram(out, caption(text))}")
            posted_any = True
        except Exception as e:
            print(f"Instagram post failed: {e}")
    if not posted_any:
        save()
        sys.exit(1)
    state["theme_i"] = state.get("theme_i", start) + 1
    if slot:
        state["last_slot"] = slot.isoformat()
    save()
    print(f"Posted a {theme} reel")


if __name__ == "__main__":
    main()
