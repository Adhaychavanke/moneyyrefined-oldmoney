"""Post one ready-made reel from this repo (e.g. an approved preview) on a Page, then mark that Page's
next scheduled reel slot as done, so the bot doesn't post another reel minutes later.
env: FILE (path in repo), TEXT (the reel's text line, for the caption), PAGE ("" or "2"), FB/IG secrets."""
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

from common import post_reel, post_reel_instagram
import reel_bot as rb

IST = timezone(timedelta(hours=5, minutes=30))
video = Path(os.environ["FILE"])
text = [t.strip() for t in os.environ.get("TEXT", "").split("/") if t.strip()]
cap = rb.caption(text)
print(f"Posting {video} on page '{rb.PAGE or 1}' with caption: {cap!r}")
ok = False
try:
    post_reel(video, cap)
    print("Posted on Facebook")
    ok = True
except Exception as e:
    print(f"Facebook post failed: {e}")
if os.environ.get("IG_TOKEN", "").strip():
    try:
        print(f"Posted on Instagram: {post_reel_instagram(video, cap)}")
        ok = True
    except Exception as e:
        print(f"Instagram post failed: {e}")
if not ok:
    raise SystemExit(1)

# skip the next scheduled slot (it would come within minutes or hours of this post)
now = datetime.now(IST)
today = now.replace(hour=0, minute=0, second=0, microsecond=0)
slots = sorted(today + timedelta(days=d, minutes=int(t[:2]) * 60 + int(t[3:])) for d in (0, 1) for t in rb.REEL_SLOTS)
nxt = next(s for s in slots if s > now - timedelta(minutes=5))
state = rb.load_json(rb.STATE, {})
if nxt - now <= timedelta(hours=2):
    state["last_slot"] = nxt.isoformat()
    print(f"Next scheduled reel ({nxt:%H:%M}) skipped")
rb.STATE.write_text(json.dumps(state, indent=1))
