#!/usr/bin/env python3
"""
Moment Vault Uploader - complete YouTube upload script (YouTube Data API v3).

Private, single-user tool: uploads clips the owner has APPROVED to the owner's own channel.

  Approval:  the owner moves a finished clip into the Google Drive folder "Auto-Clipper/Approved".
  Upload:    this script (run by cron at fixed times) uploads the oldest approved clip with
             videos.insert, logs the returned video ID (never uploads the same clip twice) and
             moves the Drive file to "Auto-Clipper/Posted".

Scopes:    https://www.googleapis.com/auth/youtube.upload    (videos.insert)
           https://www.googleapis.com/auth/youtube.readonly  (channels.list mine=true, videos.list)
           https://www.googleapis.com/auth/drive.file        (Drive folder of the tool's own files)
Quota:     default 10,000 units/day; at most 2-6 uploads per day.

Usage:
    python upload_script.py auth            # one-time OAuth login (prints a link)
    python upload_script.py auth --code URL # finish login with the redirected URL
    python upload_script.py upload          # upload the next approved clip
Requires:  pip install google-api-python-client google-auth-oauthlib
"""
from __future__ import annotations

import argparse
import io
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import Flow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload, MediaIoBaseDownload

SCOPES = ["https://www.googleapis.com/auth/youtube.upload",
          "https://www.googleapis.com/auth/youtube.readonly",
          "https://www.googleapis.com/auth/drive.file"]
CLIENT_SECRET = Path("secrets/client_secret.json")     # OAuth "Desktop app" client
TOKEN = Path("secrets/token.json")                     # stored with permissions 600
PENDING = Path("secrets/auth_pending.json")
LOG = Path("data/posting_log.json")                    # video IDs already uploaded
WORK = Path("data/upload_tmp")
REDIRECT_URI = "http://localhost:8765/"
CREDIT = "All credit to the original creator. Clip shared via their official clipping program."
CATEGORY_GAMING = "20"


# ------------------------------------------------------------------ OAuth
def auth(code_url: str | None) -> None:
    if not code_url:
        flow = Flow.from_client_secrets_file(str(CLIENT_SECRET), scopes=SCOPES, redirect_uri=REDIRECT_URI)
        url, state = flow.authorization_url(access_type="offline", prompt="consent")
        PENDING.parent.mkdir(parents=True, exist_ok=True)
        PENDING.write_text(json.dumps({"state": state, "code_verifier": flow.code_verifier}))
        PENDING.chmod(0o600)
        print("Open this link, choose the channel and allow access:\n" + url)
        print("\nThen run:  python upload_script.py auth --code '<redirected localhost URL>'")
        return
    p = json.loads(PENDING.read_text())
    flow = Flow.from_client_secrets_file(str(CLIENT_SECRET), scopes=SCOPES, redirect_uri=REDIRECT_URI,
                                         state=p["state"])
    flow.code_verifier = p["code_verifier"]
    code = parse_qs(urlparse(code_url).query)["code"][0]
    flow.fetch_token(code=code)
    TOKEN.write_text(flow.credentials.to_json())
    TOKEN.chmod(0o600)
    PENDING.unlink()
    ch = youtube().channels().list(part="snippet", mine=True).execute()["items"][0]
    print(f"Connected to channel: {ch['snippet']['title']} ({ch['id']})")


def credentials() -> Credentials:
    creds = Credentials.from_authorized_user_file(str(TOKEN), SCOPES)
    if not creds.valid:
        creds.refresh(Request())
        TOKEN.write_text(creds.to_json())
    return creds


def youtube():
    return build("youtube", "v3", credentials=credentials(), cache_discovery=False)


def drive():
    return build("drive", "v3", credentials=credentials(), cache_discovery=False)


# ------------------------------------------------------------------ Drive approval folder
def folder(svc, name: str, parent: str | None) -> str:
    q = f"name = '{name}' and mimeType = 'application/vnd.google-apps.folder' and trashed = false"
    q += f" and '{parent}' in parents" if parent else " and 'root' in parents"
    found = svc.files().list(q=q, fields="files(id)").execute()["files"]
    if found:
        return found[0]["id"]
    body = {"name": name, "mimeType": "application/vnd.google-apps.folder", "parents": [parent] if parent else []}
    return svc.files().create(body=body, fields="id").execute()["id"]


def next_approved(svc, approved: str, done: set[str]) -> dict | None:
    """Oldest approved video clip that hasn't been uploaded yet. Its metadata (title, description,
    tags) is in a .json file with the same name that the editing step creates next to the clip."""
    files = svc.files().list(q=f"'{approved}' in parents and trashed = false",
                             fields="files(id,name,mimeType,modifiedTime)", orderBy="modifiedTime").execute()["files"]
    meta = {f["name"].rsplit(".", 1)[0]: f for f in files if f["name"].endswith(".json")}
    for f in files:
        if f["mimeType"].startswith("video/") and f["id"] not in done:
            f["meta"] = meta.get(f["name"].rsplit(".", 1)[0])
            return f
    return None


def download(svc, file_id: str, dest: Path) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    with io.FileIO(dest, "wb") as fh:
        dl = MediaIoBaseDownload(fh, svc.files().get_media(fileId=file_id), chunksize=8 * 1024 * 1024)
        done = False
        while not done:
            _, done = dl.next_chunk()
    return dest


# ------------------------------------------------------------------ YouTube upload
def upload(path: Path, title: str, description: str, tags: list[str]) -> dict:
    title = (title if "#shorts" in title.lower() else f"{title} #Shorts")[:100]
    body = {
        "snippet": {"title": title, "description": f"{description}\n\n{CREDIT}\n#Shorts"[:4900],
                    "tags": tags[:15], "categoryId": CATEGORY_GAMING},
        "status": {"privacyStatus": "public", "selfDeclaredMadeForKids": False},
    }
    media = MediaFileUpload(str(path), mimetype="video/mp4", chunksize=8 * 1024 * 1024, resumable=True)
    request = youtube().videos().insert(part="snippet,status", body=body, media_body=media)
    response, retries = None, 0
    while response is None:
        try:
            status, response = request.next_chunk()
            if status:
                print(f"  uploading {int(status.progress() * 100)}%")
        except HttpError as e:
            if e.resp.status in (500, 502, 503, 504) and retries < 6:
                retries += 1
                time.sleep(2 ** retries)
                continue
            raise
    return response


def run_upload() -> int:
    log = json.loads(LOG.read_text()) if LOG.exists() else {"posts": []}
    done = {p["drive_id"] for p in log["posts"]}
    svc = drive()
    root = folder(svc, "Auto-Clipper", None)
    approved, posted = folder(svc, "Approved", root), folder(svc, "Posted", root)
    clip = next_approved(svc, approved, done)
    if not clip:
        print("No approved clips waiting.")
        return 0
    meta = {"title": clip["name"].rsplit(".", 1)[0], "description": "", "tags": []}
    if clip.get("meta"):
        meta.update(json.loads(svc.files().get_media(fileId=clip["meta"]["id"]).execute()))
    local = download(svc, clip["id"], WORK / clip["name"])
    res = upload(local, meta["title"], meta["description"], meta["tags"])
    url = f"https://youtube.com/shorts/{res['id']}"
    print(f"Uploaded: {url}  ({res['status']['privacyStatus']})")
    log["posts"].append({"drive_id": clip["id"], "name": clip["name"], "video_id": res["id"], "url": url,
                         "posted_at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
    LOG.parent.mkdir(parents=True, exist_ok=True)
    LOG.write_text(json.dumps(log, indent=2))
    svc.files().update(fileId=clip["id"], addParents=posted, removeParents=approved, fields="id").execute()
    local.unlink(missing_ok=True)
    return 1


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("auth")
    a.add_argument("--code")
    sub.add_parser("upload")
    args = ap.parse_args()
    if args.cmd == "auth":
        auth(args.code)
    else:
        sys.exit(0 if run_upload() >= 0 else 1)
