"""Instagram cross-post test: posts the classy test reel to the MoneyyRefined Instagram with its own
music (shows as original audio). Then check whether Instagram shares it to the Facebook Page by itself.

Run by hand only (Actions -> Instagram test). Needs IG_TOKEN (token with instagram_basic and
instagram_content_publish) and FB_PAGE_ID.
"""
import os
import sys
import time

import requests

GRAPH = "https://graph.facebook.com/v23.0"
REPO = os.environ.get("GITHUB_REPOSITORY", "Adhaychavanke/moneyyrefined-oldmoney")
REEL = (os.environ.get("REEL") or "old_money").strip()          # which test reel: classy / old_money / mafia
VIDEO = f"https://raw.githubusercontent.com/{REPO}/main/reel_test/{REEL}.mp4"
CAPTION = "#oldmoney #luxurylifestyle #millionaire #classy"


def get(path, **params):
    r = requests.get(f"{GRAPH}/{path}", params=params, timeout=60)
    if r.status_code != 200:
        raise RuntimeError(f"{path}: {r.status_code} {r.text[:400]}")
    return r.json()


def main():
    token, page = os.environ["IG_TOKEN"], os.environ["FB_PAGE_ID"]
    acct = get(page, fields="instagram_business_account{id,username}", access_token=token).get("instagram_business_account")
    if not acct:
        sys.exit("This Facebook Page has no Instagram professional account linked")
    ig_id = acct["id"]
    print(f"Instagram account: @{acct.get('username')}")

    r = requests.post(f"{GRAPH}/{ig_id}/media", timeout=60, data={
        "media_type": "REELS", "video_url": VIDEO, "caption": CAPTION, "share_to_feed": "true",
        "access_token": token})
    if r.status_code != 200:
        sys.exit(f"Could not create the reel: {r.text[:500]}")
    cid = r.json()["id"]
    print("Instagram is processing the video...")
    st = {}
    for _ in range(40):
        st = get(cid, fields="status_code,status", access_token=token)
        if st.get("status_code") in ("FINISHED", "ERROR", "EXPIRED"):
            break
        time.sleep(10)
    if st.get("status_code") != "FINISHED":
        sys.exit(f"Video not ready: {st}")
    p = requests.post(f"{GRAPH}/{ig_id}/media_publish", timeout=60, data={"creation_id": cid, "access_token": token})
    if p.status_code != 200:
        sys.exit(f"Could not publish: {p.text[:500]}")
    link = get(p.json()["id"], fields="permalink", access_token=token).get("permalink")
    print(f"Posted on Instagram: {link}")
    print("Now wait 5-10 minutes and check the MoneyyRefined Facebook Page: did this reel appear there by itself?")


if __name__ == "__main__":
    main()
