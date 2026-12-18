#!/usr/bin/env python3
"""Option B Automated Skillify App Screen Capture -> Local + Drive (Skillify App Screens)."""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
import requests

APP_SCREENS_DRIVE_FOLDER_ID = "1AbKCkkKPILz7omvTqxSG3gp04ZuQ4tEC"
ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUT = ROOT / "assets" / "captured_screens"


def get_drive_token() -> str | None:
    cid = os.environ.get("GDRIVE_CLIENT_ID", "").strip()
    csec = os.environ.get("GDRIVE_CLIENT_SECRET", "").strip()
    rtok = os.environ.get("GDRIVE_REFRESH_TOKEN", "").strip()
    if not (cid and csec and rtok):
        return None
    r = requests.post(
        "https://oauth2.googleapis.com/token",
        data={"client_id": cid, "client_secret": csec, "refresh_token": rtok, "grant_type": "refresh_token"},
        timeout=20,
    )
    r.raise_for_status()
    return r.json()["access_token"]


def upload_png(token: str, path: Path, folder_id: str) -> dict:
    init = requests.post(
        "https://www.googleapis.com/upload/drive/v3/files?uploadType=resumable",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json; charset=UTF-8",
            "X-Upload-Content-Type": "image/png",
            "X-Upload-Content-Length": str(path.stat().st_size),
        },
        data=json.dumps({"name": path.name, "parents": [folder_id]}),
        timeout=20,
    )
    init.raise_for_status()
    up = requests.put(init.headers["Location"], headers={"Content-Type": "image/png"}, data=path.read_bytes(), timeout=60)
    up.raise_for_status()
    return up.json()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default=os.environ.get("SKILLIFY_APP_URL", ""))
    parser.add_argument("--out-dir", default=str(DEFAULT_OUT))
    args = parser.parse_args()
    url = args.url.strip()
    if not url:
        print("[capture] SKILLIFY_APP_URL not set; skipping automated app capture.", flush=True)
        return 0

    from playwright.sync_api import sync_playwright

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    email = os.environ.get("SKILLIFY_DEMO_EMAIL", "")
    password = os.environ.get("SKILLIFY_DEMO_PASSWORD", "")

    saved = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        for label, vw, vh in [("desktop_16x9", 1920, 1080), ("mobile_9x16", 1080, 1920)]:
            page = browser.new_page(viewport={"width": vw, "height": vh}, device_scale_factor=1)
            page.goto(url, wait_until="networkidle", timeout=45000)
            page.evaluate("() => document.fonts.ready")
            if email and password:
                e_in = page.locator("input[type='email'], input[name*='email']").first
                p_in = page.locator("input[type='password']").first
                if e_in.count() > 0 and p_in.count() > 0:
                    e_in.fill(email)
                    p_in.fill(password)
                    sub = page.locator("button[type='submit']").first
                    if sub.count() > 0:
                        sub.click()
                        page.wait_for_load_state("networkidle", timeout=30000)
            out_png = out_dir / f"skillify_{label}_{stamp}.png"
            page.screenshot(path=str(out_png), full_page=False)
            saved.append(out_png)
            page.close()
        browser.close()

    token = get_drive_token()
    if token:
        for path in saved:
            res = upload_png(token, path, APP_SCREENS_DRIVE_FOLDER_ID)
            print(f"[capture] Uploaded {path.name} -> Drive {res.get('id')}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
