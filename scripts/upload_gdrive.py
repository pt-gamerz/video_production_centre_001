#!/usr/bin/env python3
"""Upload rendered output files to Google Drive 03_Ready_for_Review via OAuth2 refresh token."""

import json
import mimetypes
import os
from pathlib import Path
import requests

REVIEW_FOLDER_ID = "1U0MxR6wzglQ5G_LTiPLY2D3LzaeTHPOe"
OUTPUT_DIR = Path(__file__).resolve().parent.parent / "output"


def get_access_token(client_id: str, client_secret: str, refresh_token: str) -> str:
    r = requests.post(
        "https://oauth2.googleapis.com/token",
        data={
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        },
        timeout=20,
    )
    if r.status_code != 200:
        raise RuntimeError(f"Google OAuth token refresh failed ({r.status_code}): {r.text[:250]}")
    return r.json()["access_token"]


def upload_file(access_token: str, local_path: Path, folder_id: str) -> dict:
    mime_type, _ = mimetypes.guess_type(str(local_path))
    mime_type = mime_type or "application/octet-stream"
    metadata = {"name": local_path.name, "parents": [folder_id]}

    init = requests.post(
        "https://www.googleapis.com/upload/drive/v3/files?uploadType=resumable",
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json; charset=UTF-8",
            "X-Upload-Content-Type": mime_type,
            "X-Upload-Content-Length": str(local_path.stat().st_size),
        },
        data=json.dumps(metadata),
        timeout=30,
    )
    if init.status_code not in (200, 201):
        raise RuntimeError(f"Drive resumable init failed ({init.status_code}): {init.text[:250]}")

    upload_url = init.headers["Location"]
    with open(local_path, "rb") as f:
        up = requests.put(
            upload_url,
            headers={"Content-Type": mime_type},
            data=f,
            timeout=300,
        )
    if up.status_code not in (200, 201):
        raise RuntimeError(f"Drive upload failed ({up.status_code}): {up.text[:250]}")
    return up.json()


def main():
    cid = os.environ.get("GDRIVE_CLIENT_ID", "").strip()
    csec = os.environ.get("GDRIVE_CLIENT_SECRET", "").strip()
    rtok = os.environ.get("GDRIVE_REFRESH_TOKEN", "").strip()

    if not (cid and csec and rtok):
        print("[gdrive] Skipping CI upload: GDRIVE_REFRESH_TOKEN is not configured yet. Output remains in GitHub Actions artifacts.")
        return

    token = get_access_token(cid, csec, rtok)
    for fname in ["watch-later-graveyard.mp4", "qa_report.json", "attribution_manifest.json"]:
        p = OUTPUT_DIR / fname
        if p.exists():
            res = upload_file(token, p, REVIEW_FOLDER_ID)
            print(f"[gdrive] Uploaded {fname} -> id={res.get('id')}")


if __name__ == "__main__":
    main()
