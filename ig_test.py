"""Instagram test: post 1-3 reels to the MoneyyRefined Instagram with a TRENDING sound picked through
Instagram's Audio API, so you can check whether they cross-post to the Facebook Page with that sound.

Uses the test reels already in reel_test/ (public GitHub links, which Instagram downloads itself).
Run by hand only (Actions -> Instagram test). Needs the IG_TOKEN secret (a token with the
instagram_basic and instagram_content_publish permissions) and FB_PAGE_ID.
"""
import json
import os
import sys
import time

import requests

GRAPH = "https://graph.facebook.com/v23.0"
REPO = os.environ.get("GITHUB_REPOSITORY", "Adhaychavanke/moneyyrefined-oldmoney")
REELS = ["classy"]                                   # only the classy test reel
CAPTION = "#oldmoney #luxurylifestyle #millionaire #classy"


def get(path, **params):
    r = requests.get(f"{GRAPH}/{path}", params=params, timeout=60)
    if r.status_code != 200:
        raise RuntimeError(f"{path}: {r.status_code} {r.text[:400]}")
    return r.json()


def main():
    token = os.environ["IG_TOKEN"]
    page = os.environ["FB_PAGE_ID"]
    count = 1                                          # one test reel

    ig = get(page, fields="instagram_business_account{id,username}", access_token=token)
    acct = ig.get("instagram_business_account")
    if not acct:
        sys.exit("This Facebook Page has no Instagram professional account linked")
    ig_id = acct["id"]
    print(f"Instagram account: @{acct.get('username')} ({ig_id})")

    audios = get("ig_audio", audio_type="music", user_id=ig_id, access_token=token).get("data", [])
    if not audios:
        audios = get("ig_audio", audio_type="original_sound", user_id=ig_id, access_token=token).get("data", [])
    print(f"{len(audios)} trending sounds found")
    for a in audios[:10]:
        print("  -", json.dumps(a)[:160])
    if not audios:
        sys.exit("No trending audio returned")

    for k in range(count):
        audio = audios[k % len(audios)]
        name = REELS[k % len(REELS)]
        url = f"https://raw.githubusercontent.com/{REPO}/main/reel_test/{name}.mp4"
        r = requests.post(f"{GRAPH}/{ig_id}/media", timeout=60, data={
            "media_type": "REELS", "video_url": url, "caption": CAPTION, "share_to_feed": "true",
            "audio_configuration": json.dumps({"audio_id": str(audio["id"]), "audio_volume": 100, "video_volume": 1}),
            "access_token": token})
        if r.status_code != 200:
            print(f"Could not create reel {k + 1}: {r.text[:500]}")
            continue
        cid = r.json()["id"]
        for _ in range(40):                       # Instagram processes the video first
            st = get(cid, fields="status_code,status", access_token=token)
            if st.get("status_code") in ("FINISHED", "ERROR", "EXPIRED"):
                break
            time.sleep(10)
        if st.get("status_code") != "FINISHED":
            print(f"Reel {k + 1} not ready: {st}")
            continue
        p = requests.post(f"{GRAPH}/{ig_id}/media_publish", timeout=60,
                          data={"creation_id": cid, "access_token": token})
        if p.status_code != 200:
            print(f"Could not publish reel {k + 1}: {p.text[:500]}")
            continue
        mid = p.json()["id"]
        link = get(mid, fields="permalink", access_token=token).get("permalink")
        print(f"Posted reel {k + 1} ({name}) with sound {audio.get('id')}: {link}")
    print("Now check the Facebook Page: did these reels appear there, and with the sound?")


if __name__ == "__main__":
    main()
