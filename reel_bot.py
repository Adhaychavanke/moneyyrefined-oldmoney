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
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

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
    skip = duplicate_files(idx) | set(BAD)
    return [s for s in out if s["file"] not in skip]


# ---------- the same video saved twice, and clips that stutter ----------
BAD = set()               # clips found to stutter (filled from the state file, see build_reel)


def _sig(rec):
    shots = rec.get("shots", [])
    return [(s.get("len", 0), s.get("bright", 0), s.get("sharp", 0)) for s in shots]


def _same_video(a, b):
    """Two scan results of the same footage: same number of shots, same shot lengths and brightness."""
    sa, sb = _sig(a), _sig(b)
    if not sa or len(sa) != len(sb):
        return False
    def close(x, y):
        (la, ba, ka), (lb, bb, kb) = x, y
        sharp_ok = not (ka and kb) or 0.6 <= ka / kb <= 1.67      # a re-encode changes sharpness a little
        return abs(la - lb) <= 0.15 and abs(ba - bb) <= 6 and sharp_ok
    if len(sa) == 1 and (sa[0][0] < 3 or _stem(a.get("name", "")) != _stem(b.get("name", ""))):
        return False                           # one shot says too little: it also needs the same name
    return all(close(x, y) for x, y in zip(sa, sb))


def _stem(name):
    n = name.lower().rsplit(".", 1)[0]
    n = re.sub(r"^(copy of )+", "", n)
    return re.sub(r"\s*\(\d+\)$", "", n).strip()


def duplicate_files(idx):
    """Files that are another copy of a video already in the index (the same footage saved twice, e.g. as
    .mp4 and .mov). The best copy (highest resolution, then sharpest) is kept and the rest are skipped,
    so 'max 2 cuts per clip' can't be dodged by copies."""
    def quality(fid):
        shots = idx[fid].get("shots", [])
        return (max((s.get("height", 0) for s in shots), default=0), sum(s.get("sharp", 0) for s in shots))
    fids = sorted((f for f, r in idx.items() if r.get("shots")), key=lambda f: sum(s.get("len", 0) for s in idx[f]["shots"]))
    groups, placed = [], set()
    for i, f in enumerate(fids):
        if f in placed:
            continue
        g = [f]
        total = sum(s.get("len", 0) for s in idx[f]["shots"])
        for h in fids[i + 1:]:
            if sum(s.get("len", 0) for s in idx[h]["shots"]) - total > 0.5:
                break
            if h not in placed and _same_video(idx[f], idx[h]):
                g.append(h)
        placed |= set(g)
        if len(g) > 1:
            groups.append(g)
    dup = set()
    for g in groups:
        keep = max(g, key=quality)
        dup |= {f for f in g if f != keep}
    return dup


def stutters(path):
    """True for clips that judder when turned into a 30 fps reel: 24/25/45 fps footage and
    variable-frame-rate phone videos (e.g. slow-motion .mov). Smooth 30 and 60 fps clips pass."""
    try:
        out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                              "stream=r_frame_rate,avg_frame_rate", "-of", "csv=p=0", str(path)],
                             capture_output=True, text=True, timeout=60).stdout.strip().split("\n")[0]
        r, avg = [eval_rate(x) for x in out.strip(",").split(",")[:2]]
    except Exception:
        return False                      # can't tell: don't block the reel
    if not avg:
        return False
    steady = abs(r - avg) <= 1.5
    smooth = 28.5 <= avg <= 31.5 or 57 <= avg <= 62
    return not (steady and smooth)



def choppy(path, start, length):
    """True when the part of a clip we'd use shows repeated frames while the picture is moving
    (what viewers call lag). Some clips say 30 fps but were made from 24/25 fps footage or have
    frames doubled; the frame-rate check can't see that, this looks at the frames themselves."""
    try:
        import numpy as np
        w, h = 96, 54
        raw = subprocess.run(["ffmpeg", "-v", "error", "-ss", str(start), "-t", str(min(length, 3.0) + 0.2),
                              "-i", str(path), "-vf", f"fps=30,scale={w}:{h},format=gray", "-f", "rawvideo", "-"],
                             capture_output=True, timeout=120).stdout
        n = len(raw) // (w * h)
        if n < 8:
            return False
        f = np.frombuffer(raw[:n * w * h], np.uint8).reshape(n, h, w).astype(np.float32)
        d = np.abs(np.diff(f, axis=0)).mean(axis=(1, 2))
        med = float(np.median(d))
        parts, cur = [], []
        for x in d:                       # split at cuts, so a cut between a slow and a fast shot isn't "lag"
            if x > max(8 * med, 30):
                parts, cur = parts + [cur], []
            else:
                cur.append(x)
        parts.append(cur)
        reps = total = 0
        for a in parts:
            a = np.array(a)
            if len(a) < 6 or np.median(a) < 0.8:      # too short, or a still shot: repeats can't be seen
                continue
            local = np.array([np.median(a[max(0, i - 3):i + 4]) for i in range(len(a))])
            reps += int((a < 0.2 * local).sum())
            total += len(a)
        return total > 0 and reps / total > 0.08
    except Exception as e:
        print(f"lag check skipped: {e}")
        return False

def eval_rate(x):
    a, _, b = x.partition("/")
    return float(a) / float(b or 1) if float(b or 1) else 0.0


def build_reel(theme, state, used, out_path, rng):
    BAD.update(state.get("bad_clips", []))
    shots = theme_shots(theme)
    if len(shots) < 25:
        raise RuntimeError(f"Only {len(shots)} usable '{theme}' shots - run the clip scan first")
    track = pick_track(theme, state)
    print(f"Theme {theme}: track {track['name']}, {len(shots)} shots to choose from")
    tmp = Path(tempfile.mkdtemp())
    audio = download(track["id"], tmp / ("track" + Path(track["name"]).suffix.lower()))
    pieces, dur = beat_pieces(str(audio), MAX_LEN)
    bad = state.setdefault("bad_clips", [])
    paths = {}
    for attempt in range(20):             # a clip that stutters is dropped and the shots are picked again
        shots = [s for s in shots if s["file"] not in bad]
        chosen, key = pick_shots(shots, pieces, rng, used)
        fresh_bad = []
        for fid in {s["file"] for s, _, _ in chosen}:
            if fid not in paths:
                paths[fid] = str(download(fid, tmp / f"{fid}.mp4"))
            if stutters(paths[fid]) or any(choppy(paths[fid], st, ln) for sh, st, ln in chosen if sh["file"] == fid):
                fresh_bad.append(fid)
        if not fresh_bad:
            break
        bad += fresh_bad
        print(f"Skipping {len(fresh_bad)} clip(s) that stutter (odd or variable frame rate), picking again")
    else:                                 # still unlucky: post anyway rather than miss the slot
        print("Many stuttering clips in a row; using the last pick so the slot isn't missed")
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
    for u in os.environ.get("USED_URLS", "").replace(",", " ").split():   # other Pages' shot orders
        try:
            r = requests.get(u, timeout=60)
            if r.status_code == 200:
                used |= set(r.text.split())
        except Exception as e:
            print(f"Could not read {u}: {e}")
    rng = random.Random()

    def save():
        STATE.write_text(json.dumps(state, indent=1))
        USED.write_text("\n".join(sorted(used)) + "\n")

    if mode == "test":
        TEST_DIR.mkdir(exist_ok=True)
        for old in TEST_DIR.glob("*"):
            old.unlink()
        themes = [t.strip() for t in os.environ.get("TEST_THEMES", "").split(",") if t.strip()] or THEMES
        for n, theme in enumerate(themes, 1):
            name = theme.replace(' ', '_') + (f"_{n}" if themes.count(theme) > 1 else "")
            try:
                text, _ = build_reel(theme, state, used, TEST_DIR / f"{name}.mp4", rng)
                (TEST_DIR / f"{name}.txt").write_text(" / ".join(text))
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
