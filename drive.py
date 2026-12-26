"""Read link-shared Google Drive folders with a free API key (GOOGLE_API_KEY)."""
import os
import time
from pathlib import Path

import requests

API = "https://www.googleapis.com/drive/v3/files"
FOLDER = "application/vnd.google-apps.folder"


def _key():
    key = os.environ.get("GOOGLE_API_KEY")
    if not key:
        raise RuntimeError("GOOGLE_API_KEY secret is missing")
    return key


def list_folder(folder_id, recursive=True, path=""):
    """Every file under a folder: dicts with id, name, mimeType, size, createdTime, folder (sub-path)."""
    out, token = [], None
    while True:
        params = {"q": f"'{folder_id}' in parents and trashed=false", "pageSize": 1000, "key": _key(),
                  "fields": "nextPageToken,files(id,name,mimeType,size,createdTime,modifiedTime)"}
        if token:
            params["pageToken"] = token
        for attempt in range(4):
            r = requests.get(API, params=params, timeout=60)
            if r.status_code == 200:
                break
            print(f"Drive list error {r.status_code}: {r.text[:200]}")
            time.sleep(5 * (attempt + 1))
        r.raise_for_status()
        data = r.json()
        for f in data.get("files", []):
            if f["mimeType"] == FOLDER:
                if recursive:
                    out += list_folder(f["id"], True, f"{path}/{f['name']}".strip("/"))
            else:
                f["folder"] = path
                out.append(f)
        token = data.get("nextPageToken")
        if not token:
            return out


def subfolders(folder_id):
    params = {"q": f"'{folder_id}' in parents and trashed=false and mimeType='{FOLDER}'",
              "fields": "files(id,name)", "key": _key(), "pageSize": 100}
    r = requests.get(API, params=params, timeout=60)
    r.raise_for_status()
    return {f["name"].strip().lower(): f["id"] for f in r.json().get("files", [])}


def download(file_id, dest):
    dest = Path(dest)
    last = ""
    for attempt in range(4):
        try:
            with requests.get(f"{API}/{file_id}", params={"alt": "media", "key": _key()},
                              stream=True, timeout=300) as r:
                if r.status_code != 200:
                    raise RuntimeError(f"Drive download {r.status_code}: {r.text[:200]}")
                with open(dest, "wb") as fh:
                    for chunk in r.iter_content(1 << 20):
                        fh.write(chunk)
            return dest
        except Exception as e:
            print(f"Download failed ({attempt + 1}/4): {e}")
            last = str(e)
            wait = 45 * (attempt + 1) if any(x in last for x in ("403", "429", "Rate", "rate", "quota")) else 5 * (attempt + 1)
            time.sleep(wait)
    raise RuntimeError(f"Could not download {file_id}: {last[:250]}")
