#!/usr/bin/env python3
"""
Skillify Long-Form Documentary Video Production Engine (16:9, 60 FPS, 1920x1080)
- Single cohesive voice across all beats (ElevenLabs only if full quota fits; else edge-tts)
- Multi-track BGM chapters with crossfades + strict narration ducking (<= 0.092 under VO)
- Decoupled periodic 12.0s Living BG + greedy load-balanced sparse foreground keyframes (5x faster, zero Chromium /dev/shm bloat)
- Unique unwatermarked Pexels/Pixabay 16:9 stock clips with continuous motion & 0.45s-delayed HUD overlays
- Word-synced transparent caption strips + custom 1280x720 thumbnail_720p.png + ffprobe/freezedetect QA
"""

from __future__ import annotations

import asyncio
import base64
from concurrent.futures import ProcessPoolExecutor
import functools
import http.server
import json
import math
import multiprocessing
import os
import re
import shutil
import socketserver
import struct
import subprocess
import sys
import threading
import time
import traceback
import wave
import zipfile
from pathlib import Path

import requests
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
ASSETS_FONTS = ROOT / "assets" / "fonts"
OUTPUT_DIR = ROOT / "output"
CHROMIUM_ARGS = ["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"]

FONT_URLS = {
    "Poppins-Medium.ttf": "https://github.com/google/fonts/raw/main/ofl/poppins/Poppins-Medium.ttf",
    "Poppins-SemiBold.ttf": "https://github.com/google/fonts/raw/main/ofl/poppins/Poppins-SemiBold.ttf",
    "Poppins-Bold.ttf": "https://github.com/google/fonts/raw/main/ofl/poppins/Poppins-Bold.ttf",
    "Poppins-ExtraBold.ttf": "https://github.com/google/fonts/raw/main/ofl/poppins/Poppins-ExtraBold.ttf",
    "Poppins-Black.ttf": "https://github.com/google/fonts/raw/main/ofl/poppins/Poppins-Black.ttf",
}


def run_cmd(cmd: list[str], check: bool = True) -> subprocess.CompletedProcess:
    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if check and res.returncode != 0:
        raise RuntimeError(f"Command failed ({res.returncode}): {' '.join(cmd)}\n{res.stderr[-2000:]}")
    return res


def probe_duration(media_path: Path) -> float:
    res = run_cmd([
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", str(media_path),
    ])
    return float(res.stdout.strip())


def probe_audio_mean_volume(media_path: Path, t_start: float = 0.0, t_dur: float = 60.0) -> float:
    res = run_cmd([
        "ffmpeg", "-ss", f"{t_start:.3f}", "-t", f"{t_dur:.3f}", "-i", str(media_path),
        "-af", "volumedetect", "-f", "null", "-",
    ], check=False)
    m = re.search(r"mean_volume:\s*([-\d.]+)\s*dB", res.stderr)
    return float(m.group(1)) if m else -99.0


def write_status(stage: str, start_ts: float, **extra) -> None:
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    disk = shutil.disk_usage(OUTPUT_DIR)
    payload = {
        "stage": stage,
        "elapsed_sec": round(time.time() - start_ts, 1),
        "free_disk_gb": round(disk.free / (1024 ** 3), 2),
        **extra,
    }
    (OUTPUT_DIR / "debug_status.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print(f"[status] {stage} ({payload['elapsed_sec']}s, free={payload['free_disk_gb']}GB)", flush=True)


def ensure_fonts() -> None:
    ASSETS_FONTS.mkdir(parents=True, exist_ok=True)
    for fname, url in FONT_URLS.items():
        dst = ASSETS_FONTS / fname
        if dst.exists() and dst.stat().st_size > 10_000:
            continue
        r = requests.get(url, timeout=25)
        if r.status_code == 200 and len(r.content) > 10_000:
            dst.write_bytes(r.content)
            print(f"[fonts] Downloaded {fname}", flush=True)


def get_drive_access_token() -> str:
    cid = os.environ.get("GDRIVE_CLIENT_ID", "").strip()
    csec = os.environ.get("GDRIVE_CLIENT_SECRET", "").strip()
    rtok = os.environ.get("GDRIVE_REFRESH_TOKEN", "").strip()
    if not (cid and csec and rtok):
        raise RuntimeError("GDRIVE_CLIENT_ID / GDRIVE_CLIENT_SECRET / GDRIVE_REFRESH_TOKEN required.")
    r = requests.post(
        "https://oauth2.googleapis.com/token",
        data={"client_id": cid, "client_secret": csec, "refresh_token": rtok, "grant_type": "refresh_token"},
        timeout=25,
    )
    if r.status_code != 200:
        raise RuntimeError(f"Drive OAuth failed ({r.status_code}): {r.text[:250]}")
    return r.json()["access_token"]


def download_drive_file(token: str, file_id: str, dst: Path) -> None:
    r = requests.get(
        f"https://www.googleapis.com/drive/v3/files/{file_id}?alt=media",
        headers={"Authorization": f"Bearer {token}"},
        timeout=90,
    )
    if r.status_code != 200 or len(r.content) < 500:
        raise RuntimeError(f"Failed downloading Drive asset {file_id}: HTTP {r.status_code}")
    dst.write_bytes(r.content)


def write_wav_mono(path: Path, samples: list[float], sr: int = 48000) -> None:
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        raw = bytearray()
        for s in samples:
            val = max(-32767, min(32767, int(s * 32767.0)))
            raw.extend(struct.pack("<h", val))
        wf.writeframes(bytes(raw))


def generate_sfx_bank(work_dir: Path) -> dict[str, Path]:
    """Generate clean UI & documentary SFX (zero anime shine effects)."""
    sr = 48000

    n_bloop = int(0.085 * sr)
    bloop, phase = [], 0.0
    for k in range(n_bloop):
        u = k / n_bloop
        freq = 280.0 + 380.0 * math.sin(math.pi * min(1.0, u * 1.15))
        phase += 2.0 * math.pi * freq / sr
        env = min(1.0, u / 0.08) * math.exp(-5.2 * u)
        bloop.append(0.65 * env * (0.8 * math.sin(phase) + 0.2 * math.sin(2.0 * phase)))
    bloop_p = work_dir / "sfx_bloop.wav"
    write_wav_mono(bloop_p, bloop, sr)

    n_pop = int(0.060 * sr)
    pop, phase = [], 0.0
    for k in range(n_pop):
        u = k / n_pop
        freq = 480.0 - 240.0 * u
        phase += 2.0 * math.pi * freq / sr
        env = min(1.0, u / 0.06) * math.exp(-7.0 * u)
        pop.append(0.60 * env * math.sin(phase))
    pop_p = work_dir / "sfx_pop.wav"
    write_wav_mono(pop_p, pop, sr)

    n_imp = int(0.28 * sr)
    imp, phase = [], 0.0
    for k in range(n_imp):
        u = k / n_imp
        freq = 92.0 - 48.0 * (u ** 0.7)
        phase += 2.0 * math.pi * freq / sr
        env = min(1.0, u / 0.04) * math.exp(-4.8 * u)
        imp.append(0.75 * env * math.sin(phase))
    imp_p = work_dir / "sfx_impact.wav"
    write_wav_mono(imp_p, imp, sr)

    n_riser = int(0.85 * sr)
    riser, phase = [], 0.0
    for k in range(n_riser):
        u = k / n_riser
        freq = 120.0 + 180.0 * (u ** 1.4)
        phase += 2.0 * math.pi * freq / sr
        env = (u ** 1.3) * math.sin(math.pi * min(1.0, u * 0.96))
        riser.append(0.45 * env * (0.75 * math.sin(phase) + 0.25 * math.sin(phase * 1.5)))
    riser_p = work_dir / "sfx_riser.wav"
    write_wav_mono(riser_p, riser, sr)

    return {"bloop": bloop_p, "pop": pop_p, "impact": imp_p, "riser": riser_p}


def prepare_assets(manifest: dict, work_dir: Path) -> dict:
    assets_cfg = manifest.get("drive_assets") or {}
    token = get_drive_access_token()

    logo_path = work_dir / "skillify-wordmark.png"
    bgm_default = work_dir / "bgm_beast_mode.mp3"
    sfx_zip = work_dir / "sfx_pack.zip"

    download_drive_file(token, assets_cfg["wordmark_id"], logo_path)
    download_drive_file(token, assets_cfg["bgm_id"], bgm_default)
    download_drive_file(token, assets_cfg["sfx_zip_id"], sfx_zip)
    with zipfile.ZipFile(sfx_zip, "r") as z:
        z.extractall(work_dir)
    sfx_zip.unlink(missing_ok=True)

    extra_files = {}
    for fname, fid in (assets_cfg.get("extra_drive_files") or {}).items():
        dst = work_dir / fname
        download_drive_file(token, fid, dst)
        extra_files[fname] = dst
        print(f"[assets] Drive -> {fname} ({dst.stat().st_size} B)", flush=True)

    for fname, url in (assets_cfg.get("extra_http_files") or {}).items():
        dst = work_dir / fname
        downloaded = False
        for attempt in range(3):
            try:
                r = requests.get(url, timeout=45)
                if r.status_code == 200 and len(r.content) > 50_000:
                    dst.write_bytes(r.content)
                    extra_files[fname] = dst
                    downloaded = True
                    print(f"[assets] HTTP -> {fname} ({dst.stat().st_size} B)", flush=True)
                    break
            except Exception as exc:
                print(f"[assets] Retry {attempt + 1} for {fname}: {exc}", flush=True)
                time.sleep(1.5)
        if not downloaded:
            fallback = extra_files.get("bgm_ambient.mp3") or bgm_default
            shutil.copy2(fallback, dst)
            extra_files[fname] = dst

    probe = run_cmd(["ffprobe", "-v", "error", "-show_entries", "stream=width,height", "-of", "json", str(logo_path)])
    stream = json.loads(probe.stdout)["streams"][0]
    assert stream["width"] > 0 and stream["height"] > 0, f"Invalid logo PNG: {stream}"

    sfx = generate_sfx_bank(work_dir)
    sfx["whoosh"] = work_dir / "sfx_whoosh.mp3"
    sfx["click"] = work_dir / "sfx_click.mp3"

    return {
        "logo": logo_path,
        "bgm_files": {"bgm_beast_mode.mp3": bgm_default, **extra_files},
        "screens": {
            "screen_1": extra_files.get("screen_1.webp"),
            "screen_2": extra_files.get("screen_2.webp"),
            "screen_5": extra_files.get("screen_5.webp"),
        },
        "sfx": sfx,
    }


def alignment_to_words(alignment: dict) -> list[dict]:
    chars = alignment.get("characters") or []
    starts = alignment.get("character_start_times_seconds") or []
    ends = alignment.get("character_end_times_seconds") or []
    words, buf, w_start, w_end = [], [], None, None
    for ch, s, e in zip(chars, starts, ends):
        if ch.isspace():
            if buf:
                words.append({"word": "".join(buf), "start": w_start, "end": w_end})
                buf, w_start, w_end = [], None, None
        else:
            if w_start is None:
                w_start = float(s)
            w_end = float(e)
            buf.append(ch)
    if buf:
        words.append({"word": "".join(buf), "start": w_start, "end": w_end})
    return words


def synthesize_voiceover(manifest: dict, work_dir: Path) -> tuple[list[dict], str]:
    vo_cfg = manifest["voiceover"]
    beats = vo_cfg["beats"]
    total_chars = sum(len(b["text"]) for b in beats)
    api_key = os.environ.get("ELEVEN_LABS_API", "").strip()

    use_eleven = False
    if api_key:
        try:
            sub = requests.get("https://api.elevenlabs.io/v1/user/subscription", headers={"xi-api-key": api_key}, timeout=15)
            if sub.status_code == 200:
                info = sub.json()
                rem = int(info.get("character_limit", 0)) - int(info.get("character_count", 0))
                print(f"[tts] ElevenLabs remaining quota: {rem} chars (script needs {total_chars})", flush=True)
                if rem >= total_chars + 500:
                    use_eleven = True
        except Exception as exc:
            print(f"[tts] ElevenLabs quota check error ({exc}); using edge-tts", flush=True)

    if use_eleven:
        try:
            headers = {"xi-api-key": api_key}
            vr = requests.get("https://api.elevenlabs.io/v1/voices", headers=headers, timeout=20)
            vr.raise_for_status()
            voices = vr.json().get("voices", [])
            premade = [v for v in voices if v.get("category") == "premade"] or voices
            prefs = vo_cfg.get("preferred_voices", ["Charlie", "Liam", "Adam"])
            chosen = next((v for p in prefs for v in premade if v.get("name", "").lower().startswith(p.lower())), premade[0])
            vid = chosen["voice_id"]
            vname = chosen.get("name", vid)
            spd = float(vo_cfg.get("elevenlabs_speed", 1.02))
            results = []
            for idx, beat in enumerate(beats):
                payload = {
                    "text": beat["text"],
                    "model_id": "eleven_multilingual_v2",
                    "voice_settings": {"stability": 0.44, "similarity_boost": 0.78, "style": 0.28, "speed": spd},
                }
                if idx > 0:
                    payload["previous_text"] = beats[idx - 1]["text"]
                if idx + 1 < len(beats):
                    payload["next_text"] = beats[idx + 1]["text"]
                r = requests.post(
                    f"https://api.elevenlabs.io/v1/text-to-speech/{vid}/with-timestamps",
                    headers={**headers, "Content-Type": "application/json"},
                    json=payload,
                    timeout=60,
                )
                r.raise_for_status()
                data = r.json()
                mp3_path = work_dir / f"beat_{idx}.mp3"
                mp3_path.write_bytes(base64.b64decode(data["audio_base64"]))
                results.append({
                    "audio": str(mp3_path),
                    "audio_dur": probe_duration(mp3_path),
                    "words": alignment_to_words(data.get("alignment") or {}),
                })
            return results, f"elevenlabs:{vname}"
        except Exception as exc:
            print(f"[tts] ElevenLabs failed mid-flight ({exc}); switching to edge-tts", flush=True)

    edge_voice = vo_cfg.get("edge_voice", "en-US-AndrewMultilingualNeural")
    edge_rate = vo_cfg.get("edge_rate", "+2%")

    async def _synth_one(text: str, out_mp3: Path) -> list[dict]:
        import edge_tts
        comm = edge_tts.Communicate(text, voice=edge_voice, rate=edge_rate, boundary="WordBoundary")
        words = []
        with open(out_mp3, "wb") as f:
            async for chunk in comm.stream():
                if chunk["type"] == "audio":
                    f.write(chunk["data"])
                elif chunk["type"] == "WordBoundary":
                    s = chunk["offset"] / 10_000_000.0
                    d = chunk["duration"] / 10_000_000.0
                    words.append({"word": chunk["text"], "start": s, "end": s + d})
        return words

    results = []
    for idx, beat in enumerate(beats):
        mp3_path = work_dir / f"beat_{idx}.mp3"
        last_err = None
        for attempt in range(4):
            try:
                words = asyncio.run(_synth_one(beat["text"], mp3_path))
                if mp3_path.exists() and mp3_path.stat().st_size > 2000 and len(words) > 0:
                    last_err = None
                    break
            except Exception as exc:
                last_err = exc
                time.sleep(1.5 * (attempt + 1))
        if last_err is not None:
            raise RuntimeError(f"edge-tts failed on beat {idx}: {last_err}")
        dur = probe_duration(mp3_path)
        results.append({"audio": str(mp3_path), "audio_dur": dur, "words": words})
        print(f"[tts] Beat {idx:02d} ({beat['id']}): {dur:.2f}s, {len(words)} words", flush=True)

    return results, f"edge-tts:{edge_voice}({edge_rate})"


def find_word_start(words: list[dict], needle: str, fallback: float, global_key: str = "start") -> float:
    clean = needle.lower()
    for w in words:
        if clean in "".join(ch for ch in w["word"].lower() if ch.isalnum()):
            return float(w[global_key])
    return fallback


def fetch_stock_clip_landscape(queries: list[str], out_raw: Path, used_ids: set[str]) -> dict:
    pexels_key = os.environ.get("PEXELS_API_KEY", "").strip()
    pixabay_key = os.environ.get("PIXABAY_API_KEY", "").strip()

    if pexels_key:
        for q in queries:
            try:
                r = requests.get(
                    "https://api.pexels.com/videos/search",
                    headers={"Authorization": pexels_key},
                    params={"query": q, "orientation": "landscape", "per_page": 20},
                    timeout=25,
                )
                if r.status_code == 200:
                    for v in r.json().get("videos", []):
                        vid_key = f"pexels:{v.get('id')}"
                        if vid_key in used_ids or (v.get("duration") or 0) < 4:
                            continue
                        files = [
                            vf for vf in v.get("video_files", [])
                            if vf.get("file_type") == "video/mp4"
                            and (vf.get("width") or 0) >= 1280
                            and (vf.get("width") or 0) > (vf.get("height") or 0)
                        ]
                        if not files:
                            continue
                        files.sort(key=lambda x: abs((x.get("width") or 0) - 1920))
                        dl = requests.get(files[0]["link"], timeout=90)
                        if dl.status_code == 200 and len(dl.content) > 150_000:
                            out_raw.write_bytes(dl.content)
                            used_ids.add(vid_key)
                            return {
                                "provider": "Pexels",
                                "video_id": v.get("id"),
                                "page_url": v.get("url"),
                                "creator": (v.get("user") or {}).get("name"),
                                "width": files[0].get("width"),
                                "height": files[0].get("height"),
                                "license": "Pexels Free License (unwatermarked, commercial use permitted)",
                                "query": q,
                            }
            except Exception as exc:
                print(f"[stock] Pexels '{q}' failed: {exc}", flush=True)

    if pixabay_key:
        for q in queries:
            try:
                r = requests.get("https://pixabay.com/api/videos/", params={"key": pixabay_key, "q": q, "per_page": 20}, timeout=25)
                if r.status_code == 200:
                    for hit in r.json().get("hits", []):
                        vid_key = f"pixabay:{hit.get('id')}"
                        if vid_key in used_ids or (hit.get("duration") or 0) < 4:
                            continue
                        vids = hit.get("videos") or {}
                        chosen = vids.get("large") or vids.get("medium")
                        if (
                            chosen
                            and chosen.get("url")
                            and (chosen.get("width") or 0) >= 1280
                            and (chosen.get("width") or 0) > (chosen.get("height") or 0)
                        ):
                            dl = requests.get(chosen["url"], timeout=90)
                            if dl.status_code == 200 and len(dl.content) > 150_000:
                                out_raw.write_bytes(dl.content)
                                used_ids.add(vid_key)
                                return {
                                    "provider": "Pixabay",
                                    "video_id": hit.get("id"),
                                    "page_url": hit.get("pageURL"),
                                    "creator": hit.get("user"),
                                    "width": chosen.get("width"),
                                    "height": chosen.get("height"),
                                    "license": "Pixabay Content License (unwatermarked, commercial use permitted)",
                                    "query": q,
                                }
            except Exception as exc:
                print(f"[stock] Pixabay '{q}' failed: {exc}", flush=True)

    raise RuntimeError(f"Could not fetch unique landscape stock clip for {queries}")


def build_master_audio(manifest: dict, beat_results: list[dict], timeline: dict, assets: dict, work_dir: Path) -> tuple[Path, dict]:
    total_dur = timeline["total_duration"]
    beats = timeline["beats"]
    beat_by_id = {b["id"]: b for b in beats}
    last_spoken_end = max((w["end"] for w in beats[-1]["words"]), default=max(0.0, total_dur - 2.4))
    lift_at = min(total_dur - 0.8, last_spoken_end + 0.08)

    vo_inputs, vo_filters, vo_labels = [], [], []
    for idx, (br, b) in enumerate(zip(beat_results, beats)):
        vo_inputs.extend(["-i", br["audio"]])
        delay_ms = int(round(b["start"] * 1000))
        lbl = f"vo{idx}"
        vo_filters.append(f"[{idx}:a]aformat=sample_rates=48000:channel_layouts=stereo,volume=1.35,adelay={delay_ms}|{delay_ms}[{lbl}]")
        vo_labels.append(f"[{lbl}]")
    vo_fc = ";".join(vo_filters) + f";{''.join(vo_labels)}amix=inputs={len(vo_labels)}:duration=longest:normalize=0,apad=whole_dur={total_dur:.3f}[vostem]"
    vo_stem = work_dir / "vo_stem.wav"
    run_cmd(["ffmpeg", "-y", *vo_inputs, "-filter_complex", vo_fc, "-map", "[vostem]", "-t", f"{total_dur:.3f}", str(vo_stem)])

    chapters = manifest.get("bgm_chapters") or []
    bgm_norm_files = []
    for c_idx, ch in enumerate(chapters):
        t_start = beat_by_id[ch["start_beat"]]["start"]
        t_end = beat_by_id[chapters[c_idx + 1]["start_beat"]]["start"] if c_idx + 1 < len(chapters) else total_dur
        seg_len = max(1.0, (t_end - t_start) + (1.2 if c_idx + 1 < len(chapters) else 0.0))
        src_p = assets["bgm_files"][ch["file"]]
        ch_wav = work_dir / f"bgm_ch_{c_idx}.wav"
        mult = float(ch.get("vol_mult", 1.0))
        fade_in = "afade=t=in:st=0:d=0.6," if c_idx == 0 else "afade=t=in:st=0:d=1.2,"
        fade_out = f"afade=t=out:st={max(0.0, seg_len - 1.2):.3f}:d=1.2," if c_idx + 1 < len(chapters) else f"afade=t=out:st={max(0.0, seg_len - 0.75):.3f}:d=0.75,"
        run_cmd([
            "ffmpeg", "-y", "-stream_loop", "-1", "-i", str(src_p), "-t", f"{seg_len:.3f}",
            "-af", f"aformat=sample_rates=48000:channel_layouts=stereo,loudnorm=I=-19:TP=-2:LRA=10,volume={mult:.3f},{fade_in}{fade_out}atrim=0:{seg_len:.3f}",
            str(ch_wav),
        ])
        bgm_norm_files.append((ch_wav, t_start))

    bgm_inputs, bgm_filters, bgm_labels = [], [], []
    for idx, (cw, t_s) in enumerate(bgm_norm_files):
        bgm_inputs.extend(["-i", str(cw)])
        delay_ms = int(round(t_s * 1000))
        lbl = f"bg{idx}"
        bgm_filters.append(f"[{idx}:a]adelay={delay_ms}|{delay_ms}[{lbl}]")
        bgm_labels.append(f"[{lbl}]")

    duck_vol = float(manifest.get("bgm_narration_vol", 0.092))
    outro_vol = float(manifest.get("bgm_outro_vol", 0.22))
    env_expr = f"if(lt(t,{lift_at:.3f}),{duck_vol:.4f},min({outro_vol:.4f},{duck_vol:.4f}+({outro_vol - duck_vol:.4f})*min(1,(t-{lift_at:.3f})/0.65)))"
    bgm_fc = ";".join(bgm_filters) + f";{''.join(bgm_labels)}amix=inputs={len(bgm_labels)}:duration=longest:normalize=0,volume='{env_expr}':eval=frame,apad=whole_dur={total_dur:.3f}[bgmstem]"
    bgm_stem = work_dir / "bgm_stem.wav"
    run_cmd(["ffmpeg", "-y", *bgm_inputs, "-filter_complex", bgm_fc, "-map", "[bgmstem]", "-t", f"{total_dur:.3f}", str(bgm_stem)])

    sfx_inputs = ["-f", "lavfi", "-i", f"anullsrc=r=48000:cl=stereo:d={total_dur:.3f}"]
    sfx_filters, sfx_labels, s_idx = [], ["[0:a]"], 1
    for cue in manifest.get("sfx_cues") or []:
        b = beat_by_id.get(cue["beat_id"])
        if not b:
            continue
        base_t = find_word_start(b["words"], cue["word"], b["start"] + 1.0, global_key="start") if "word" in cue else b["start"]
        t_at = max(0.0, min(total_dur - 0.1, base_t + float(cue.get("offset", 0.0))))
        s_path = assets["sfx"].get(cue["sfx"])
        if not s_path or not s_path.exists():
            continue
        sfx_inputs.extend(["-i", str(s_path)])
        delay_ms = int(round(t_at * 1000))
        trim_d = float(cue.get("trim", 0.40))
        vol = float(cue.get("volume", 0.50))
        lbl = f"sf{s_idx}"
        sfx_filters.append(f"[{s_idx}:a]atrim=0:{trim_d:.3f},aformat=sample_rates=48000:channel_layouts=stereo,volume={vol:.3f},adelay={delay_ms}|{delay_ms}[{lbl}]")
        sfx_labels.append(f"[{lbl}]")
        s_idx += 1

    sfx_stem = work_dir / "sfx_stem.wav"
    prefix_sfx = (";".join(sfx_filters) + ";") if sfx_filters else ""
    sfx_fc = prefix_sfx + f"{''.join(sfx_labels)}amix=inputs={len(sfx_labels)}:duration=first:normalize=0[sfxstem]"
    run_cmd(["ffmpeg", "-y", *sfx_inputs, "-filter_complex", sfx_fc, "-map", "[sfxstem]", "-t", f"{total_dur:.3f}", str(sfx_stem)])

    probe_s = 5.0 if lift_at > 10.0 else 0.5
    probe_d = max(1.0, min(120.0, lift_at - probe_s - 0.3))
    vo_db = probe_audio_mean_volume(vo_stem, probe_s, probe_d)
    bgm_db = probe_audio_mean_volume(bgm_stem, probe_s, probe_d)
    print(f"[audio-qa] Mean VO: {vo_db:.1f} dB | Mean BGM under narration: {bgm_db:.1f} dB (sep={vo_db - bgm_db:.1f} dB)", flush=True)

    master_wav = work_dir / "master_audio.wav"
    run_cmd([
        "ffmpeg", "-y", "-i", str(vo_stem), "-i", str(bgm_stem), "-i", str(sfx_stem),
        "-filter_complex", "[0:a][1:a][2:a]amix=inputs=3:duration=first:normalize=0,loudnorm=I=-14:TP=-1.5:LRA=9[outa]",
        "-map", "[outa]", "-t", f"{total_dur:.3f}", str(master_wav),
    ])

    for p_rm in [vo_stem, bgm_stem, sfx_stem, *(cw for cw, _ in bgm_norm_files)]:
        p_rm.unlink(missing_ok=True)
    for br in beat_results:
        Path(br["audio"]).unlink(missing_ok=True)

    return master_wav, {"vo_mean_db": vo_db, "bgm_narration_mean_db": bgm_db, "separation_db": round(vo_db - bgm_db, 2)}


def render_bg_chunk_worker(args: tuple) -> tuple[int, str]:
    """Render one shard of the 12.0s periodic living background."""
    chunk_idx, port, template_url, start_f, end_f, out_path_str, width, height, fps = args
    n_frames = end_f - start_f
    out_path = Path(out_path_str)
    log_p = out_path.with_suffix(".ffmpeg.log")
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, args=CHROMIUM_ARGS)
        page = browser.new_page(viewport={"width": width, "height": height}, device_scale_factor=1)
        page.goto(f"http://127.0.0.1:{port}{template_url}", wait_until="networkidle")
        page.evaluate("() => window.initConfig({mode: 'bg'})")
        cdp = page.context.new_cdp_session(page)

        ff_cmd = [
            "ffmpeg", "-y", "-f", "image2pipe", "-vcodec", "mjpeg", "-r", str(fps), "-i", "-",
            "-vframes", str(n_frames), "-c:v", "libx264", "-preset", "ultrafast", "-crf", "11",
            "-g", "15", "-pix_fmt", "yuv420p", "-r", str(fps), str(out_path),
        ]
        with open(log_p, "wb") as lf:
            ff = subprocess.Popen(ff_cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=lf)
            for f_idx in range(start_f, end_f):
                page.evaluate("t => window.setSceneFrame(t)", f_idx / fps)
                res = cdp.send("Page.captureScreenshot", {"format": "jpeg", "quality": 95, "optimizeForSpeed": True, "fromSurface": True})
                ff.stdin.write(base64.b64decode(res["data"]))
            ff.stdin.close()
            ret = ff.wait()
        if ret != 0:
            raise RuntimeError(f"BG chunk {chunk_idx} failed ({ret}): {log_p.read_text(errors='ignore')[-800:]}")
        log_p.unlink(missing_ok=True)
        browser.close()
    return chunk_idx, str(out_path)


def render_stock_worker(args: tuple) -> list[dict]:
    jobs, fps = args
    results = []
    for job in jobs:
        b_idx = job["beat_idx"]
        b_id = job["beat_id"]
        seg_path = Path(job["seg_path"])
        sub_mp4s = []
        for s_i, sj in enumerate(job["shots"]):
            raw_p = Path(sj["raw_path"])
            sub_p = Path(sj["sub_path"])
            hud_p = Path(sj["hud_path"])
            shot_frames = int(sj["shot_frames"])
            shot_dur = shot_frames / fps
            raw_dur = probe_duration(raw_p)
            skip_s = 0.65 if raw_dur > shot_dur + 1.5 else 0.0
            cm = sj.get("camera_motion", "push_in")
            d_anim = max(2.2, shot_dur)
            if cm == "pull_back":
                expr_s = f"(1.09-0.07*min(1,t/{d_anim:.2f}))"
            elif cm == "push_in_strong":
                expr_s = f"(1.01+0.09*min(1,t/{d_anim:.2f}))"
            else:
                expr_s = f"(1.01+0.06*min(1,t/{d_anim:.2f}))"
            cam_vf = f"scale='trunc((1920*{expr_s})/2)*2':'trunc((1080*{expr_s})/2)*2':eval=frame,crop=1920:1080:(iw-1920)/2:(ih-1080)/2"
            grade = "eq=saturation=0.92:brightness=-0.02:contrast=1.08" if sj.get("color_grade") == "moody" else "eq=saturation=0.98:brightness=0.01:contrast=1.05"
            if s_i == 0:
                fc_stock = (
                    f"[0:v]scale=1920:1080:force_original_aspect_ratio=increase,crop=1920:1080,fps={fps},"
                    f"{cam_vf},{grade},vignette=angle=PI/5,format=yuv420p[sv];"
                    f"[1:v]format=rgba,fade=t=in:st=0.45:d=0.35:alpha=1[hd];"
                    f"[sv][hd]overlay=0:0:enable='gte(t,0.45)',format=yuv420p[outv]"
                )
            else:
                fc_stock = (
                    f"[0:v]scale=1920:1080:force_original_aspect_ratio=increase,crop=1920:1080,fps={fps},"
                    f"{cam_vf},{grade},vignette=angle=PI/5,format=yuv420p[sv];"
                    f"[sv][1:v]overlay=0:0,format=yuv420p[outv]"
                )
            run_cmd([
                "ffmpeg", "-y", "-stream_loop", "-1", "-ss", f"{skip_s:.2f}", "-i", str(raw_p),
                "-loop", "1", "-t", f"{shot_dur + 0.5:.3f}", "-i", str(hud_p),
                "-filter_complex", fc_stock,
                "-map", "[outv]", "-vframes", str(shot_frames), "-an",
                "-c:v", "libx264", "-preset", "ultrafast", "-crf", "14", "-pix_fmt", "yuv420p", "-r", str(fps),
                str(sub_p),
            ])
            raw_p.unlink(missing_ok=True)
            sub_mp4s.append(sub_p)
            print(f"[stock-seg] Beat {b_idx:02d} ({b_id}) shot {s_i}: {shot_frames}f done", flush=True)

        if len(sub_mp4s) == 1:
            shutil.move(str(sub_mp4s[0]), str(seg_path))
        else:
            clist = Path(job["concat_list"])
            clist.write_text("\n".join(f"file '{p.as_posix()}'" for p in sub_mp4s) + "\n", encoding="utf-8")
            run_cmd(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(clist), "-c", "copy", str(seg_path)])
            for p_sub in sub_mp4s:
                p_sub.unlink(missing_ok=True)
            clist.unlink(missing_ok=True)
        results.append({"beat_idx": b_idx, "seg_path": str(seg_path)})
    return results


def render_motion_fg_worker(args: tuple) -> list[dict]:
    """Capture sparse transparent foreground PNG keyframes for motion/ui beats and overlay onto looping living-bg."""
    port, template_url, jobs, bg_loop_str, work_dir_str, width, height, fps = args
    bg_loop_mp4 = Path(bg_loop_str)
    work_dir = Path(work_dir_str)
    results = []

    with sync_playwright() as p:
        for job in jobs:
            b_idx = job["beat_idx"]
            b_id = job["beat_id"]
            n_frames = int(job["n_frames"])
            beat_dur = n_frames / fps
            phase0 = float(job["phase0"])
            seg_path = Path(job["seg_path"])
            fg_runs = job["fg_runs"]
            fg_dir = work_dir / f"fg_{b_idx:02d}"
            if fg_dir.exists():
                shutil.rmtree(fg_dir)
            fg_dir.mkdir(parents=True, exist_ok=True)

            browser = p.chromium.launch(headless=True, args=CHROMIUM_ARGS)
            page = browser.new_page(viewport={"width": width, "height": height}, device_scale_factor=1)
            page.goto(f"http://127.0.0.1:{port}{template_url}", wait_until="networkidle")
            page.evaluate("() => document.fonts.ready")
            page.evaluate("cfg => window.initConfig(cfg)", {**job["cfg"], "fgOnly": True})
            img_check = page.evaluate("() => Array.from(document.images).map(i => ({src: i.src, ok: i.complete && i.naturalWidth > 0}))")
            assert all(x["ok"] for x in img_check), f"Broken image in {b_id}: {img_check}"
            cdp = page.context.new_cdp_session(page)
            cdp.send("Emulation.setDefaultBackgroundColorOverride", {"color": {"r": 0, "g": 0, "b": 0, "a": 0}})

            concat_lines = []
            last_png = None
            for k_idx, (f_idx, run_f) in enumerate(fg_runs):
                page.evaluate("t => window.setSceneFrame(t)", f_idx / fps)
                png_p = fg_dir / f"k_{k_idx:05d}.png"
                res = cdp.send("Page.captureScreenshot", {"format": "png", "optimizeForSpeed": True, "fromSurface": True})
                png_p.write_bytes(base64.b64decode(res["data"]))
                concat_lines.append(f"file '{png_p.as_posix()}'")
                concat_lines.append(f"duration {run_f / fps:.6f}")
                last_png = png_p
            concat_lines.append(f"file '{last_png.as_posix()}'")
            browser.close()

            fg_concat_p = fg_dir / "fg_concat.txt"
            fg_concat_p.write_text("\n".join(concat_lines) + "\n", encoding="utf-8")

            run_cmd([
                "ffmpeg", "-y",
                "-stream_loop", "-1", "-i", str(bg_loop_mp4),
                "-f", "concat", "-safe", "0", "-i", str(fg_concat_p),
                "-filter_complex", (
                    f"[0:v]trim=start={phase0:.4f}:duration={beat_dur + 0.35:.4f},setpts=PTS-STARTPTS,fps={fps}[bgv];"
                    f"[1:v]fps={fps},tpad=stop_mode=clone:stop_duration=3.0,format=rgba[fgv];"
                    f"[bgv][fgv]overlay=0:0:shortest=1,format=yuv420p[outv]"
                ),
                "-map", "[outv]", "-vframes", str(n_frames), "-an",
                "-c:v", "libx264", "-preset", "ultrafast", "-crf", "14", "-pix_fmt", "yuv420p", "-r", str(fps),
                str(seg_path),
            ])
            shutil.rmtree(fg_dir, ignore_errors=True)
            results.append({"beat_idx": b_idx, "seg_path": str(seg_path), "n_frames": n_frames})
            print(f"[seg-fg] Beat {b_idx:02d} ({b_id}): {len(fg_runs)} keyframes -> {n_frames}f done", flush=True)

    return results


def render_captions_worker(args: tuple) -> int:
    port, template_url, jobs, width, height = args
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, args=CHROMIUM_ARGS)
        page = browser.new_page(viewport={"width": width, "height": height}, device_scale_factor=1)
        page.goto(f"http://127.0.0.1:{port}{template_url}", wait_until="networkidle")
        page.evaluate("() => document.fonts.ready")
        page.evaluate("() => window.initConfig({mode: 'caption'})")
        cdp = page.context.new_cdp_session(page)
        cdp.send("Emulation.setDefaultBackgroundColorOverride", {"color": {"r": 0, "g": 0, "b": 0, "a": 0}})

        for item in jobs:
            page.evaluate("([ws, ai]) => window.setCaptionWords(ws, ai)", [item["words"], item["active_idx"]])
            res = cdp.send("Page.captureScreenshot", {
                "format": "png", "optimizeForSpeed": True, "fromSurface": True,
                "clip": {"x": 0, "y": 860, "width": width, "height": 220, "scale": 1},
            })
            Path(item["path"]).write_bytes(base64.b64decode(res["data"]))
        browser.close()
    return len(jobs)


def build_caption_events(timeline: dict, fps: int, cap_dir: Path) -> tuple[list[dict], list[tuple[Path, int]]]:
    total_frames = int(round(timeline["total_duration"] * fps))
    raw_spans: list[tuple[int, int, list[str], int]] = []

    for beat in timeline["beats"]:
        words = beat.get("words") or []
        chunks = [words[i:i + 5] for i in range(0, len(words), 5)]
        for ch_idx, ch in enumerate(chunks):
            ch_texts = [w["word"] for w in ch]
            for j, w in enumerate(ch):
                w_start_f = int(round(float(w["start"]) * fps))
                if j + 1 < len(ch):
                    w_end_f = int(round(float(ch[j + 1]["start"]) * fps))
                elif ch_idx + 1 < len(chunks):
                    w_end_f = int(round(float(chunks[ch_idx + 1][0]["start"]) * fps))
                else:
                    w_end_f = min(total_frames, int(round((float(w["end"]) + 0.14) * fps)))
                if w_end_f > w_start_f:
                    raw_spans.append((max(0, w_start_f), min(total_frames, w_end_f), ch_texts, j))

    blank_p = cap_dir / "cap_blank.png"
    unique_jobs: list[dict] = []
    timeline_entries: list[tuple[Path, int]] = []
    cursor_f = 0
    for idx, (s_f, e_f, ch_texts, active_idx) in enumerate(raw_spans):
        s_f = max(cursor_f, s_f)
        if s_f > cursor_f:
            timeline_entries.append((blank_p, s_f - cursor_f))
            cursor_f = s_f
        e_f = max(cursor_f, min(total_frames, e_f))
        if e_f > cursor_f:
            p = cap_dir / f"cap_{idx:05d}.png"
            unique_jobs.append({"path": str(p), "words": ch_texts, "active_idx": active_idx})
            timeline_entries.append((p, e_f - cursor_f))
            cursor_f = e_f

    if cursor_f < total_frames:
        timeline_entries.append((blank_p, total_frames - cursor_f))

    return unique_jobs, timeline_entries


def run_pipeline(manifest_path: Path, manifest: dict) -> None:
    if manifest["voiceover"].get("allow_cloning"):
        raise RuntimeError("Voice cloning is disabled until adult review is completed.")

    t_pipeline_start = time.time()
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    work_dir = OUTPUT_DIR / "_work"
    if work_dir.exists():
        shutil.rmtree(work_dir)
    work_dir.mkdir(parents=True)

    try:
        write_status("init_fonts_and_assets", t_pipeline_start)
        ensure_fonts()
        assets = prepare_assets(manifest, work_dir)

        write_status("tts_synthesis", t_pipeline_start)
        beat_results, tts_used = synthesize_voiceover(manifest, work_dir)

        fps = int(manifest.get("fps", 60))
        width = int(manifest.get("width", 1920))
        height = int(manifest.get("height", 1080))
        beats_cfg = manifest["voiceover"]["beats"]

        cursor_f = 0
        timeline_beats = []
        for idx, (cfg, br) in enumerate(zip(beats_cfg, beat_results)):
            t0 = cursor_f / fps
            raw_dur = br["audio_dur"] + float(cfg.get("pause_after", 0.30))
            n_frames = max(fps, int(round(raw_dur * fps)))
            cursor_f += n_frames
            t1 = cursor_f / fps
            words = [
                {
                    "word": w["word"],
                    "start": round(t0 + w["start"], 3),
                    "end": round(t0 + w["end"], 3),
                    "rel_start": round(w["start"], 3),
                }
                for w in br["words"]
            ]
            timeline_beats.append({
                "id": cfg["id"],
                "mode": cfg["mode"],
                "scene": cfg["scene"],
                "start": round(t0, 4),
                "end": round(t1, 4),
                "start_frame": cursor_f - n_frames,
                "end_frame": cursor_f,
                "n_frames": n_frames,
                "duration": round(n_frames / fps, 4),
                "hud_eyebrow": cfg.get("hud_eyebrow"),
                "hud_title": cfg.get("hud_title"),
                "words": words,
            })

        total_frames = cursor_f
        total_dur = total_frames / fps
        timeline = {"total_duration": round(total_dur, 4), "total_frames": total_frames, "fps": fps, "tts_provider": tts_used, "beats": timeline_beats}
        (OUTPUT_DIR / "timeline.json").write_text(json.dumps(timeline, indent=2), encoding="utf-8")
        print(f"[timeline] Total duration: {total_dur:.2f}s ({total_frames} frames @ {fps}fps) | TTS={tts_used}", flush=True)
        assert float(manifest.get("min_duration_sec", 540)) <= total_dur <= float(manifest.get("max_duration_sec", 660)), f"Duration {total_dur}s out of 9-11m target!"

        write_status("master_audio_mix", t_pipeline_start)
        master_wav, audio_qa = build_master_audio(manifest, beat_results, timeline, assets, work_dir)

        assets_rel = {
            "wordmark": "/output/_work/skillify-wordmark.png",
            "screen_1": "/output/_work/screen_1.webp",
            "screen_2": "/output/_work/screen_2.webp",
            "screen_5": "/output/_work/screen_5.webp",
        }
        handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(ROOT))
        handler.log_message = lambda *args, **kwargs: None

        class QuietTCPServer(socketserver.TCPServer):
            allow_reuse_address = True

        with QuietTCPServer(("127.0.0.1", 0), handler) as httpd:
            port = httpd.server_address[1]
            threading.Thread(target=httpd.serve_forever, daemon=True).start()
            template_url = "/" + manifest.get("template", "templates/long_motion_scene.html").lstrip("/")

            write_status("thumb_hud_and_keyframes", t_pipeline_start)
            cap_dir = work_dir / "captions"
            cap_dir.mkdir(exist_ok=True)
            motion_jobs = []

            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True, args=CHROMIUM_ARGS)
                page = browser.new_page(viewport={"width": width, "height": height}, device_scale_factor=1)
                page.goto(f"http://127.0.0.1:{port}{template_url}", wait_until="networkidle")
                page.evaluate("() => document.fonts.ready")
                cdp = page.context.new_cdp_session(page)

                page.evaluate("cfg => { window.initConfig(cfg); window.setSceneFrame(0); }", {"mode": "thumbnail", "scene": "thumbnail", "assets": assets_rel})
                imgs_th = page.evaluate("() => Array.from(document.images).map(i => ({src: i.src, ok: i.complete && i.naturalWidth > 0}))")
                assert all(x["ok"] for x in imgs_th), f"Thumbnail broken image: {imgs_th}"
                th_full = work_dir / "thumb_1080.png"
                th_full.write_bytes(base64.b64decode(cdp.send("Page.captureScreenshot", {"format": "png", "fromSurface": True})["data"]))
                run_cmd(["ffmpeg", "-y", "-i", str(th_full), "-vf", "scale=1280:720:flags=lanczos", str(OUTPUT_DIR / "thumbnail_720p.png")])
                th_full.unlink(missing_ok=True)

                for b_idx, b in enumerate(timeline_beats):
                    if b["mode"] not in ("motion", "ui"):
                        continue
                    cfg_obj = {
                        "mode": b["mode"],
                        "scene": b["scene"],
                        "start_sec": b["start"],
                        "duration": b["duration"],
                        "words": b["words"],
                        "assets": assets_rel,
                        "brand": manifest.get("brand") or {},
                    }
                    fg_runs = page.evaluate(
                        "([c, nf, fpsVal]) => window.getBeatKeyframeRuns(c, nf, fpsVal)",
                        [cfg_obj, b["n_frames"], fps],
                    )
                    motion_jobs.append({
                        "beat_idx": b_idx,
                        "beat_id": b["id"],
                        "seg_path": str(work_dir / f"seg_{b_idx:02d}.mp4"),
                        "n_frames": b["n_frames"],
                        "phase0": round(b["start"] % 12.0, 4),
                        "cfg": cfg_obj,
                        "fg_runs": fg_runs,
                    })
                    print(f"[keyframes] Beat {b_idx:02d} ({b['id']}): {b['n_frames']} -> {len(fg_runs)} keyframes", flush=True)

                cdp.send("Emulation.setDefaultBackgroundColorOverride", {"color": {"r": 0, "g": 0, "b": 0, "a": 0}})
                page.evaluate("() => { window.initConfig({mode: 'caption'}); window.setCaptionWords([], -1); }")
                (cap_dir / "cap_blank.png").write_bytes(base64.b64decode(cdp.send("Page.captureScreenshot", {
                    "format": "png", "fromSurface": True, "clip": {"x": 0, "y": 860, "width": width, "height": 220, "scale": 1}
                })["data"]))

                for b_idx, b in enumerate(timeline_beats):
                    if b["mode"] != "stock":
                        continue
                    page.evaluate("cfg => window.initConfig(cfg)", {
                        "mode": "hud",
                        "hud_eyebrow": b.get("hud_eyebrow") or "SKILLIFY",
                        "hud_title": b.get("hud_title") or "",
                    })
                    hud_p = work_dir / f"hud_{b_idx:02d}.png"
                    hud_p.write_bytes(base64.b64decode(cdp.send("Page.captureScreenshot", {"format": "png", "fromSurface": True})["data"]))

                browser.close()

            n_workers = min(4, max(1, os.cpu_count() or 4))
            mp_ctx = multiprocessing.get_context("spawn")

            write_status("render_bg_loop_12s", t_pipeline_start)
            bg_total_f = 12 * fps
            step_f = math.ceil(bg_total_f / n_workers)
            bg_worker_args = []
            for w_i in range(n_workers):
                sf = w_i * step_f
                ef = min(bg_total_f, (w_i + 1) * step_f)
                if sf < ef:
                    bg_worker_args.append((w_i, port, template_url, sf, ef, str(work_dir / f"bg_part_{w_i}.mp4"), width, height, fps))
            with ProcessPoolExecutor(max_workers=len(bg_worker_args), mp_context=mp_ctx) as pool:
                bg_parts = sorted(pool.map(render_bg_chunk_worker, bg_worker_args), key=lambda x: x[0])
            bg_list_p = work_dir / "bg_parts.txt"
            bg_list_p.write_text("\n".join(f"file '{Path(p).as_posix()}'" for _, p in bg_parts) + "\n", encoding="utf-8")
            bg_loop_mp4 = work_dir / "bg_loop_12s.mp4"
            run_cmd(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(bg_list_p), "-c", "copy", str(bg_loop_mp4)])
            for _, p_bg in bg_parts:
                Path(p_bg).unlink(missing_ok=True)
            print(f"[bg-loop] Built 12.0s seamless loop ({probe_duration(bg_loop_mp4):.2f}s)", flush=True)

            write_status("download_and_encode_stock", t_pipeline_start)
            used_ids = set(manifest.get("exclude_stock_ids") or [])
            attributions = []
            beat_segments: dict[int, Path] = {}
            stock_jobs = []
            for b_idx, (cfg, b) in enumerate(zip(beats_cfg, timeline_beats)):
                if b["mode"] != "stock":
                    continue
                shots = cfg.get("stock_shots") or []
                n_beat_frames = b["n_frames"]
                shot_frame_ranges = [(0, int(round(n_beat_frames * 0.50))), (int(round(n_beat_frames * 0.50)), n_beat_frames)] if len(shots) == 2 else [(0, n_beat_frames)]
                shot_specs = []
                for s_i, (shot_cfg, (sf0, sf1)) in enumerate(zip(shots, shot_frame_ranges)):
                    raw_p = work_dir / f"stock_{b_idx:02d}_{s_i}.mp4"
                    sub_p = work_dir / f"stock_sub_{b_idx:02d}_{s_i}.mp4"
                    meta = fetch_stock_clip_landscape(shot_cfg["queries"], raw_p, used_ids)
                    meta.update({"beat_index": b_idx, "beat_id": b["id"], "shot_index": s_i, "window": [round(b["start"] + sf0 / fps, 3), round(b["start"] + sf1 / fps, 3)]})
                    attributions.append(meta)
                    shot_specs.append({
                        "raw_path": str(raw_p), "sub_path": str(sub_p),
                        "hud_path": str(work_dir / f"hud_{b_idx:02d}.png"),
                        "shot_frames": sf1 - sf0,
                        "camera_motion": shot_cfg.get("camera_motion", "push_in"),
                        "color_grade": shot_cfg.get("color_grade", "warm"),
                    })
                stock_jobs.append({
                    "beat_idx": b_idx, "beat_id": b["id"],
                    "seg_path": str(work_dir / f"seg_{b_idx:02d}.mp4"),
                    "concat_list": str(work_dir / f"sconcat_{b_idx:02d}.txt"),
                    "shots": shot_specs,
                })
            (OUTPUT_DIR / "attribution_manifest.json").write_text(json.dumps(attributions, indent=2), encoding="utf-8")

            s_shards = [stock_jobs[i::n_workers] for i in range(n_workers) if stock_jobs[i::n_workers]]
            with ProcessPoolExecutor(max_workers=len(s_shards), mp_context=mp_ctx) as pool:
                for batch_res in pool.map(render_stock_worker, [(sh, fps) for sh in s_shards]):
                    for item in batch_res:
                        beat_segments[item["beat_idx"]] = Path(item["seg_path"])

            write_status("render_motion_fg_parallel", t_pipeline_start, total_keyframes=sum(len(j["fg_runs"]) for j in motion_jobs))
            worker_buckets: list[list[dict]] = [[] for _ in range(n_workers)]
            bucket_loads = [0] * n_workers
            for job in sorted(motion_jobs, key=lambda j: len(j["fg_runs"]), reverse=True):
                tgt = min(range(n_workers), key=lambda k: bucket_loads[k])
                worker_buckets[tgt].append(job)
                bucket_loads[tgt] += len(job["fg_runs"])
            active_buckets = [bk for bk in worker_buckets if bk]
            print(f"[parallel] Motion bucket keyframe loads: {bucket_loads}", flush=True)

            with ProcessPoolExecutor(max_workers=len(active_buckets), mp_context=mp_ctx) as pool:
                fg_args = [(port, template_url, bk, str(bg_loop_mp4), str(work_dir), width, height, fps) for bk in active_buckets]
                for batch_res in pool.map(render_motion_fg_worker, fg_args):
                    for item in batch_res:
                        beat_segments[item["beat_idx"]] = Path(item["seg_path"])

            bg_loop_mp4.unlink(missing_ok=True)

            write_status("concat_base_track", t_pipeline_start)
            seg_list_p = work_dir / "base_segments.txt"
            seg_list_p.write_text("\n".join(f"file '{beat_segments[i].as_posix()}'" for i in range(len(timeline_beats))) + "\n", encoding="utf-8")
            base_track = work_dir / "base_track.mp4"
            run_cmd(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(seg_list_p), "-c", "copy", str(base_track)])
            for p_seg in beat_segments.values():
                p_seg.unlink(missing_ok=True)
            print(f"[concat] Built base_track.mp4 (dur={probe_duration(base_track):.2f}s)", flush=True)

            write_status("render_caption_strips", t_pipeline_start)
            cap_jobs, cap_entries = build_caption_events(timeline, fps, cap_dir)
            cap_shards = [cap_jobs[i::n_workers] for i in range(n_workers) if cap_jobs[i::n_workers]]
            with ProcessPoolExecutor(max_workers=len(cap_shards), mp_context=mp_ctx) as pool:
                list(pool.map(render_captions_worker, [(port, template_url, sh, width, height) for sh in cap_shards]))

            httpd.shutdown()

        write_status("final_composite_encode", t_pipeline_start)
        cap_concat_p = work_dir / "captions_concat.txt"
        lines = []
        for p, nf in cap_entries:
            lines.append(f"file '{p.as_posix()}'")
            lines.append(f"duration {nf / fps:.6f}")
        lines.append(f"file '{cap_entries[-1][0].as_posix()}'")
        cap_concat_p.write_text("\n".join(lines) + "\n", encoding="utf-8")

        bitrate = manifest.get("video_bitrate", "22M")
        out_mp4 = OUTPUT_DIR / manifest.get("output_filename", f"{manifest['id']}.mp4")

        run_cmd([
            "ffmpeg", "-y",
            "-i", str(base_track),
            "-f", "concat", "-safe", "0", "-i", str(cap_concat_p),
            "-i", str(master_wav),
            "-filter_complex", f"[1:v]fps={fps},tpad=stop_mode=clone:stop_duration=3.0,format=rgba[capv];[0:v][capv]overlay=0:860:shortest=1,format=yuv420p[vout]",
            "-map", "[vout]", "-map", "2:a",
            "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
            "-r", str(fps), "-b:v", bitrate, "-maxrate", "28M", "-bufsize", "44M",
            "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart",
            "-t", f"{total_dur:.4f}",
            str(out_mp4),
        ])

        shutil.rmtree(work_dir, ignore_errors=True)

        write_status("qa_ffprobe_and_freezedetect", t_pipeline_start)
        probe = run_cmd(["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(out_mp4)])
        info = json.loads(probe.stdout)
        v_stream = next(s for s in info["streams"] if s["codec_type"] == "video")
        a_stream = next(s for s in info["streams"] if s["codec_type"] == "audio")

        frz_res = run_cmd(["ffmpeg", "-i", str(out_mp4), "-vf", "freezedetect=n=-62dB:d=2.5", "-f", "null", "-"], check=False)
        freeze_starts = re.findall(r"freeze_start:\s*([\d.]+)", frz_res.stderr)
        freeze_durs = re.findall(r"freeze_duration:\s*([\d.]+)", frz_res.stderr)
        freeze_segments = [{"start": float(s), "duration": float(d)} for s, d in zip(freeze_starts, freeze_durs)]

        qa = {
            "file": out_mp4.name,
            "thumbnail_file": "thumbnail_720p.png",
            "size_bytes": out_mp4.stat().st_size,
            "size_mb": round(out_mp4.stat().st_size / (1024 * 1024), 2),
            "duration_sec": round(float(info["format"]["duration"]), 2),
            "width": v_stream["width"],
            "height": v_stream["height"],
            "r_frame_rate": v_stream["r_frame_rate"],
            "avg_frame_rate": v_stream["avg_frame_rate"],
            "video_codec": v_stream["codec_name"],
            "audio_codec": a_stream["codec_name"],
            "overall_bitrate_mbps": round(int(info["format"]["bit_rate"]) / 1_000_000, 2),
            "tts_provider": tts_used,
            "audio_mix_qa": audio_qa,
            "stock_clip_count": len(attributions),
            "freeze_events_gt_2_5s": len(freeze_segments),
            "freeze_segments": freeze_segments,
            "render_elapsed_sec": round(time.time() - t_pipeline_start, 1),
            "stock_attribution": attributions,
        }
        assert qa["width"] == 1920 and qa["height"] == 1080, f"Bad 16:9 dimensions: {qa}"
        assert qa["r_frame_rate"] == "60/1", f"Bad FPS: {qa}"
        assert qa["duration_sec"] >= float(manifest.get("min_duration_sec", 540)), f"Too short: {qa}"
        assert qa["stock_clip_count"] >= 10, f"Expected >= 10 unique stock shots: {qa}"
        (OUTPUT_DIR / "qa_report.json").write_text(json.dumps(qa, indent=2), encoding="utf-8")
        write_status("qa_complete", t_pipeline_start, size_mb=qa["size_mb"], overall_bitrate_mbps=qa["overall_bitrate_mbps"])
        print("[qa] PASSED:", json.dumps(qa, indent=2), flush=True)
    except Exception as exc:
        err_obj = {
            "error": str(exc),
            "traceback": traceback.format_exc(),
            "elapsed_sec": round(time.time() - t_pipeline_start, 1),
            "free_disk_gb": round(shutil.disk_usage(OUTPUT_DIR).free / (1024 ** 3), 2),
        }
        (OUTPUT_DIR / "error_trace.json").write_text(json.dumps(err_obj, indent=2), encoding="utf-8")
        raise


def main() -> None:
    manifest_path = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "manifests" / "effective-skill-learning-long.json"
    if not manifest_path.is_absolute():
        manifest_path = ROOT / manifest_path
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    run_pipeline(manifest_path, manifest)


if __name__ == "__main__":
    main()
