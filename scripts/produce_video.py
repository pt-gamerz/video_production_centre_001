#!/usr/bin/env python3
"""
Skillify Cloud Video Production Pipeline V5
- Preserves V4 watch-later-graveyard behavior cleanly
- Dispatches long_form_mode manifests cleanly to produce_long_video
- Supports custom_pipeline_mode (dynamic stock windows, portrait/fps>=23/no-loop guards,
  dead-air tail trim, 7 SFX bank, ducked BGM strictly under narration, CFR + freezedetect QA)
"""

import asyncio
import base64
import functools
import hashlib
import http.server
import json
import math
import os
import random
import re
import shutil
import socketserver
import struct
import subprocess
import sys
import threading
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


def run_cmd(cmd, check=True):
    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if check and res.returncode != 0:
        raise RuntimeError(f"Command failed ({res.returncode}): {' '.join(cmd)}\n{res.stderr[-1500:]}")
    return res


def probe_duration(media_path: Path) -> float:
    res = run_cmd([
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", str(media_path)
    ])
    return float(res.stdout.strip())


def probe_video_stream(media_path: Path) -> dict:
    res = run_cmd([
        "ffprobe", "-v", "error", "-select_streams", "v:0", "-count_frames",
        "-show_entries", "stream=width,height,r_frame_rate,avg_frame_rate,nb_frames,nb_read_frames",
        "-of", "json", str(media_path),
    ])
    st = json.loads(res.stdout).get("streams", [{}])[0]
    return {
        "width": int(st.get("width") or 0),
        "height": int(st.get("height") or 0),
        "r_frame_rate": st.get("r_frame_rate", ""),
        "avg_frame_rate": st.get("avg_frame_rate", ""),
        "nb_frames": int(st.get("nb_read_frames") or st.get("nb_frames") or 0),
    }


def probe_video_fps(media_path: Path) -> float:
    res = run_cmd([
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=r_frame_rate",
        "-of", "default=noprint_wrappers=1:nokey=1", str(media_path)
    ])
    rate = res.stdout.strip()
    if "/" in rate:
        num, den = rate.split("/", 1)
        return float(num) / max(1.0, float(den))
    return float(rate or 0.0)


def ensure_fonts():
    ASSETS_FONTS.mkdir(parents=True, exist_ok=True)
    for fname, url in FONT_URLS.items():
        dst = ASSETS_FONTS / fname
        if dst.exists() and dst.stat().st_size > 10_000:
            continue
        r = requests.get(url, timeout=20)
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
        timeout=20,
    )
    if r.status_code != 200:
        raise RuntimeError(f"Drive OAuth failed ({r.status_code}): {r.text[:250]}")
    return r.json()["access_token"]


def download_drive_file(token: str, file_id: str, dst: Path):
    r = requests.get(
        f"https://www.googleapis.com/drive/v3/files/{file_id}?alt=media",
        headers={"Authorization": f"Bearer {token}"},
        timeout=60,
    )
    if r.status_code != 200 or len(r.content) < 500:
        raise RuntimeError(f"Failed downloading Drive asset {file_id}: HTTP {r.status_code}")
    dst.write_bytes(r.content)


def write_wav_mono(path: Path, samples: list[float], sr: int = 48000):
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

    n_tick = int(0.032 * sr)
    tick = []
    for k in range(n_tick):
        u = k / n_tick
        env = min(1.0, u / 0.03) * math.exp(-11.0 * u)
        tick.append(0.55 * env * (0.7 * math.sin(2.0 * math.pi * 1750.0 * k / sr) + 0.3 * math.sin(2.0 * math.pi * 3100.0 * k / sr)))
    tick_p = work_dir / "sfx_tick.wav"
    write_wav_mono(tick_p, tick, sr)

    n_imp = int(0.28 * sr)
    impact, phase = [], 0.0
    for k in range(n_imp):
        u = k / n_imp
        freq = 120.0 * math.exp(-2.8 * u) + 38.0
        phase += 2.0 * math.pi * freq / sr
        env = min(1.0, u / 0.02) * math.exp(-6.2 * u)
        impact.append(0.72 * env * (0.80 * math.sin(phase) + 0.20 * math.sin(2.0 * phase)))
    impact_p = work_dir / "sfx_impact.wav"
    write_wav_mono(impact_p, impact, sr)

    n_riser = int(0.90 * sr)
    riser, phase = [], 0.0
    for k in range(n_riser):
        u = k / n_riser
        freq = 220.0 + 440.0 * (u ** 1.55)
        phase += 2.0 * math.pi * freq / sr
        fade_in = u ** 1.35
        fade_out = 1.0 if u < 0.92 else max(0.0, (1.0 - u) / 0.08)
        env = fade_in * fade_out
        riser.append(0.55 * env * (0.72 * math.sin(phase) + 0.28 * math.sin(2.0 * phase)))
    riser_p = work_dir / "sfx_riser.wav"
    write_wav_mono(riser_p, riser, sr)

    # Synthesized fallback whoosh & click in case Drive SFX pack is unavailable
    rng = random.Random(42)
    n_whoosh = int(0.38 * sr)
    whoosh, lp = [], 0.0
    for k in range(n_whoosh):
        u = k / n_whoosh
        noise = rng.uniform(-1.0, 1.0)
        alpha = 0.04 + 0.22 * math.sin(math.pi * u)
        lp = lp + alpha * (noise - lp)
        env = math.sin(math.pi * u) ** 1.6
        whoosh.append(0.75 * env * lp)
    whoosh_fb_p = work_dir / "sfx_whoosh_fb.wav"
    write_wav_mono(whoosh_fb_p, whoosh, sr)

    n_click = int(0.028 * sr)
    click = []
    for k in range(n_click):
        u = k / n_click
        env = min(1.0, u / 0.04) * math.exp(-13.0 * u)
        click.append(0.70 * env * (0.65 * math.sin(2.0 * math.pi * 2200.0 * k / sr) + 0.35 * math.sin(2.0 * math.pi * 4100.0 * k / sr)))
    click_fb_p = work_dir / "sfx_click_fb.wav"
    write_wav_mono(click_fb_p, click, sr)

    return {
        "bloop": bloop_p, "pop": pop_p, "tick": tick_p, "impact": impact_p,
        "riser": riser_p, "whoosh_fb": whoosh_fb_p, "click_fb": click_fb_p,
    }


def prepare_brand_and_audio_assets(manifest: dict, work_dir: Path) -> dict:
    assets_cfg = manifest.get("drive_assets") or {}
    logo_path = work_dir / "skillify-wordmark.png"
    bgm_path = work_dir / "bgm_beast_mode.mp3"
    sfx_zip = work_dir / "sfx_pack.zip"
    sfx_bank = generate_sfx_bank(work_dir)

    drive_ok = False
    try:
        token = get_drive_access_token()
        download_drive_file(token, assets_cfg["wordmark_id"], logo_path)
        download_drive_file(token, assets_cfg["bgm_id"], bgm_path)
        download_drive_file(token, assets_cfg["sfx_zip_id"], sfx_zip)

        for fname, fid in (assets_cfg.get("extra_drive_files") or {}).items():
            dst_p = work_dir / fname
            download_drive_file(token, fid, dst_p)
            print(f"[assets] Downloaded {fname} ({dst_p.stat().st_size} bytes)", flush=True)

        with zipfile.ZipFile(sfx_zip, "r") as z:
            z.extractall(work_dir)
        sfx_zip.unlink(missing_ok=True)
        drive_ok = True
    except Exception as exc:
        print(f"[assets] Drive asset fetch unavailable ({exc}); activating repo/CC-Free fallbacks.", flush=True)

    if not logo_path.exists() or logo_path.stat().st_size < 500:
        repo_logo = ROOT / "assets" / "brand" / "skillify-wordmark.png"
        if repo_logo.exists():
            shutil.copy2(repo_logo, logo_path)
            print(f"[assets] Copied repo wordmark candidate: {repo_logo}", flush=True)

    valid_logo = False
    if logo_path.exists():
        pr = run_cmd(["ffprobe", "-v", "error", "-show_entries", "stream=width,height,codec_name", "-of", "json", str(logo_path)], check=False)
        try:
            st = json.loads(pr.stdout).get("streams", [{}])[0]
            if (st.get("width") or 0) > 0 and (st.get("height") or 0) > 0:
                valid_logo = True
                stream = st
        except Exception:
            pass

    if not valid_logo:
        print("[assets] Rendering crisp Skillify wordmark PNG fallback via Chromium...", flush=True)
        with sync_playwright() as p:
            br = p.chromium.launch(headless=True, args=CHROMIUM_ARGS)
            pg = br.new_page(viewport={"width": 520, "height": 219}, device_scale_factor=1)
            pg.set_content("""<!DOCTYPE html><html><head><style>
              @import url('https://fonts.googleapis.com/css2?family=Pacifico&display=swap');
              html,body{margin:0;width:520px;height:219px;background:transparent;display:flex;align-items:center;justify-content:center;}
              .w{font-family:'Pacifico','Poppins',cursive,sans-serif;font-size:132px;color:#2563EB;letter-spacing:-2px;line-height:1;}
            </style></head><body><div class="w">Skillify</div></body></html>""", wait_until="networkidle")
            pg.evaluate("() => document.fonts.ready")
            cdp = pg.context.new_cdp_session(pg)
            cdp.send("Emulation.setDefaultBackgroundColorOverride", {"color": {"r": 0, "g": 0, "b": 0, "a": 0}})
            pg.screenshot(path=str(logo_path), omit_background=True)
            br.close()
        probe = run_cmd(["ffprobe", "-v", "error", "-show_entries", "stream=width,height,codec_name", "-of", "json", str(logo_path)])
        stream = json.loads(probe.stdout)["streams"][0]
    assert stream["width"] > 0 and stream["height"] > 0, f"Invalid logo PNG: {stream}"

    if not bgm_path.exists() or bgm_path.stat().st_size < 50_000:
        fallback_bgm_url = (assets_cfg.get("fallback_bgm_url") or "https://assets.mixkit.co/music/32/32.mp3")
        r = requests.get(fallback_bgm_url, timeout=45)
        if r.status_code == 200 and len(r.content) > 50_000:
            bgm_path.write_bytes(r.content)
            print(f"[assets] Downloaded CC-Free BGM fallback ({len(r.content)} bytes)", flush=True)
        else:
            raise RuntimeError(f"Failed downloading fallback BGM from {fallback_bgm_url}: HTTP {r.status_code}")

    whoosh_p = work_dir / "sfx_whoosh.mp3"
    click_p = work_dir / "sfx_click.mp3"
    if not whoosh_p.exists():
        whoosh_p = sfx_bank["whoosh_fb"]
    if not click_p.exists():
        click_p = sfx_bank["click_fb"]
    print(f"[assets] Verified wordmark PNG {stream['width']}x{stream['height']} + BGM + SFX bank (drive_ok={drive_ok})", flush=True)

    return {
        "logo": logo_path,
        "bgm": bgm_path,
        "whoosh": whoosh_p,
        "click": click_p,
        **sfx_bank,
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


def finalize_beat_wav(raw_mp3: Path, out_wav: Path, words: list[dict], trim_silence: bool) -> float:
    """Convert beat audio to 48kHz stereo WAV and purge trailing dead air when enabled."""
    if not trim_silence:
        run_cmd(["ffmpeg", "-y", "-i", str(raw_mp3), "-af", "aformat=sample_rates=48000:channel_layouts=stereo", str(out_wav)])
        return probe_duration(out_wav)

    max_word_end = max((float(w["end"]) for w in words), default=0.0)
    run_cmd([
        "ffmpeg", "-y", "-i", str(raw_mp3),
        "-af", "aformat=sample_rates=48000:channel_layouts=stereo,areverse,silenceremove=start_periods=1:start_threshold=-46dB:start_silence=0.04,areverse",
        str(out_wav),
    ])
    dur = probe_duration(out_wav)
    if max_word_end > 0 and dur < max_word_end + 0.03:
        run_cmd(["ffmpeg", "-y", "-i", str(raw_mp3), "-af", "aformat=sample_rates=48000:channel_layouts=stereo", str(out_wav)])
        dur = probe_duration(out_wav)
    return dur


def synthesize_elevenlabs(beats: list[dict], preferred_voices: list[str], out_dir: Path, speed: float = 1.12, trim_silence: bool = False) -> tuple[list[dict], str]:
    api_key = os.environ.get("ELEVEN_LABS_API", "").strip()
    if not api_key:
        raise RuntimeError("ELEVEN_LABS_API not set")
    headers = {"xi-api-key": api_key}

    total_chars = sum(len(b["text"]) for b in beats)
    sub = requests.get("https://api.elevenlabs.io/v1/user/subscription", headers=headers, timeout=15)
    if sub.status_code == 200:
        info = sub.json()
        rem = int(info.get("character_limit", 0)) - int(info.get("character_count", 0))
        print(f"[tts] ElevenLabs remaining quota: {rem} chars (needs {total_chars})", flush=True)
        if rem < total_chars + 100:
            raise RuntimeError(f"Insufficient ElevenLabs quota ({rem} < {total_chars})")

    vr = requests.get("https://api.elevenlabs.io/v1/voices", headers=headers, timeout=20)
    if vr.status_code != 200:
        raise RuntimeError(f"ElevenLabs /v1/voices HTTP {vr.status_code}: {vr.text[:200]}")

    voices = vr.json().get("voices", [])
    premade = [v for v in voices if v.get("category") == "premade"] or voices
    chosen = next((v for pref in preferred_voices for v in premade if v.get("name", "").lower().startswith(pref.lower())), premade[0])
    voice_id = chosen["voice_id"]
    voice_name = chosen.get("name", voice_id)
    print(f"[tts] Using ElevenLabs pre-built voice: {voice_name} (speed={speed})", flush=True)

    results = []
    for idx, beat in enumerate(beats):
        payload = {
            "text": beat["text"],
            "model_id": "eleven_multilingual_v2",
            "voice_settings": {"stability": 0.42, "similarity_boost": 0.78, "style": 0.35, "speed": speed},
        }
        if idx > 0:
            payload["previous_text"] = beats[idx - 1]["text"]
        if idx + 1 < len(beats):
            payload["next_text"] = beats[idx + 1]["text"]

        r = requests.post(
            f"https://api.elevenlabs.io/v1/text-to-speech/{voice_id}/with-timestamps",
            headers={**headers, "Content-Type": "application/json"},
            json=payload,
            timeout=45,
        )
        if r.status_code != 200:
            raise RuntimeError(f"ElevenLabs TTS beat {idx} HTTP {r.status_code}: {r.text[:250]}")
        data = r.json()
        mp3_path = out_dir / f"beat_{idx}.mp3"
        wav_path = out_dir / f"beat_{idx}.wav"
        mp3_path.write_bytes(base64.b64decode(data["audio_base64"]))
        words = alignment_to_words(data.get("alignment") or {})
        dur = finalize_beat_wav(mp3_path, wav_path, words, trim_silence)
        results.append({"audio": str(wav_path if trim_silence else mp3_path), "audio_dur": dur, "words": words})
    return results, f"elevenlabs:{voice_name}"


async def _edge_tts_beat(text: str, mp3_path: Path, rate: str = "+10%") -> list[dict]:
    import edge_tts
    comm = edge_tts.Communicate(text, voice="en-US-AndrewNeural", rate=rate, boundary="WordBoundary")
    words = []
    with open(mp3_path, "wb") as f:
        async for chunk in comm.stream():
            if chunk["type"] == "audio":
                f.write(chunk["data"])
            elif chunk["type"] == "WordBoundary":
                s = chunk["offset"] / 10_000_000.0
                d = chunk["duration"] / 10_000_000.0
                words.append({"word": chunk["text"], "start": s, "end": s + d})
    return words


def synthesize_edge_tts(beats: list[dict], out_dir: Path, rate: str = "+10%", trim_silence: bool = False) -> tuple[list[dict], str]:
    results = []
    for idx, beat in enumerate(beats):
        mp3_path = out_dir / f"beat_{idx}.mp3"
        wav_path = out_dir / f"beat_{idx}.wav"
        words = asyncio.run(_edge_tts_beat(beat["text"], mp3_path, rate=rate))
        dur = finalize_beat_wav(mp3_path, wav_path, words, trim_silence)
        results.append({"audio": str(wav_path if trim_silence else mp3_path), "audio_dur": dur, "words": words})
    return results, f"edge-tts:en-US-AndrewNeural({rate})"


def fetch_stock_clip(queries: list[str], out_raw: Path, used_ids: set, min_duration: float = 5.0) -> dict:
    pexels_key = os.environ.get("PEXELS_API_KEY", "").strip()
    pixabay_key = os.environ.get("PIXABAY_API_KEY", "").strip()

    if pexels_key:
        for strict_portrait in (True, False):
            for q in queries:
                try:
                    params = {"query": q, "per_page": 20, "orientation": "portrait"}
                    r = requests.get(
                        "https://api.pexels.com/videos/search",
                        headers={"Authorization": pexels_key},
                        params=params,
                        timeout=20,
                    )
                    if r.status_code == 200:
                        for v in r.json().get("videos", []):
                            vid_key = f"pexels:{v.get('id')}"
                            if vid_key in used_ids or (v.get("duration") or 0) < min_duration:
                                continue
                            candidates = [
                                vf for vf in v.get("video_files", [])
                                if vf.get("file_type") == "video/mp4"
                                and ((vf.get("width") or 0) >= 720 and (vf.get("height") or 0) >= 720)
                            ]
                            if strict_portrait:
                                candidates = [vf for vf in candidates if (vf.get("height") or 0) > (vf.get("width") or 0)]
                            if not candidates:
                                continue
                            candidates.sort(key=lambda x: (
                                0 if (x.get("height") or 0) > (x.get("width") or 0) else 1,
                                abs((x.get("width") or 0) - 1080) + abs((x.get("height") or 0) - 1920),
                            ))
                            chosen_f = candidates[0]
                            dl = requests.get(chosen_f["link"], timeout=60)
                            if dl.status_code == 200 and len(dl.content) > 100_000:
                                out_raw.write_bytes(dl.content)
                                raw_fps = probe_video_fps(out_raw)
                                if raw_fps < 23.0:
                                    continue
                                used_ids.add(vid_key)
                                return {
                                    "provider": "Pexels",
                                    "video_id": v.get("id"),
                                    "page_url": v.get("url"),
                                    "creator": (v.get("user") or {}).get("name"),
                                    "license": "Pexels Free License (unwatermarked, commercial use permitted)",
                                    "query": q,
                                    "source_dims": f"{chosen_f.get('width')}x{chosen_f.get('height')}",
                                    "source_fps": round(raw_fps, 2),
                                    "source_duration": v.get("duration"),
                                }
                except Exception as e:
                    print(f"[stock] Pexels '{q}' (portrait={strict_portrait}) failed: {e}", flush=True)

    if pixabay_key:
        for q in queries:
            try:
                r = requests.get("https://pixabay.com/api/videos/", params={"key": pixabay_key, "q": q, "per_page": 20}, timeout=20)
                if r.status_code == 200:
                    for hit in r.json().get("hits", []):
                        vid_key = f"pixabay:{hit.get('id')}"
                        if vid_key in used_ids or (hit.get("duration") or 0) < min_duration:
                            continue
                        vids = hit.get("videos") or {}
                        chosen = vids.get("large") or vids.get("medium")
                        if chosen and chosen.get("url"):
                            dl = requests.get(chosen["url"], timeout=60)
                            if dl.status_code == 200 and len(dl.content) > 100_000:
                                out_raw.write_bytes(dl.content)
                                raw_fps = probe_video_fps(out_raw)
                                if raw_fps < 23.0:
                                    continue
                                used_ids.add(vid_key)
                                return {
                                    "provider": "Pixabay",
                                    "video_id": hit.get("id"),
                                    "page_url": hit.get("pageURL"),
                                    "creator": hit.get("user"),
                                    "license": "Pixabay Content License (unwatermarked, commercial use permitted)",
                                    "query": q,
                                    "source_fps": round(raw_fps, 2),
                                    "source_duration": hit.get("duration"),
                                }
            except Exception as e:
                print(f"[stock] Pixabay '{q}' failed: {e}", flush=True)

    raise RuntimeError(f"Could not fetch unique unwatermarked stock clip for {queries}")


def find_word_start(words: list[dict], needle: str, fallback: float) -> float:
    clean = needle.lower()
    for w in words:
        if clean in "".join(ch for ch in w["word"].lower() if ch.isalnum()):
            return float(w["start"])
    return fallback


def build_master_audio(beat_results: list[dict], timeline: dict, assets: dict, work_dir: Path, manifest: dict | None = None) -> Path:
    total_dur = timeline["total_duration"]
    beats = timeline["beats"]
    custom_mode = bool(manifest and manifest.get("custom_pipeline_mode", False))
    last_words = beats[-1].get("words") or []

    if custom_mode and last_words:
        end_t = float(last_words[-1]["end"]) + 0.08
    elif manifest and manifest.get("sfx_cues"):
        end_t = find_word_start(beats[-1]["words"], "learn", beats[-1]["start"])
    else:
        end_t = beats[-1]["start"]

    bgm_vo = float((manifest or {}).get("bgm_narration_vol", 0.095 if custom_mode else 0.21))
    bgm_out = float((manifest or {}).get("bgm_outro_vol", 0.21 if custom_mode else 0.27))
    bgm_delta = max(0.0, bgm_out - bgm_vo)
    fade_out_d = 0.45 if custom_mode else 0.80

    inputs = ["-i", str(assets["bgm"])]
    filters = [
        f"[0:a]atrim=0:{total_dur:.3f},aformat=sample_rates=48000:channel_layouts=stereo,"
        f"afade=t=in:st=0:d=0.30,afade=t=out:st={max(0, total_dur-fade_out_d):.3f}:d={fade_out_d:.2f},"
        f"volume='if(lt(t,{end_t:.2f}),{bgm_vo:.3f},min({bgm_out:.3f},{bgm_vo:.3f}+{bgm_delta:.3f}*(t-{end_t:.2f})/0.45))':eval=frame[bgm]"
    ]
    mix_labels = ["[bgm]"]

    idx = 1
    for br, b in zip(beat_results, beats):
        inputs.extend(["-i", br["audio"]])
        delay_ms = int(round(b["start"] * 1000))
        lbl = f"vo{idx}"
        filters.append(f"[{idx}:a]aformat=sample_rates=48000:channel_layouts=stereo,volume=1.32,adelay={delay_ms}|{delay_ms}[{lbl}]")
        mix_labels.append(f"[{lbl}]")
        idx += 1

    if manifest and manifest.get("sfx_cues"):
        beat_map = {b["id"]: b for b in beats}
        sfx_events = []
        for cue in manifest["sfx_cues"]:
            b = beat_map[cue["beat_id"]]
            if cue.get("word"):
                t_at = find_word_start(b["words"], cue["word"], b["start"] + 0.25) + float(cue.get("offset", 0.0))
            else:
                t_at = b["start"] + float(cue.get("offset", 0.0))
            t_at = max(0.0, min(total_dur - 0.05, t_at))
            sfx_events.append((
                assets[cue["sfx"]],
                t_at,
                float(cue.get("volume", 0.70)),
                float(cue.get("trim", 0.15)),
            ))
    else:
        sfx_events = [
            (assets["pop"], find_word_start(beats[0]["words"], "zero", beats[0]["start"] + 2.5), 0.72, 0.08),
            (assets["whoosh"], max(0.0, beats[1]["start"] - 0.12), 0.34, 0.50),
            (assets["pop"], find_word_start(beats[1]["words"], "hours", beats[1]["start"] + 0.3), 0.65, 0.08),
            (assets["pop"], find_word_start(beats[2]["words"], "froze", beats[2]["start"] + 0.6), 0.75, 0.08),
            (assets["whoosh"], max(0.0, beats[3]["start"] - 0.12), 0.34, 0.50),
            (assets["bloop"], find_word_start(beats[3]["words"], "doing", beats[3]["start"] + 1.2), 0.85, 0.10),
            (assets["pop"], beats[4]["start"] + 0.02, 0.70, 0.08),
            (assets["click"], beats[4]["start"] + 0.68 * (beats[4]["stock_window_start"] - beats[4]["start"]), 0.45, 0.35),
            (assets["bloop"], beats[5]["start"] + 0.04, 0.75, 0.10),
            (assets["pop"], find_word_start(beats[5]["words"], "follow", beats[5]["start"] + 1.0), 0.72, 0.08),
        ]

    for s_path, t_at, vol, trim_d in sfx_events:
        inputs.extend(["-i", str(s_path)])
        delay_ms = int(round(max(0.0, t_at) * 1000))
        lbl = f"sfx{idx}"
        filters.append(f"[{idx}:a]atrim=0:{trim_d:.3f},aformat=sample_rates=48000:channel_layouts=stereo,volume={vol},adelay={delay_ms}|{delay_ms}[{lbl}]")
        mix_labels.append(f"[{lbl}]")
        idx += 1

    n_mix = len(mix_labels)
    filter_str = ";".join(filters) + f";{''.join(mix_labels)}amix=inputs={n_mix}:duration=first:normalize=0,loudnorm=I=-14:TP=-1.5:LRA=9[outa]"
    master_wav = work_dir / "master_audio.wav"
    run_cmd(["ffmpeg", "-y", *inputs, "-filter_complex", filter_str, "-map", "[outa]", "-t", f"{total_dur:.3f}", str(master_wav)])
    return master_wav


def main():
    manifest_path = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "manifests" / "watch-later-graveyard.json"
    if not manifest_path.is_absolute():
        manifest_path = ROOT / manifest_path

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("long_form_mode"):
        import produce_long_video
        produce_long_video.run_pipeline(manifest_path, manifest)
        return
    if manifest["voiceover"].get("allow_cloning"):
        raise RuntimeError("Voice cloning is disabled until adult review is completed.")

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    work_dir = OUTPUT_DIR / "_work"
    if work_dir.exists():
        shutil.rmtree(work_dir)
    work_dir.mkdir(parents=True)

    ensure_fonts()
    assets = prepare_brand_and_audio_assets(manifest, work_dir)

    custom_mode = bool(manifest.get("custom_pipeline_mode", False))
    beats_cfg = manifest["voiceover"]["beats"]
    tts_speed = float(manifest["voiceover"].get("speed", 1.12))
    edge_rate = manifest["voiceover"].get("edge_rate", "+10%")
    try:
        beat_results, tts_used = synthesize_elevenlabs(
            beats_cfg, manifest["voiceover"].get("preferred_voices", []), work_dir,
            speed=tts_speed, trim_silence=custom_mode,
        )
    except Exception as e:
        print(f"[tts] ElevenLabs unavailable ({e}); falling back to edge-tts.", flush=True)
        beat_results, tts_used = synthesize_edge_tts(beats_cfg, work_dir, rate=edge_rate, trim_silence=custom_mode)

    fps = int(manifest.get("fps", 60))
    cursor_f = 0
    timeline_beats = []
    for cfg, br in zip(beats_cfg, beat_results):
        raw_dur = br["audio_dur"] + float(cfg.get("pause_after", 0.10))
        n_frames = max(1, int(round(raw_dur * fps))) if custom_mode else None
        cursor_t = cursor_f / fps if custom_mode else (timeline_beats[-1]["end"] if timeline_beats else 0.0)
        dur = (n_frames / fps) if custom_mode else raw_dur
        words = [{"word": w["word"], "start": round(cursor_t + w["start"], 3), "end": round(cursor_t + w["end"], 3)} for w in br["words"]]
        beat_obj = {
            "id": cfg["id"],
            "scene": cfg["scene"],
            "start": round(cursor_t, 4),
            "end": round(cursor_t + dur, 4),
            "duration": round(dur, 4),
            "words": words,
        }
        if custom_mode:
            beat_obj["start_frame"] = cursor_f
            beat_obj["end_frame"] = cursor_f + n_frames
            beat_obj["n_frames"] = n_frames
        if not custom_mode and cfg["id"] == "solution_ui":
            proj_t = find_word_start(words, "real", find_word_start(words, "projects", cursor_t + dur * 0.45))
            beat_obj["stock_window_start"] = round(proj_t, 3)
            beat_obj["stock_window_end"] = round(cursor_t + dur, 3)
        timeline_beats.append(beat_obj)
        if custom_mode:
            cursor_f += n_frames

    total_duration = (cursor_f / fps) if custom_mode else timeline_beats[-1]["end"]
    timeline = {"total_duration": round(total_duration, 4), "tts_provider": tts_used, "beats": timeline_beats}
    (OUTPUT_DIR / "timeline.json").write_text(json.dumps(timeline, indent=2), encoding="utf-8")
    print(f"[timeline] Total duration: {timeline['total_duration']}s ({tts_used})", flush=True)
    for bi, tb in enumerate(timeline_beats):
        print(f"[beat] {bi} ({tb['id']}): {tb['start']:.3f}s -> {tb['end']:.3f}s (dur={tb['duration']:.3f}s)", flush=True)

    if custom_mode:
        used_ids = set(manifest.get("exclude_stock_ids") or [])
        stock_windows = []
        for slot_idx, (cfg, tb) in enumerate(zip(beats_cfg, timeline_beats)):
            if cfg.get("stock_queries") or cfg.get("stock_query"):
                queries = cfg.get("stock_queries") or [cfg["stock_query"], cfg.get("fallback_query", cfg["stock_query"])]
                stock_windows.append((
                    slot_idx,
                    tb["start"],
                    tb["end"],
                    queries,
                    cfg.get("camera_motion", "push_in"),
                    cfg.get("color_grade", "moody"),
                    tb["n_frames"],
                ))
    else:
        used_ids = {"pexels:6803592"}
        stock_windows = [
            (0, timeline_beats[0]["start"], timeline_beats[0]["end"], [beats_cfg[0]["stock_query"], beats_cfg[0]["fallback_query"]], "push_in_strong", "moody", None),
            (1, timeline_beats[1]["start"], timeline_beats[1]["end"], [beats_cfg[1]["stock_query"], beats_cfg[1]["fallback_query"]], "push_in", "moody", None),
            (2, timeline_beats[2]["start"], timeline_beats[2]["end"], [beats_cfg[2]["stock_query"], beats_cfg[2]["fallback_query"]], "pull_back", "moody", None),
            (4, timeline_beats[4]["stock_window_start"], timeline_beats[4]["stock_window_end"], [beats_cfg[4]["stock_query"], beats_cfg[4]["fallback_query"]], "push_in", "moody", None),
        ]

    width = int(manifest.get("width", 1080))
    height = int(manifest.get("height", 1920))

    attributions = []
    norm_clips = []
    norm_by_beat: dict[int, Path] = {}
    for slot_idx, t0, t1, queries, cam_mode, grade_mode, exact_n_frames in stock_windows:
        raw_p = work_dir / f"stock_raw_{slot_idx}.mp4"
        norm_p = work_dir / f"stock_norm_{slot_idx}.mp4"
        needed_dur = (exact_n_frames / fps) if exact_n_frames is not None else (t1 - t0)
        eq_vf = "eq=saturation=1.02:brightness=0.01:contrast=1.05" if grade_mode == "warm" else "eq=saturation=0.92:brightness=-0.01:contrast=1.08"
        chosen_meta = None
        for attempt in range(5):
            meta = fetch_stock_clip(queries, raw_p, used_ids, min_duration=max(7.0, needed_dur + 3.3))
            raw_dur = probe_duration(raw_p)
            skip_s = 0.30 if raw_dur > needed_dur + 2.5 else 0.0
            if raw_dur - skip_s < needed_dur + 0.15:
                skip_s = 0.0
            clip_dur = max(0.6, needed_dur + (0.0 if exact_n_frames is not None else 0.45))
            zoom_dur = max(clip_dur + 0.50, 3.2)
            # Keep camera zoom + subtle horizontal drift moving continuously across the full beat
            if cam_mode == "push_in_strong":
                cam_vf = f"scale='{width}*(1+0.14*min(1,t/{zoom_dur:.3f}))':'-2':eval=frame,crop={width}:{height}:'(iw-{width})*(0.5+0.20*(min(1,t/{zoom_dur:.3f})-0.5))':'(ih-{height})/2'"
            elif cam_mode == "push_in":
                cam_vf = f"scale='{width}*(1+0.10*min(1,t/{zoom_dur:.3f}))':'-2':eval=frame,crop={width}:{height}:'(iw-{width})*(0.5+0.18*(min(1,t/{zoom_dur:.3f})-0.5))':'(ih-{height})/2'"
            else:
                cam_vf = f"scale='{width}*(1.10-0.10*min(1,t/{zoom_dur:.3f}))':'-2':eval=frame,crop={width}:{height}:'(iw-{width})*(0.5-0.18*(min(1,t/{zoom_dur:.3f})-0.5))':'(ih-{height})/2'"

            if exact_n_frames is not None:
                # Custom mode: NO tpad clone tail; strictly exact_n_frames of moving footage
                vf = (
                    f"scale={width}:{height}:force_original_aspect_ratio=increase,crop={width}:{height},"
                    f"fps={fps},{cam_vf},{eq_vf},format=yuv420p"
                )
                run_cmd([
                    "ffmpeg", "-y", "-ss", f"{skip_s:.2f}", "-i", str(raw_p),
                    "-vf", vf,
                    "-frames:v", str(exact_n_frames),
                    "-an", "-c:v", "libx264", "-preset", "fast", "-crf", "16",
                    "-pix_fmt", "yuv420p", "-fps_mode", "cfr", "-r", str(fps),
                    "-video_track_timescale", "15360", str(norm_p),
                ])
                st_info = probe_video_stream(norm_p)
                if st_info["nb_frames"] != exact_n_frames:
                    print(f"[stock] Warning: Beat {slot_idx} #{meta['video_id']} yielded {st_info['nb_frames']} != {exact_n_frames} frames, retrying...", flush=True)
                    if attempt == 4:
                        raise RuntimeError(f"Beat {slot_idx} stock clip frame count mismatch: {st_info['nb_frames']} != {exact_n_frames}")
                    continue
                check_dur = exact_n_frames / fps
            else:
                vf = (
                    f"scale={width}:{height}:force_original_aspect_ratio=increase,crop={width}:{height},"
                    f"fps={fps},{cam_vf},{eq_vf},"
                    f"tpad=stop_mode=clone:stop_duration=0.6,format=yuv420p"
                )
                run_cmd([
                    "ffmpeg", "-y", "-ss", f"{skip_s:.2f}", "-i", str(raw_p),
                    "-t", f"{clip_dur:.3f}",
                    "-vf", vf,
                    "-an", "-c:v", "libx264", "-preset", "fast", "-crf", "16", "-r", str(fps), str(norm_p),
                ])
                check_dur = t1 - t0

            st_frz = run_cmd(["ffmpeg", "-t", f"{check_dur:.3f}", "-i", str(norm_p), "-vf", "freezedetect=n=0.0018:d=0.35", "-f", "null", "-"], check=False)
            st_hits = re.findall(r"freeze_start:\s*([\d.]+)", st_frz.stderr)
            chosen_meta = meta
            if not st_hits or attempt == 4:
                if st_hits:
                    print(f"[stock] Warning: Beat {slot_idx} #{meta['video_id']} had static segment after attempt {attempt+1}: {st_hits}", flush=True)
                break
            print(f"[stock] Beat {slot_idx} #{meta['video_id']} had static segment {st_hits}, trying another clip...", flush=True)

        chosen_meta["beat_index"] = slot_idx
        chosen_meta["window"] = [round(t0, 3), round(t1, 3)]
        if exact_n_frames is not None:
            chosen_meta["n_frames"] = exact_n_frames
        attributions.append(chosen_meta)
        norm_clips.append((t0, t1, norm_p))
        norm_by_beat[slot_idx] = norm_p
        print(f"[stock] Beat {slot_idx}: {chosen_meta['provider']} #{chosen_meta['video_id']} ({chosen_meta.get('source_dims', '')}, {chosen_meta.get('source_fps')}fps, raw_dur={raw_dur:.2f}s, skip={skip_s:.2f}s, frames={exact_n_frames or 'legacy'})", flush=True)

    (OUTPUT_DIR / "attribution_manifest.json").write_text(json.dumps(attributions, indent=2), encoding="utf-8")

    master_wav = build_master_audio(beat_results, timeline, assets, work_dir, manifest=manifest)

    bitrate = manifest.get("video_bitrate", "22M")
    out_filename = manifest.get("output_filename", f"{manifest['id']}.mp4")
    out_mp4 = OUTPUT_DIR / out_filename
    template_rel = manifest.get("template", "templates/motion_scene.html")
    total_frames = cursor_f if custom_mode else int(math.ceil(timeline["total_duration"] * fps))

    base_track_p = None
    free_gb = shutil.disk_usage(work_dir).free / (1024 ** 3)
    use_disk_pngs = custom_mode and free_gb >= 4.0

    # Only build monolithic base_track.mp4 for the low-disk (<4GB) image2pipe fallback
    if custom_mode and not use_disk_pngs:
        seg_paths = []
        for bi, tb in enumerate(timeline_beats):
            nf = tb["n_frames"]
            if bi in norm_by_beat:
                seg_paths.append(norm_by_beat[bi])
            else:
                seg_p = work_dir / f"base_color_{bi}.mp4"
                run_cmd([
                    "ffmpeg", "-y", "-f", "lavfi",
                    "-i", f"color=c=#020B1F:s={width}x{height}:r={fps}",
                    "-frames:v", str(nf),
                    "-an", "-c:v", "libx264", "-preset", "fast", "-crf", "16",
                    "-pix_fmt", "yuv420p", "-fps_mode", "cfr", "-r", str(fps),
                    "-video_track_timescale", "15360", str(seg_p),
                ])
                seg_paths.append(seg_p)

        base_track_p = work_dir / "base_track.mp4"
        concat_inputs = []
        concat_labels = []
        for si, sp in enumerate(seg_paths):
            concat_inputs.extend(["-i", str(sp)])
            concat_labels.append(f"[{si}:v]setpts=PTS-STARTPTS[cv{si}]")
        concat_in = "".join(f"[cv{si}]" for si in range(len(seg_paths)))
        concat_fc = ";".join(concat_labels) + f";{concat_in}concat=n={len(seg_paths)}:v=1:a=0,format=yuv420p[basev]"
        run_cmd([
            "ffmpeg", "-y", *concat_inputs,
            "-filter_complex", concat_fc,
            "-map", "[basev]",
            "-an", "-c:v", "libx264", "-preset", "fast", "-crf", "14",
            "-pix_fmt", "yuv420p", "-fps_mode", "cfr", "-r", str(fps),
            "-video_track_timescale", "15360", str(base_track_p),
        ])
        bt_info = probe_video_stream(base_track_p)
        print(f"[base-track] Verified {bt_info} (expected {total_frames} frames)", flush=True)
        assert bt_info["nb_frames"] == total_frames, f"base_track.mp4 frame mismatch: {bt_info['nb_frames']} != {total_frames}"
        assert bt_info["r_frame_rate"] == f"{fps}/1", f"base_track.mp4 bad r_frame_rate: {bt_info}"

    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(ROOT))
    handler.log_message = lambda *args, **kwargs: None

    class QuietTCPServer(socketserver.TCPServer):
        allow_reuse_address = True

    ffmpeg_log_path = work_dir / "ffmpeg_render.log"
    with QuietTCPServer(("127.0.0.1", 0), handler) as httpd:
        port = httpd.server_address[1]
        threading.Thread(target=httpd.serve_forever, daemon=True).start()

        print(f"[render-mode] custom_mode={custom_mode} use_disk_pngs={use_disk_pngs} free_gb={free_gb:.1f}", flush=True)

        if use_disk_pngs:
            ov_dir = work_dir / "ov_frames"
            if ov_dir.exists():
                shutil.rmtree(ov_dir)
            ov_dir.mkdir(parents=True)

            total_png_bytes = 0
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True, args=CHROMIUM_ARGS)
                page = browser.new_page(viewport={"width": width, "height": height}, device_scale_factor=1)
                page.goto(f"http://127.0.0.1:{port}/{template_rel}", wait_until="networkidle")
                page.evaluate("t => window.initTimeline(t)", timeline)
                page.evaluate("() => document.fonts.ready")

                img_check = page.evaluate("() => Array.from(document.images).map(i => ({src: i.src, ok: i.complete && i.naturalWidth > 0, w: i.naturalWidth}))")
                assert all(x["ok"] for x in img_check), f"Broken image asset detected: {img_check}"
                print(f"[qa-pre] All images verified: {img_check}", flush=True)

                cdp = page.context.new_cdp_session(page)
                cdp.send("Emulation.setDefaultBackgroundColorOverride", {"color": {"r": 0, "g": 0, "b": 0, "a": 0}})

                prev_beat_idx = -1
                prev_png_bytes = b""
                prev_sha = ""
                for frame_idx in range(total_frames):
                    t_cur = frame_idx / fps
                    cur_beat_idx = next((i for i, tb in enumerate(timeline_beats) if tb["start_frame"] <= frame_idx < tb["end_frame"]), len(timeline_beats) - 1)
                    is_cut = cur_beat_idx != prev_beat_idx
                    if is_cut:
                        page.evaluate("t => { window.setFrame(t); void document.body.offsetHeight; return new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r))); }", t_cur)
                    else:
                        page.evaluate("t => { window.setFrame(t); void document.body.offsetHeight; }", t_cur)

                    res = cdp.send("Page.captureScreenshot", {"format": "png", "optimizeForSpeed": True, "fromSurface": True})
                    png_bytes = base64.b64decode(res["data"])
                    cur_sha = hashlib.sha1(png_bytes).hexdigest()[:10]
                    retries = 0
                    while is_cut and prev_sha and cur_sha == prev_sha and retries < 3:
                        retries += 1
                        page.evaluate("t => { window.setFrame(t); void document.body.offsetHeight; return new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r))); }", t_cur)
                        res = cdp.send("Page.captureScreenshot", {"format": "png", "optimizeForSpeed": True, "fromSurface": True})
                        png_bytes = base64.b64decode(res["data"])
                        cur_sha = hashlib.sha1(png_bytes).hexdigest()[:10]

                    assert len(png_bytes) > 1000 and png_bytes[:8] == b"\x89PNG\r\n\x1a\n" and b"IEND" in png_bytes[-16:], f"Invalid/truncated PNG at frame {frame_idx}: {len(png_bytes)} bytes"
                    if is_cut:
                        print(f"[cut] beat={prev_beat_idx}->{cur_beat_idx} f={frame_idx} t={t_cur:.4f}s bytes={len(prev_png_bytes)}->{len(png_bytes)} sha={cur_sha} changed={cur_sha != prev_sha} retries={retries}", flush=True)
                        prev_beat_idx = cur_beat_idx

                    (ov_dir / f"ov_{frame_idx:05d}.png").write_bytes(png_bytes)
                    total_png_bytes += len(png_bytes)
                    prev_png_bytes = png_bytes
                    prev_sha = cur_sha
                    if frame_idx % 240 == 0:
                        print(f"[render] Frame {frame_idx}/{total_frames}", flush=True)

                browser.close()
            httpd.shutdown()
            print(f"[render-ov] Wrote {total_frames} PNGs ({total_png_bytes / (1024*1024):.1f} MB); compositing per-beat segments with Chromium closed...", flush=True)
            master_dur = probe_duration(master_wav)
            ov_files = sorted(ov_dir.glob("ov_*.png"))
            assert len(ov_files) == total_frames, f"ov_frames file count mismatch: {len(ov_files)} != {total_frames}"
            assert abs(master_dur - (total_frames / fps)) < 0.5, f"master_audio.wav duration mismatch: {master_dur:.3f}s vs {total_frames/fps:.3f}s"

            def _summarize_ff(stderr_text: str) -> str:
                keep = [
                    ln.strip() for ln in (stderr_text or "").splitlines()
                    if re.search(r"error|warning|invalid|corrupt|failed|could not|skipping|discarding|truncat|eof|frame=|out_time|ov_\d{5}", ln, re.I)
                ]
                return " | ".join(keep[-18:])[:1400]

            final_segs = []
            seg_logs = []
            for bi, tb in enumerate(timeline_beats):
                sf = tb["start_frame"]
                nf = tb["n_frames"]
                seg_out = work_dir / f"final_seg_{bi}.mp4"
                is_stock = bi in norm_by_beat
                if is_stock:
                    seg_cmd = [
                        "ffmpeg", "-y",
                        "-i", str(norm_by_beat[bi]),
                        "-framerate", str(fps), "-start_number", str(sf), "-i", str(ov_dir / "ov_%05d.png"),
                        "-filter_complex", "[0:v]setpts=PTS-STARTPTS[b];[1:v]setpts=PTS-STARTPTS,format=rgba[o];[b][o]overlay=0:0,format=yuv420p[v]",
                        "-map", "[v]", "-frames:v", str(nf),
                        "-an", "-c:v", "libx264", "-preset", "fast", "-crf", "14",
                        "-pix_fmt", "yuv420p", "-fps_mode", "cfr", "-r", str(fps),
                        "-video_track_timescale", "15360", str(seg_out),
                    ]
                else:
                    seg_cmd = [
                        "ffmpeg", "-y",
                        "-framerate", str(fps), "-start_number", str(sf), "-i", str(ov_dir / "ov_%05d.png"),
                        "-vf", "format=rgba,format=yuv420p",
                        "-frames:v", str(nf),
                        "-an", "-c:v", "libx264", "-preset", "fast", "-crf", "14",
                        "-pix_fmt", "yuv420p", "-fps_mode", "cfr", "-r", str(fps),
                        "-video_track_timescale", "15360", str(seg_out),
                    ]
                s_res = run_cmd(seg_cmd, check=False)
                s_info = probe_video_stream(seg_out) if (s_res.returncode == 0 and seg_out.exists()) else {"nb_frames": -1}
                seg_logs.append(f"--- seg {bi} ({tb['id']}, stock={is_stock}, rc={s_res.returncode}, nb={s_info['nb_frames']}/{nf}) ---\n{s_res.stderr or ''}")

                if s_res.returncode != 0 or s_info["nb_frames"] != nf:
                    print(f"[seg-fallback] Beat {bi} ({tb['id']}, f={sf}..{sf+nf-1}): FFmpeg PNG path gave {s_info['nb_frames']}/{nf} (rc={s_res.returncode}); notes={_summarize_ff(s_res.stderr)} -> retrying via PIL rgb24 rawvideo!", flush=True)
                    from PIL import Image
                    frame_bytes_len = width * height * 3
                    dec_proc = None
                    if is_stock:
                        dec_proc = subprocess.Popen(
                            ["ffmpeg", "-v", "error", "-i", str(norm_by_beat[bi]), "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                        )
                    enc_log = work_dir / f"seg_{bi}_pil.log"
                    with open(enc_log, "wb") as ef:
                        enc_proc = subprocess.Popen([
                            "ffmpeg", "-y", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{width}x{height}", "-r", str(fps), "-i", "-",
                            "-frames:v", str(nf), "-an", "-c:v", "libx264", "-preset", "fast", "-crf", "14",
                            "-pix_fmt", "yuv420p", "-fps_mode", "cfr", "-r", str(fps),
                            "-video_track_timescale", "15360", str(seg_out),
                        ], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=ef)
                        solid_bg = Image.new("RGBA", (width, height), (2, 11, 31, 255))
                        for k in range(nf):
                            ov_im = Image.open(ov_dir / f"ov_{sf + k:05d}.png").convert("RGBA")
                            if is_stock and dec_proc is not None:
                                raw = dec_proc.stdout.read(frame_bytes_len)
                                if len(raw) != frame_bytes_len:
                                    raise RuntimeError(f"Stock rawvideo ended early on beat {bi} frame {k}/{nf}: {len(raw)} bytes")
                                bg_im = Image.frombytes("RGB", (width, height), raw).convert("RGBA")
                            else:
                                bg_im = solid_bg
                            enc_proc.stdin.write(Image.alpha_composite(bg_im, ov_im).convert("RGB").tobytes())
                        enc_proc.stdin.close()
                        enc_rc = enc_proc.wait()
                    if dec_proc is not None:
                        dec_proc.stdout.close()
                        dec_proc.wait()
                    s_info = probe_video_stream(seg_out) if (enc_rc == 0 and seg_out.exists()) else {"nb_frames": -1}
                    assert enc_rc == 0 and s_info["nb_frames"] == nf, f"PIL fallback failed for beat {bi}: rc={enc_rc} nb={s_info['nb_frames']}/{nf}\n{enc_log.read_text(errors='ignore')[-1500:]}"
                    print(f"[seg] Beat {bi} ({tb['id']}) verified via PIL-rgb24: {s_info['nb_frames']}/{nf} frames", flush=True)
                else:
                    print(f"[seg] Beat {bi} ({tb['id']}, stock={is_stock}) verified: {s_info['nb_frames']}/{nf} frames", flush=True)
                final_segs.append(seg_out)

            # Final concat of verified video segments + master_audio.wav (zero overlay / zero image2!)
            c_in, c_lbl = [], []
            for si, sp in enumerate(final_segs):
                c_in.extend(["-i", str(sp)])
                c_lbl.append(f"[{si}:v]setpts=PTS-STARTPTS[fv{si}]")
            c_fc = ";".join(c_lbl) + ";" + "".join(f"[fv{si}]" for si in range(len(final_segs))) + f"concat=n={len(final_segs)}:v=1:a=0,format=yuv420p[vout]"
            ff_cmd = [
                "ffmpeg", "-y", *c_in, "-i", str(master_wav),
                "-filter_complex", c_fc,
                "-map", "[vout]", "-map", f"{len(final_segs)}:a",
                "-c:v", "libx264", "-preset", "fast", "-pix_fmt", "yuv420p",
                "-fps_mode", "cfr", "-r", str(fps), "-b:v", bitrate, "-maxrate", "28M", "-bufsize", "44M",
                "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart",
                "-frames:v", str(total_frames),
                str(out_mp4),
            ]
            ff_res = run_cmd(ff_cmd, check=False)
            ffmpeg_log_path.write_text("\n".join(seg_logs) + "\n--- final concat ---\n" + (ff_res.stderr or ""), encoding="utf-8", errors="ignore")
            shutil.rmtree(ov_dir, ignore_errors=True)
            if ff_res.returncode != 0:
                raise RuntimeError(f"FFmpeg final concat failed ({ff_res.returncode}):\n{_summarize_ff(ff_res.stderr)}\n{(ff_res.stderr or '')[-1200:]}")
            out_check = probe_video_stream(out_mp4)
            out_dur = probe_duration(out_mp4)
            print(f"[out-probe] nb_frames={out_check['nb_frames']} r={out_check['r_frame_rate']} avg={out_check['avg_frame_rate']} dur={out_dur:.3f}s master_dur={master_dur:.3f}s", flush=True)
            if out_check["nb_frames"] != total_frames or out_dur < (total_frames / fps) - 0.5:
                raise RuntimeError(
                    f"FFmpeg final concat truncated: nb_frames={out_check['nb_frames']}/{total_frames} dur={out_dur:.3f}s/{total_frames/fps:.3f}s: {_summarize_ff(ff_res.stderr)}"
                )
        else:
            if custom_mode and base_track_p is not None:
                ff_cmd = [
                    "ffmpeg", "-y",
                    "-i", str(base_track_p),
                    "-f", "image2pipe", "-vcodec", "png", "-r", str(fps), "-i", "-",
                    "-i", str(master_wav),
                ]
                fc_parts = [
                    "[0:v]setpts=PTS-STARTPTS[base0]",
                    "[1:v]setpts=PTS-STARTPTS[ov0]",
                    "[base0][ov0]overlay=0:0:shortest=1,format=yuv420p[vout]",
                ]
                aud_idx = 2
            else:
                ff_cmd = ["ffmpeg", "-y", "-f", "lavfi", "-i", f"color=c=#020B1F:s={width}x{height}:r={fps}:d={timeline['total_duration']:.4f}"]
                fc_parts = []
                last_v = "[0:v]"
                inp_idx = 1
                for t0, t1, cp in norm_clips:
                    ff_cmd.extend(["-i", str(cp)])
                    shifted = f"[st{inp_idx}]"
                    nxt = f"[base{inp_idx}]"
                    fc_parts.append(f"[{inp_idx}:v]setpts=PTS-STARTPTS+{t0:.4f}/TB{shifted}")
                    fc_parts.append(f"{last_v}{shifted}overlay=0:0:enable='between(t,{t0:.4f},{t1:.4f})':eof_action=repeat{nxt}")
                    last_v = nxt
                    inp_idx += 1

                ff_cmd.extend(["-f", "image2pipe", "-vcodec", "png", "-r", str(fps), "-i", "-", "-i", str(master_wav)])
                png_idx = inp_idx
                aud_idx = inp_idx + 1
                fc_parts.append(f"{last_v}[{png_idx}:v]overlay=0:0:shortest=1,format=yuv420p[vout]")

            ff_cmd.extend([
                "-filter_complex", ";".join(fc_parts),
                "-map", "[vout]", "-map", f"{aud_idx}:a",
                "-c:v", "libx264", "-preset", "fast", "-pix_fmt", "yuv420p",
                "-fps_mode", "cfr", "-r", str(fps), "-b:v", bitrate, "-maxrate", "28M", "-bufsize", "44M",
                "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart",
                "-frames:v", str(total_frames),
                str(out_mp4),
            ])

            with open(ffmpeg_log_path, "wb") as ff_log:
                ff_proc = subprocess.Popen(ff_cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=ff_log)
                with sync_playwright() as p:
                    browser = p.chromium.launch(headless=True, args=CHROMIUM_ARGS)
                    page = browser.new_page(viewport={"width": width, "height": height}, device_scale_factor=1)
                    page.goto(f"http://127.0.0.1:{port}/{template_rel}", wait_until="networkidle")
                    page.evaluate("t => window.initTimeline(t)", timeline)
                    page.evaluate("() => document.fonts.ready")

                    img_check = page.evaluate("() => Array.from(document.images).map(i => ({src: i.src, ok: i.complete && i.naturalWidth > 0, w: i.naturalWidth}))")
                    assert all(x["ok"] for x in img_check), f"Broken image asset detected: {img_check}"
                    print(f"[qa-pre] All images verified: {img_check}", flush=True)

                    cdp = page.context.new_cdp_session(page)
                    cdp.send("Emulation.setDefaultBackgroundColorOverride", {"color": {"r": 0, "g": 0, "b": 0, "a": 0}})

                    prev_beat_idx = -1
                    prev_png_bytes = b""
                    prev_sha = ""
                    for frame_idx in range(total_frames):
                        t_cur = frame_idx / fps
                        if custom_mode:
                            cur_beat_idx = next((i for i, tb in enumerate(timeline_beats) if tb["start_frame"] <= frame_idx < tb["end_frame"]), len(timeline_beats) - 1)
                        else:
                            cur_beat_idx = next((i for i, tb in enumerate(timeline_beats) if tb["start"] <= t_cur < tb["end"]), len(timeline_beats) - 1)

                        is_cut = cur_beat_idx != prev_beat_idx
                        if is_cut:
                            page.evaluate("t => { window.setFrame(t); void document.body.offsetHeight; return new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r))); }", t_cur)
                        else:
                            page.evaluate("t => { window.setFrame(t); void document.body.offsetHeight; }", t_cur)

                        res = cdp.send("Page.captureScreenshot", {"format": "png", "optimizeForSpeed": True, "fromSurface": True})
                        png_bytes = base64.b64decode(res["data"])
                        cur_sha = hashlib.sha1(png_bytes).hexdigest()[:10]
                        retries = 0
                        while is_cut and prev_sha and cur_sha == prev_sha and retries < 3:
                            retries += 1
                            page.evaluate("t => { window.setFrame(t); void document.body.offsetHeight; return new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r))); }", t_cur)
                            res = cdp.send("Page.captureScreenshot", {"format": "png", "optimizeForSpeed": True, "fromSurface": True})
                            png_bytes = base64.b64decode(res["data"])
                            cur_sha = hashlib.sha1(png_bytes).hexdigest()[:10]

                        if is_cut:
                            print(f"[cut] beat={prev_beat_idx}->{cur_beat_idx} f={frame_idx} t={t_cur:.4f}s bytes={len(prev_png_bytes)}->{len(png_bytes)} sha={cur_sha} changed={cur_sha != prev_sha} retries={retries}", flush=True)
                            prev_beat_idx = cur_beat_idx

                        prev_png_bytes = png_bytes
                        prev_sha = cur_sha
                        try:
                            ff_proc.stdin.write(png_bytes)
                        except BrokenPipeError as bp_err:
                            ff_rc = ff_proc.poll()
                            ff_tail = ffmpeg_log_path.read_text(errors="ignore")[-2500:] if ffmpeg_log_path.exists() else ""
                            raise RuntimeError(f"FFmpeg pipe closed early at frame {frame_idx}/{total_frames} (t={t_cur:.4f}s, png={len(png_bytes)}B, rc={ff_rc}):\n{ff_tail}") from bp_err
                        if frame_idx % 240 == 0:
                            print(f"[render] Frame {frame_idx}/{total_frames}", flush=True)

                    browser.close()
                ff_proc.stdin.close()
                ret = ff_proc.wait()

            httpd.shutdown()
            if ret != 0:
                raise RuntimeError(f"FFmpeg encode failed ({ret}):\n{ffmpeg_log_path.read_text(errors='ignore')[-2000:]}")

    probe = run_cmd(["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(out_mp4)])
    info = json.loads(probe.stdout)
    v_stream = next(s for s in info["streams"] if s["codec_type"] == "video")
    a_stream = next(s for s in info["streams"] if s["codec_type"] == "audio")

    total_dur_actual = float(info["format"]["duration"])
    frz_res = run_cmd(["ffmpeg", "-i", str(out_mp4), "-vf", "freezedetect=n=0.0015:d=0.45", "-f", "null", "-"], check=False)
    freeze_starts = [float(s) for s in re.findall(r"freeze_start:\s*([\d.]+)", frz_res.stderr)]
    freeze_durs = [float(d) for d in re.findall(r"freeze_duration:\s*([\d.]+)", frz_res.stderr)]
    if len(freeze_starts) > len(freeze_durs):
        freeze_durs.append(max(0.0, round(total_dur_actual - freeze_starts[-1], 4)))
    freeze_segments = [{"start": s, "duration": d} for s, d in zip(freeze_starts, freeze_durs)]

    qa = {
        "file": out_mp4.name,
        "size_bytes": out_mp4.stat().st_size,
        "duration_sec": float(info["format"]["duration"]),
        "width": v_stream["width"],
        "height": v_stream["height"],
        "r_frame_rate": v_stream["r_frame_rate"],
        "avg_frame_rate": v_stream["avg_frame_rate"],
        "video_codec": v_stream["codec_name"],
        "audio_codec": a_stream["codec_name"],
        "overall_bitrate_mbps": round(int(info["format"]["bit_rate"]) / 1_000_000, 2),
        "tts_provider": tts_used,
        "stock_clip_count": len(attributions),
        "freeze_events_gt_0_45s": len(freeze_segments),
        "freeze_segments": freeze_segments,
        "stock_attribution": attributions,
    }
    assert qa["width"] == 1080 and qa["height"] == 1920, f"Bad dimensions: {qa}"
    assert qa["r_frame_rate"] == "60/1", f"Bad fps: {qa}"
    assert qa["stock_clip_count"] >= 3, f"Expected >=3 stock clips: {qa}"
    assert qa["size_bytes"] > 1_000_000, "Output file suspiciously small"
    freeze_beats = []
    for fi, seg in enumerate(freeze_segments):
        s_t = seg["start"]
        e_t = s_t + seg["duration"]
        b_match = next((f"{tb['id']}({tb['start']}..{tb['end']})" for tb in timeline_beats if tb["start"] - 0.1 <= s_t <= tb["end"] + 0.1), "unknown")
        win_start = max(0.0, s_t - 0.15)
        win_end = min(total_dur_actual, e_t + 0.15)
        # Single-pass frame-exact pts_time + YAVG dump (no -ss seek rounding)
        sp = run_cmd([
            "ffmpeg", "-i", str(out_mp4),
            "-vf", f"select='between(t,{win_start:.4f},{win_end:.4f})',signalstats,metadata=print:key=lavfi.signalstats.YAVG:file=-",
            "-an", "-f", "null", "-",
        ], check=False)
        pts_list = re.findall(r"pts_time:([\d.]+)", sp.stdout + sp.stderr)
        yavg_vals = re.findall(r"YAVG=([\d.]+)", sp.stdout + sp.stderr)
        y_list = []
        last_printed = -999.0
        for pt_s, yv in zip(pts_list, yavg_vals):
            pt = float(pt_s)
            if pt - last_printed >= 0.048 or abs(pt - s_t) < 0.017 or abs(pt - e_t) < 0.017:
                y_list.append(f"{pt:.3f}s:{yv}")
                last_printed = pt

        diag_ts = [win_start, s_t, (s_t + e_t) / 2.0, max(0.0, e_t - 0.05), min(total_dur_actual - 0.05, win_end)]
        strip_imgs = []
        for dt in diag_ts:
            fp = work_dir / f"frz_{fi}_{dt:.2f}.png"
            run_cmd(["ffmpeg", "-y", "-ss", f"{dt:.3f}", "-i", str(out_mp4), "-frames:v", "1", "-vf", "scale=270:480", str(fp)], check=False)
            if fp.exists():
                strip_imgs.append(fp)
        if strip_imgs:
            try:
                from PIL import Image
                imgs = [Image.open(p) for p in strip_imgs]
                sheet = Image.new("RGB", (sum(im.width for im in imgs), imgs[0].height))
                x_off = 0
                for im in imgs:
                    sheet.paste(im, (x_off, 0))
                    x_off += im.width
                sheet.save(OUTPUT_DIR / f"freeze_check_strip_{fi}.png")
            except Exception as ex:
                print(f"[freeze-diag] Strip save skipped: {ex}", flush=True)
        print(f"[freeze-diag] seg={seg} end={e_t:.4f}s beat={b_match} fps={qa['r_frame_rate']}/{qa['avg_frame_rate']} YAVG={' | '.join(y_list)}", flush=True)
        freeze_beats.append({**seg, "end": round(e_t, 4), "beat": b_match, "yavg": y_list})
    assert qa["freeze_events_gt_0_45s"] == 0, f"Buffered/frozen frames detected: {freeze_beats}"
    if custom_mode:
        out_info = probe_video_stream(out_mp4)
        qa["nb_frames"] = out_info["nb_frames"]
        assert out_info["nb_frames"] == total_frames, f"Output frame count mismatch: {out_info['nb_frames']} != {total_frames}"
    if manifest.get("min_duration_sec") is not None:
        assert qa["duration_sec"] >= float(manifest["min_duration_sec"]), f"Duration too short: {qa['duration_sec']}\n{ffmpeg_log_path.read_text(errors='ignore')[-2000:] if ffmpeg_log_path.exists() else ''}"
    if manifest.get("max_duration_sec") is not None:
        assert qa["duration_sec"] <= float(manifest["max_duration_sec"]), f"Duration too long: {qa['duration_sec']}"

    (OUTPUT_DIR / "qa_report.json").write_text(json.dumps(qa, indent=2), encoding="utf-8")
    print("[qa] PASSED:", json.dumps(qa, indent=2), flush=True)


if __name__ == "__main__":
    main()
