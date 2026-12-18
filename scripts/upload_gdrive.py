#!/usr/bin/env python3
"""Upload rendered output files into Google Drive 03_Ready_for_Review using chunked resumable uploads."""

import json
import mimetypes
import os
import sys
import time
from pathlib import Path
import requests

FACTORY_ROOT_ID = "1aUVM0yK03g-aPwl0iNSuTama8M_4LszJ"
REVIEW_ROOT_ID = "1U0MxR6wzglQ5G_LTiPLY2D3LzaeTHPOe"
ROOT = Path(__file__).resolve().parent.parent
OUTPUT_DIR = ROOT / "output"
CHUNK_SIZE = 32 * 1024 * 1024  # 32 MB (multiple of 256 KB required by Drive resumable API)


def get_access_token(client_id: str, client_secret: str, refresh_token: str) -> str:
    r = requests.post(
        "https://oauth2.googleapis.com/token",
        data={
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        },
        timeout=25,
    )
    if r.status_code != 200:
        raise RuntimeError(f"Google OAuth token refresh failed ({r.status_code}): {r.text[:250]}")
    return r.json()["access_token"]


def get_or_create_folder(token: str, name: str, parent_id: str) -> str:
    safe_name = name.replace("'", "\\'")
    q = f"name='{safe_name}' and '{parent_id}' in parents and mimeType='application/vnd.google-apps.folder' and trashed=false"
    r = requests.get(
        "https://www.googleapis.com/drive/v3/files",
        headers={"Authorization": f"Bearer {token}"},
        params={"q": q, "fields": "files(id,name)"},
        timeout=25,
    )
    r.raise_for_status()
    files = r.json().get("files", [])
    if files:
        return files[0]["id"]

    cr = requests.post(
        "https://www.googleapis.com/drive/v3/files",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        json={"name": name, "mimeType": "application/vnd.google-apps.folder", "parents": [parent_id]},
        timeout=25,
    )
    cr.raise_for_status()
    return cr.json()["id"]


def upload_file(access_token: str, local_path: Path, folder_id: str) -> dict:
    mime_type, _ = mimetypes.guess_type(str(local_path))
    mime_type = mime_type or "application/octet-stream"
    file_size = local_path.stat().st_size
    if file_size == 0:
        local_path.write_text("(empty log)\n", encoding="utf-8")
        file_size = local_path.stat().st_size
    metadata = {"name": local_path.name, "parents": [folder_id]}

    init = requests.post(
        "https://www.googleapis.com/upload/drive/v3/files?uploadType=resumable",
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json; charset=UTF-8",
            "X-Upload-Content-Type": mime_type,
            "X-Upload-Content-Length": str(file_size),
        },
        data=json.dumps(metadata),
        timeout=30,
    )
    if init.status_code not in (200, 201):
        raise RuntimeError(f"Drive resumable init failed ({init.status_code}): {init.text[:250]}")

    upload_uri = init.headers["Location"]
    if file_size <= CHUNK_SIZE:
        with open(local_path, "rb") as f:
            up = requests.put(upload_uri, headers={"Content-Type": mime_type}, data=f, timeout=180)
        if up.status_code not in (200, 201):
            raise RuntimeError(f"Drive upload failed ({up.status_code}): {up.text[:250]}")
        return up.json()

    offset = 0
    with open(local_path, "rb") as f:
        while offset < file_size:
            chunk = f.read(CHUNK_SIZE)
            end = offset + len(chunk) - 1
            headers = {
                "Content-Type": mime_type,
                "Content-Length": str(len(chunk)),
                "Content-Range": f"bytes {offset}-{end}/{file_size}",
            }
            for attempt in range(4):
                up = requests.put(upload_uri, headers=headers, data=chunk, timeout=180)
                if up.status_code in (200, 201):
                    return up.json()
                if up.status_code == 308:
                    break
                if attempt == 3:
                    raise RuntimeError(f"Drive chunk upload failed at byte {offset} ({up.status_code}): {up.text[:250]}")
                time.sleep(2 * (attempt + 1))
            offset += len(chunk)
            print(f"[gdrive] {local_path.name}: {offset}/{file_size} bytes uploaded", flush=True)

    raise RuntimeError(f"Upload loop completed without final JSON response for {local_path.name}")


def main():
    cid = os.environ.get("GDRIVE_CLIENT_ID", "").strip()
    csec = os.environ.get("GDRIVE_CLIENT_SECRET", "").strip()
    rtok = os.environ.get("GDRIVE_REFRESH_TOKEN", "").strip()
    if not (cid and csec and rtok):
        print("[gdrive] Skipping CI upload: GDRIVE_REFRESH_TOKEN not configured.")
        return

    args = sys.argv[1:]
    debug_mode = "--debug" in args
    pos_args = [a for a in args if not a.startswith("--")]
    manifest_path = Path(pos_args[0]) if pos_args else ROOT / "manifests" / "watch-later-graveyard.json"
    if not manifest_path.is_absolute():
        manifest_path = ROOT / manifest_path
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    token = get_access_token(cid, csec, rtok)

    if debug_mode:
        log_dir_id = get_or_create_folder(token, "04_Pipeline_Logs", FACTORY_ROOT_ID)
        for fname in ["debug_status.json", "error_trace.json", "runner_tail.log"]:
            p = OUTPUT_DIR / fname
            if p.exists():
                res = upload_file(token, p, log_dir_id)
                print(f"[gdrive-debug] Uploaded {fname} -> id={res.get('id')}", flush=True)
        return

    project_folder = manifest.get("project_folder", manifest["title"])
    version_folder = manifest.get("version_folder", "Latest")
    video_name = manifest.get("output_filename", f"{manifest['id']}.mp4")

    proj_id = get_or_create_folder(token, project_folder, REVIEW_ROOT_ID)
    ver_id = get_or_create_folder(token, version_folder, proj_id)
    print(f"[gdrive] Target folder: 03_Ready_for_Review/{project_folder}/{version_folder} (id={ver_id})", flush=True)

    for fname in [video_name, "thumbnail_720p.png", "qa_report.json", "attribution_manifest.json", "timeline.json"]:
        p = OUTPUT_DIR / fname
        if p.exists():
            res = upload_file(token, p, ver_id)
            print(f"[gdrive] Uploaded {fname} -> id={res.get('id')}", flush=True)


if __name__ == "__main__":
    main()
