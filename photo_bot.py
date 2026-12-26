"""MoneyyRefined photo bot: AI-generated old-money photos with one short line of text.

Every run:
  1. if a photo slot is due, take the next idea from photo_ideas.txt
  2. make the picture with the first free image AI that works
     (Cloudflare -> Pollinations -> Hugging Face -> AI Horde)
  3. put the text on it and post it to the Page
  4. if every image AI failed, post a ready-made picture from photo_reserve/
  5. top up the idea list and the reserve when they run low

Runs on its own: the reel bot is separate, so a photo problem never stops the reels.

Modes (env MODE): normal (default) | test (make 4 pictures into photo_test/, post nothing) | now (post one now)
"""
import base64
import io
import json
import os
import random
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

import requests
from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageStat

from common import HERE, Dedup, ai_text, due_slot, facebook_photo_url, post_photo, post_photo_instagram

PHOTO_SLOTS = ["03:07", "10:37", "13:37", "17:37", "20:37", "23:37"]   # India time, same as StoicRise
IDEAS = HERE / "photo_ideas.txt"          # waiting ideas, one JSON per line
HISTORY = HERE / "photo_history.txt"      # every scene ever posted (never repeat)
STYLE = HERE / "photo_style.txt"
CAPTION = HERE / "photo_caption.txt"
RESERVE = HERE / "photo_reserve"          # finished pictures used only when every image AI fails
TEST_DIR = HERE / "photo_test"
FONT = next((p for p in (HERE / "fonts" / "EBGaramond.ttf", HERE / "EBGaramond.ttf") if p.exists()),
            HERE / "EBGaramond.ttf")        # works in the main folder or in fonts/
W, H = 1080, 1350                         # 4:5, the best photo shape for the Facebook feed
IDEAS_BELOW = 12                          # ask the AI for more ideas below this
RESERVE_TARGET = 8                        # keep this many spare pictures ready
LOOK = (". High-end luxury lifestyle photo, like a millionaire's Instagram, shot on iPhone 15 Pro, expensive, clean, "
        "golden hour or night light, photorealistic. Cars are brand new, perfectly shaped and accurate to the real model; "
        "designer bags and watches look genuine and expensive. People seen from behind or side-on, stylish, not posing. "
        "Clear sky or calm space in the top quarter. License plates blank, no captions or random text.")
# If the image AI's safety filter flags a picture (it can be strict about brand logos), the bot tries again
# with brand names swapped for plain descriptions.
SOFTER = {"Rolls-Royce": "luxury British limousine", "Ferrari": "Italian supercar", "Lamborghini": "Italian supercar",
          "Mercedes G-Wagon": "black luxury SUV", "G-Wagon": "black luxury SUV", "Porsche 911": "sports car",
          "Porsche": "sports car", "Bentley": "luxury grand tourer", "Maybach": "luxury sedan", "Gulfstream": "private jet",
          "Chanel": "designer", "Hermes": "designer", "Dior": "designer", "Louis Vuitton": "designer", "Cartier": "jewellery",
          "Coach": "designer", "Rolex": "luxury watch", "Patek Philippe": "luxury watch", "Lamborghini Urus": "luxury SUV",
          "Range Rover": "luxury SUV", "Cullinan": "SUV", "Aston Martin": "British sports car", "McLaren": "supercar"}


def soften(prompt):
    for k in sorted(SOFTER, key=len, reverse=True):
        prompt = re.sub(re.escape(k), SOFTER[k], prompt, flags=re.I)
    return prompt


REFS = HERE / "photo_refs"                # competitor-style photos used ONLY as a style guide (delete the folder to stop)
REF_PROMPT = ("Make a completely new photo. Use image 0 only as a guide for photo style, colour grading, lighting and "
              "luxury feel; do not copy its people, scene or any text from it. The new photo: ")


# ---------- ideas ----------
def read_ideas():
    out = []
    for line in IDEAS.read_text(encoding="utf-8").splitlines() if IDEAS.exists() else []:
        try:
            out.append(json.loads(line))
        except ValueError:
            pass
    return out


def write_ideas(ideas):
    IDEAS.write_text("".join(json.dumps(i, ensure_ascii=False) + "\n" for i in ideas), encoding="utf-8")


def parse_ideas(text):
    out = []
    for m in re.finditer(r"\{[^{}]*\}", text):
        try:
            d = json.loads(m.group(0))
        except ValueError:
            continue
        scene, line = str(d.get("scene", "")).strip(), str(d.get("text", "")).strip().strip('"')
        if 40 <= len(scene) <= 600 and 1 <= len(line.split()) <= 8 and "#" not in line:
            out.append({"scene": scene, "text": line, "pos": d.get("pos") if d.get("pos") in ("top", "middle") else "top"})
    return out


def refill_ideas(ideas, dedup):
    recent = "\n".join(f"- {s}" for s in dedup.seen[-80:])
    prompt = f"""{STYLE.read_text(encoding="utf-8")}

Write 20 NEW photo ideas. Output one JSON object per line, nothing else, like:
{{"scene": "two friends in black hoodies seen from behind, arms around each other, looking at a black Rolls-Royce Cullinan and a Lamborghini Urus parked in front of a lake villa at dusk", "text": "Bro & me?", "pos": "top"}}
- "scene": one detailed sentence for the image AI (people, clothes, cars or place, light, camera angle).
- "text": the short line that goes on the photo.
- "pos": "top" or "middle" (where the text sits; pick where the sky or a calm area is).
- Every scene must be clearly different from the others and from this list:
{recent}
"""
    added = 0
    for idea in ai_text(prompt, parse_ideas):
        if not dedup.is_repeat(idea["scene"]):
            dedup.add(idea["scene"]); ideas.append(idea); added += 1
    print(f"Added {added} new ideas ({len(ideas)} waiting)")


# ---------- image AIs (each returns a PIL image or None) ----------
def ok_image(data):
    try:
        im = Image.open(io.BytesIO(data)).convert("RGB")
    except Exception:
        return None
    if im.width < 512 or im.height < 512 or max(ImageStat.Stat(im).stddev) < 12:
        return None                       # too small, or a blank / error picture
    return im


def cloudflare_flux2(model, prompt, use_ref=True):
    """FLUX.2 [klein] on Cloudflare, optionally with one style reference picture."""
    acc, key = os.environ.get("CF_ACCOUNT_ID"), os.environ.get("CF_API_TOKEN")
    if not (acc and key):
        return None
    files = {"width": (None, "1088"), "height": (None, "1360")}
    refs = (sorted(REFS.glob("*.jpg")) + sorted(HERE.glob("ref*.jpg"))) if use_ref else []   # photo_refs/ or main folder
    if refs:
        ref = random.choice(refs)
        files["input_image_0"] = (ref.name, ref.read_bytes(), "image/jpeg")
        prompt = REF_PROMPT + prompt
    files["prompt"] = (None, prompt)
    for attempt in range(2):
        r = requests.post(f"https://api.cloudflare.com/client/v4/accounts/{acc}/ai/run/@cf/black-forest-labs/{model}",
                          headers={"Authorization": f"Bearer {key}"}, timeout=180, files=files)
        if r.status_code == 200:
            return ok_image(base64.b64decode(r.json()["result"]["image"]))
        print(f"Cloudflare {model} {r.status_code}: {r.text[:300]}")
        if "flagged" in r.text and attempt == 0:
            print("Safety filter flagged it - trying again with brand names replaced")
            files["prompt"] = (None, soften(files["prompt"][1]))
            continue
        return None
    return None


def cloudflare_9b(prompt, seed):        # best quality; ~1,500 of the 10,000 free daily units per picture
    return cloudflare_flux2("flux-2-klein-9b", prompt)


def cloudflare_9b_noref(prompt, seed):  # same model without the style reference (used in test mode to compare)
    return cloudflare_flux2("flux-2-klein-9b", prompt, use_ref=False)


def cloudflare_4b(prompt, seed):        # cheaper backup; ~210 units per picture
    return cloudflare_flux2("flux-2-klein-4b", prompt)


def cloudflare(prompt, seed):           # oldest, lowest quality; last Cloudflare option
    acc, key = os.environ.get("CF_ACCOUNT_ID"), os.environ.get("CF_API_TOKEN")
    if not (acc and key):
        return None
    r = requests.post(f"https://api.cloudflare.com/client/v4/accounts/{acc}/ai/run/@cf/black-forest-labs/flux-1-schnell",
                      headers={"Authorization": f"Bearer {key}"}, json={"prompt": prompt, "steps": 8},
                      timeout=120)
    if r.status_code != 200:
        print(f"Cloudflare {r.status_code}: {r.text[:200]}")
        return None
    return ok_image(base64.b64decode(r.json()["result"]["image"]))


def pollinations(prompt, seed):
    url = (f"https://image.pollinations.ai/prompt/{quote(prompt)}?width={W}&height={H}"
           f"&model=flux&nologo=true&private=true&seed={seed}")
    key = os.environ.get("POLLINATIONS_API_KEY")
    for attempt in range(3):                       # busy (429/503): wait and try again
        r = requests.get(url, headers={"Authorization": f"Bearer {key}"} if key else {}, timeout=90)
        if r.status_code == 200:
            return ok_image(r.content)
        print(f"Pollinations {r.status_code}: {r.text[:200]}")
        if r.status_code not in (429, 500, 502, 503):
            break
        time.sleep(15 * (attempt + 1))
    return None


def huggingface(prompt, seed):
    key = os.environ.get("HF_TOKEN")
    if not key:
        return None
    r = requests.post("https://router.huggingface.co/hf-inference/models/black-forest-labs/FLUX.1-schnell",
                      headers={"Authorization": f"Bearer {key}"}, timeout=180,
                      json={"inputs": prompt, "parameters": {"width": 864, "height": 1080, "seed": seed}})
    if r.status_code != 200:
        print(f"Hugging Face {r.status_code}: {r.text[:200]}")
        return None
    return ok_image(r.content)


def ai_horde(prompt, seed, wait=300):
    key = os.environ.get("HORDE_API_KEY") or "0000000000"     # 0000000000 = free anonymous queue
    hdr = {"apikey": key, "Client-Agent": "moneyyrefined-bot:1.0:github"}
    r = requests.post("https://aihorde.net/api/v2/generate/async", headers=hdr, timeout=60, json={
        "prompt": prompt, "nsfw": False, "censor_nsfw": True, "models": ["AlbedoBase XL (SDXL)"],
        "params": {"width": 832, "height": 1024, "steps": 25, "n": 1, "seed": str(seed), "sampler_name": "k_euler_a"}})
    if r.status_code not in (200, 202):
        print(f"AI Horde {r.status_code}: {r.text[:200]}")
        return None
    job = r.json()["id"]
    end = time.time() + wait
    while time.time() < end:
        time.sleep(15)
        c = requests.get(f"https://aihorde.net/api/v2/generate/check/{job}", timeout=30).json()
        if c.get("done"):
            g = requests.get(f"https://aihorde.net/api/v2/generate/status/{job}", timeout=60).json()["generations"]
            return ok_image(requests.get(g[0]["img"], timeout=60).content) if g else None
    print("AI Horde took too long")
    return None


IMAGE_AIS = [("Cloudflare FLUX.2 klein 9B", cloudflare_9b), ("Cloudflare FLUX.2 klein 4B", cloudflare_4b),
             ("Cloudflare FLUX.1", cloudflare), ("Hugging Face", huggingface), ("Pollinations", pollinations),
             ("AI Horde", ai_horde)]
RESERVE_AIS = IMAGE_AIS[1:]          # spare pictures use the cheaper models, so the 9B daily allowance goes to posts


def make_picture(idea, ais=None):
    prompt = idea["scene"] + LOOK
    for name, fn in (ais or IMAGE_AIS):
        print(f"Trying {name}...", flush=True)
        try:
            im = fn(prompt, random.randint(1, 2**31 - 1))
        except Exception as e:
            print(f"{name} failed: {str(e)[:200]}")
            im = None
        if im:
            print(f"Picture made by {name}")
            return add_text(fit(im), idea["text"], "top")      # text always sits in the sky area
    return None


# ---------- finishing ----------
def fit(im):
    """Crop to 4:5 around the centre and resize to 1080x1350."""
    target = W / H
    if im.width / im.height > target:
        nw = int(im.height * target); x = (im.width - nw) // 2
        im = im.crop((x, 0, x + nw, im.height))
    else:
        nh = int(im.width / target); y = (im.height - nh) // 2
        im = im.crop((0, y, im.width, y + nh))
    return im.resize((W, H), Image.LANCZOS)


def add_text(im, text, pos):
    font = ImageFont.truetype(str(FONT), 64)
    layer = Image.new("RGBA", im.size, (0, 0, 0, 0)); d = ImageDraw.Draw(layer)
    words, lines, cur = text.split(), [], ""
    for w in words:
        t = (cur + " " + w).strip()
        if d.textlength(t, font=font) > W * 0.8 and cur:
            lines.append(cur); cur = w
        else:
            cur = t
    lines.append(cur)
    lh = 80
    y0 = int(H * (0.14 if pos == "top" else 0.45)) - lh * len(lines) // 2
    shadow = Image.new("RGBA", im.size, (0, 0, 0, 0)); sd = ImageDraw.Draw(shadow)
    for i, ln in enumerate(lines):
        x = (W - d.textlength(ln, font=font)) / 2
        sd.text((x + 2, y0 + i * lh + 3), ln, font=font, fill=(0, 0, 0, 200))
        d.text((x, y0 + i * lh), ln, font=font, fill=(255, 255, 255, 255))
    out = Image.alpha_composite(im.convert("RGBA"), shadow.filter(ImageFilter.GaussianBlur(5)))
    return Image.alpha_composite(out, layer).convert("RGB")


def caption():
    return CAPTION.read_text(encoding="utf-8").strip() if CAPTION.exists() else ""


def reserve_files():
    RESERVE.mkdir(exist_ok=True)
    return sorted(RESERVE.glob("*.jpg"))


def share_everywhere(path):
    """Facebook first, then the same photo on Instagram (Instagram failing never undoes the Facebook post)."""
    res = post_photo(path, caption())
    print("Posted on Facebook")
    if os.environ.get("IG_TOKEN", "").strip():
        try:
            url = facebook_photo_url(res.get("id"))
            print(f"Posted on Instagram: {post_photo_instagram(url, caption())}")
        except Exception as e:
            print(f"Instagram post failed (Facebook post is fine): {e}")


# ---------- main ----------
def main():
    mode = (os.environ.get("MODE") or "normal").strip().lower()
    now = datetime.now(timezone.utc)
    history = HISTORY.read_text(encoding="utf-8").splitlines() if HISTORY.exists() else []
    ideas = read_ideas()
    dedup = Dedup(history + [i["scene"] for i in ideas])
    if len(ideas) < IDEAS_BELOW:
        refill_ideas(ideas, dedup)
    write_ideas(ideas)

    if mode == "test":
        TEST_DIR.mkdir(exist_ok=True)
        for old in TEST_DIR.glob("test_*"):
            old.unlink()
        for k in range(4):                 # all 9B: pictures 1-2 WITH the style reference, 3-4 WITHOUT, to compare
            if not ideas:
                break
            idea = ideas.pop(0)
            pic = make_picture(idea, [IMAGE_AIS[0]] if k < 2 else [("9B no reference", cloudflare_9b_noref)])
            if pic:
                pic.save(TEST_DIR / f"test_{k + 1}.jpg", quality=92)
                (TEST_DIR / f"test_{k + 1}.txt").write_text(json.dumps(idea, indent=1), encoding="utf-8")
        write_ideas(ideas)
        print("Test pictures saved in photo_test/ - nothing was posted")
        return

    slot = due_slot(now, PHOTO_SLOTS)
    if mode != "now" and not slot:
        print("No photo slot due now")
        return
    if slot and (HERE / "photo_last_slot.txt").exists() and \
            (HERE / "photo_last_slot.txt").read_text().strip() == slot.isoformat() and mode != "now":
        print("This slot was already posted")
        return

    posted = False
    while ideas and not posted:
        idea = ideas.pop(0)
        pic = make_picture(idea)
        if pic is None:
            ideas.insert(0, idea)          # keep the idea for next time
            break
        path = HERE / "post.jpg"; pic.save(path, quality=92)
        share_everywhere(path)
        history.append(idea["scene"]); posted = True
        print(f"Posted: {idea['text']}")
    if not posted:
        spare = reserve_files()
        if not spare:
            print("Every image AI failed and the reserve is empty - skipping this slot")
            write_ideas(ideas)
            sys.exit(1)
        share_everywhere(spare[0]); spare[0].unlink()
        print(f"Every image AI failed - posted reserve picture {spare[0].name}")
    if slot:
        (HERE / "photo_last_slot.txt").write_text(slot.isoformat())
    HISTORY.write_text("\n".join(history) + "\n", encoding="utf-8")

    # top up the reserve while the image AIs are working
    if posted and len(reserve_files()) < RESERVE_TARGET and ideas:
        idea = ideas.pop(0)
        pic = make_picture(idea, RESERVE_AIS)
        if pic:
            name = RESERVE / f"{datetime.now(timezone.utc):%Y%m%d%H%M%S}.jpg"
            pic.save(name, quality=92); history.append(idea["scene"])
            HISTORY.write_text("\n".join(history) + "\n", encoding="utf-8")
            print(f"Saved a spare picture ({len(reserve_files())} in reserve)")
        else:
            ideas.insert(0, idea)
    write_ideas(ideas)


if __name__ == "__main__":
    main()
