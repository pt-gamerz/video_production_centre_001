#!/usr/bin/env python3
"""
Skillify Cloud Video Production Pipeline
Produces a 1080x1920 60fps MP4 from a manifest using:
- ElevenLabs pre-built TTS with word-level timestamps (NO voice cloning; edge-tts fallback)
- Unwatermarked real stock footage from Pexels / Pixabay with attribution manifest
- Deterministic HTML/CSS motion graphics & Skillify UI via Playwright + Chromium
- Procedural SaaS SFX + subtle ambient bed + FFmpeg 60fps compositing & QA
"""

import asyncio
import base64
import functools
import http.server
import json
import math
import os
import random
import shutil
import socketserver
import struct
import subprocess
import sys
import threading
import wave
from pathlib import Path

import requests
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
ASSETS_FONTS = ROOT / "assets" / "fonts"
OUTPUT_DIR = ROOT / "output"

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


def ensure_fonts():
    ASSETS_FONTS.mkdir(parents=True, exist_ok=True)
    for fname, url in FONT_URLS.items():
        dst = ASSETS_FONTS / fname
        if dst.exists() and dst.stat().st_size > 10_000:
            continue
        try:
            r = requests.get(url, timeout=20)
            if r.status_code == 200 and len(r.content) > 10_000:
                dst.write_bytes(r.content)
                print(f"[fonts] Downloaded {fname}", flush=True)
            else:
                print(f"[fonts] Warning: {fname} HTTP {r.status_code}", flush=True)
        except Exception as e:
            print(f"[fonts] Warning: failed to fetch {fname}: {e}", flush=True)


def alignment_to_words(alignment: dict) -> list[dict]:
    chars = alignment.get("characters") or []
    starts = alignment.get("character_start_times_seconds") or []
    ends = alignment.get("character_end_times_seconds") or []
    words = []
    buf = []
    w_start = None
    w_end = None
    for ch, s, e in zip(chars, starts, ends):
        if ch.isspace():
            if buf:
                words.append({"word": "".join(buf), "start": w_start, "end": w_end})
                buf = []
                w_start = None
                w_end = None
        else:
            if w_start is None:
                w_start = float(s)
            w_end = float(e)
            buf.append(ch)
    if buf:
        words.append({"word": "".join(buf), "start": w_start, "end": w_end})
    return words


def synthesize_elevenlabs(beats: list[dict], preferred_voices: list[str], out_dir: Path) -> tuple[list[dict], str]:
    api_key = os.environ.get("ELEVEN_LABS_API", "").strip()
    if not api_key:
        raise RuntimeError("ELEVEN_LABS_API not set")

    headers = {"xi-api-key": api_key}
    vr = requests.get("https://api.elevenlabs.io/v1/voices", headers=headers, timeout=20)
    if vr.status_code != 200:
        raise RuntimeError(f"ElevenLabs /v1/voices returned HTTP {vr.status_code}: {vr.text[:200]}")

    voices = vr.json().get("voices", [])
    premade = [v for v in voices if v.get("category") == "premade"] or voices
    chosen = None
    for pref in preferred_voices:
        for v in premade:
            if v.get("name", "").lower().startswith(pref.lower()):
                chosen = v
                break
        if chosen:
            break
    if not chosen:
        chosen = premade[0]

    voice_id = chosen["voice_id"]
    voice_name = chosen.get("name", voice_id)
    print(f"[tts] Using ElevenLabs pre-built voice: {voice_name} ({voice_id})", flush=True)

    results = []
    for idx, beat in enumerate(beats):
        payload = {
            "text": beat["text"],
            "model_id": "eleven_multilingual_v2",
            "voice_settings": {"stability": 0.45, "similarity_boost": 0.75, "style": 0.25},
        }
        if idx > 0:
            payload["previous_text"] = beats[idx - 1]["text"]
        if idx + 1 < len(beats):
            payload["next_text"] = beats[idx + 1]["text"]

        url = f"https://api.elevenlabs.io/v1/text-to-speech/{voice_id}/with-timestamps"
        r = requests.post(url, headers={**headers, "Content-Type": "application/json"}, json=payload, timeout=45)
        if r.status_code != 200:
            raise RuntimeError(f"ElevenLabs TTS beat {idx} returned HTTP {r.status_code}: {r.text[:250]}")

        data = r.json()
        audio_bytes = base64.b64decode(data["audio_base64"])
        mp3_path = out_dir / f"beat_{idx}.mp3"
        mp3_path.write_bytes(audio_bytes)
        dur = probe_duration(mp3_path)
        words = alignment_to_words(data.get("alignment") or {})
        results.append({"audio": str(mp3_path), "audio_dur": dur, "words": words})

    return results, f"elevenlabs:{voice_name}"


async def _edge_tts_beat(text: str, mp3_path: Path) -> list[dict]:
    import edge_tts
    comm = edge_tts.Communicate(text, voice="en-US-AndrewNeural", rate="+4%", boundary="WordBoundary")
    words = []
    with open(mp3_path, "wb") as f:
        async for chunk in comm.stream():
            if chunk["type"] == "audio":
                f.write(chunk["data"])
            elif chunk["type"] == "WordBoundary":
                start = chunk["offset"] / 10_000_000.0
                dur = chunk["duration"] / 10_000_000.0
                words.append({"word": chunk["text"], "start": start, "end": start + dur})
    return words


def synthesize_edge_tts(beats: list[dict], out_dir: Path) -> tuple[list[dict], str]:
    results = []
    for idx, beat in enumerate(beats):
        mp3_path = out_dir / f"beat_{idx}.mp3"
        words = asyncio.run(_edge_tts_beat(beat["text"], mp3_path))
        dur = probe_duration(mp3_path)
        if not words:
            tokens = beat["text"].split()
            step = dur / max(1, len(tokens))
            words = [{"word": t, "start": i * step, "end": (i + 1) * step} for i, t in enumerate(tokens)]
        results.append({"audio": str(mp3_path), "audio_dur": dur, "words": words})
    return results, "edge-tts:en-US-AndrewNeural"


def fetch_stock_clip(query: str, out_raw: Path) -> dict:
    pexels_key = os.environ.get("PEXELS_API_KEY", "").strip()
    pixabay_key = os.environ.get("PIXABAY_API_KEY", "").strip()

    queries = [query, "stressed developer laptop night", "student coding laptop"]
    if pexels_key:
        for q in queries:
            try:
                r = requests.get(
                    "https://api.pexels.com/videos/search",
                    headers={"Authorization": pexels_key},
                    params={"query": q, "orientation": "portrait", "per_page": 10},
                    timeout=20,
                )
                if r.status_code == 200:
                    for v in r.json().get("videos", []):
                        files = [
                            vf for vf in v.get("video_files", [])
                            if vf.get("file_type") == "video/mp4" and (vf.get("width") or 0) >= 720
                        ]
                        if not files:
                            continue
                        files.sort(key=lambda x: abs((x.get("width") or 0) - 1080))
                        chosen = files[0]
                        dl = requests.get(chosen["link"], timeout=60)
                        if dl.status_code == 200 and len(dl.content) > 100_000:
                            out_raw.write_bytes(dl.content)
                            return {
                                "provider": "Pexels",
                                "video_id": v.get("id"),
                                "page_url": v.get("url"),
                                "creator": (v.get("user") or {}).get("name"),
                                "license": "Pexels Free License (unwatermarked, commercial use permitted)",
                                "query": q,
                            }
            except Exception as e:
                print(f"[stock] Pexels attempt '{q}' failed: {e}", flush=True)

    if pixabay_key:
        for q in ["coding laptop", "stressed student computer"]:
            try:
                r = requests.get(
                    "https://pixabay.com/api/videos/",
                    params={"key": pixabay_key, "q": q, "per_page": 10},
                    timeout=20,
                )
                if r.status_code == 200:
                    for hit in r.json().get("hits", []):
                        vids = hit.get("videos") or {}
                        chosen = vids.get("large") or vids.get("medium")
                        if chosen and chosen.get("url"):
                            dl = requests.get(chosen["url"], timeout=60)
                            if dl.status_code == 200 and len(dl.content) > 100_000:
                                out_raw.write_bytes(dl.content)
                                return {
                                    "provider": "Pixabay",
                                    "video_id": hit.get("id"),
                                    "page_url": hit.get("pageURL"),
                                    "creator": hit.get("user"),
                                    "license": "Pixabay Content License (unwatermarked, commercial use permitted)",
                                    "query": q,
                                }
            except Exception as e:
                print(f"[stock] Pixabay attempt '{q}' failed: {e}", flush=True)

    raise RuntimeError("Could not fetch real unwatermarked stock footage from Pexels or Pixabay.")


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


def build_procedural_sfx_and_bed(timeline: dict, audio_dir: Path) -> Path:
    sr = 48000
    total_dur = timeline["total_duration"]
    n_total = int(math.ceil(total_dur * sr))
    mix = [0.0] * n_total

    for i in range(n_total):
        t = i / sr
        env = min(1.0, t / 0.8) * min(1.0, max(0.0, (total_dur - t) / 1.0))
        pulse = 0.72 + 0.28 * math.sin(2 * math.pi * 1.4 * t)
        pad = (
            0.45 * math.sin(2 * math.pi * 110.0 * t)
            + 0.30 * math.sin(2 * math.pi * 164.81 * t)
            + 0.25 * math.sin(2 * math.pi * 246.94 * t)
        )
        mix[i] += 0.032 * env * pulse * pad

    def add_pop(t0: float, f0: float, f1: float, dur: float = 0.09, amp: float = 0.18):
        start = int(t0 * sr)
        cnt = int(dur * sr)
        for k in range(cnt):
            idx = start + k
            if 0 <= idx < n_total:
                u = k / cnt
                freq = f0 + (f1 - f0) * u
                env = math.sin(math.pi * u) * math.exp(-4.5 * u)
                mix[idx] += amp * env * math.sin(2 * math.pi * freq * (k / sr))

    def add_whoosh(t0: float, dur: float = 0.28, amp: float = 0.09):
        rng = random.Random(42)
        start = int(t0 * sr)
        cnt = int(dur * sr)
        lp = 0.0
        for k in range(cnt):
            idx = start + k
            if 0 <= idx < n_total:
                u = k / cnt
                white = rng.uniform(-1.0, 1.0)
                lp = 0.85 * lp + 0.15 * white
                env = math.sin(math.pi * u) ** 1.6
                mix[idx] += amp * env * lp

    beats = timeline["beats"]
    add_pop(beats[0]["start"] + 0.08, 320, 620, 0.08, 0.14)
    add_pop(beats[0]["start"] + 1.50, 260, 180, 0.12, 0.20)
    for b in beats[1:]:
        add_whoosh(max(0.0, b["start"] - 0.10))
    add_pop(beats[1]["start"] + 0.15, 420, 740, 0.08, 0.16)
    add_pop(beats[1]["start"] + 1.45, 280, 190, 0.11, 0.18)
    add_pop(beats[2]["start"] + 1.35, 160, 75, 0.22, 0.28)
    add_pop(beats[3]["start"] + 0.72 * beats[3]["duration"], 950, 480, 0.05, 0.24)
    add_pop(beats[4]["start"] + 0.05, 523.25, 523.25, 0.45, 0.14)
    add_pop(beats[4]["start"] + 0.12, 659.25, 659.25, 0.45, 0.12)

    sfx_bed = audio_dir / "sfx_bed.wav"
    write_wav_mono(sfx_bed, mix, sr)
    return sfx_bed


def build_master_audio(beat_results: list[dict], timeline: dict, audio_dir: Path) -> Path:
    sfx_bed = build_procedural_sfx_and_bed(timeline, audio_dir)
    inputs = ["-i", str(sfx_bed)]
    filters = ["[0:a]aformat=sample_rates=48000:channel_layouts=stereo[bed]"]
    mix_labels = ["[bed]"]

    for i, (br, b) in enumerate(zip(beat_results, timeline["beats"])):
        inputs.extend(["-i", br["audio"]])
        delay_ms = int(round(b["start"] * 1000))
        lbl = f"v{i}"
        filters.append(f"[{i+1}:a]aformat=sample_rates=48000:channel_layouts=stereo,adelay={delay_ms}|{delay_ms}[{lbl}]")
        mix_labels.append(f"[{lbl}]")

    n_mix = len(mix_labels)
    filter_str = ";".join(filters) + f";{''.join(mix_labels)}amix=inputs={n_mix}:duration=first:normalize=0,loudnorm=I=-14:TP=-1.5:LRA=9[outa]"
    master_wav = audio_dir / "master_audio.wav"
    run_cmd(["ffmpeg", "-y", *inputs, "-filter_complex", filter_str, "-map", "[outa]", "-t", f"{timeline['total_duration']:.3f}", str(master_wav)])
    return master_wav


def main():
    manifest_path = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "manifests" / "watch-later-graveyard.json"
    if not manifest_path.is_absolute():
        manifest_path = ROOT / manifest_path

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest["voiceover"].get("allow_cloning"):
        raise RuntimeError("Voice cloning is disabled until adult review is completed.")

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    work_dir = OUTPUT_DIR / "_work"
    if work_dir.exists():
        shutil.rmtree(work_dir)
    work_dir.mkdir(parents=True)

    ensure_fonts()

    # 1. Generate Voiceover & Build Deterministic Beat Timeline
    beats_cfg = manifest["voiceover"]["beats"]
    try:
        beat_results, tts_used = synthesize_elevenlabs(
            beats_cfg, manifest["voiceover"].get("preferred_voices", []), work_dir
        )
    except Exception as e:
        print(f"[tts] ElevenLabs unavailable ({e}); falling back to edge-tts.", flush=True)
        beat_results, tts_used = synthesize_edge_tts(beats_cfg, work_dir)

    cursor_t = 0.0
    timeline_beats = []
    for cfg, br in zip(beats_cfg, beat_results):
        dur = br["audio_dur"] + float(cfg.get("pause_after", 0.25))
        words = [
            {"word": w["word"], "start": round(cursor_t + w["start"], 3), "end": round(cursor_t + w["end"], 3)}
            for w in br["words"]
        ]
        timeline_beats.append({
            "id": cfg["id"],
            "scene": cfg["scene"],
            "start": round(cursor_t, 3),
            "end": round(cursor_t + dur, 3),
            "duration": round(dur, 3),
            "words": words,
        })
        cursor_t += dur

    timeline = {
        "total_duration": round(cursor_t, 3),
        "tts_provider": tts_used,
        "beats": timeline_beats,
    }
    (OUTPUT_DIR / "timeline.json").write_text(json.dumps(timeline, indent=2), encoding="utf-8")
    print(f"[timeline] Total duration: {timeline['total_duration']}s ({tts_used})", flush=True)

    # 2. Fetch Real Unwatermarked Stock Footage for Beat 2
    raw_stock = work_dir / "stock_raw.mp4"
    stock_meta = fetch_stock_clip(beats_cfg[1].get("stock_query", "frustrated developer laptop"), raw_stock)
    (OUTPUT_DIR / "attribution_manifest.json").write_text(json.dumps(stock_meta, indent=2), encoding="utf-8")
    print(f"[stock] Selected {stock_meta['provider']} clip {stock_meta['video_id']}", flush=True)

    b2 = timeline_beats[1]
    stock_norm = work_dir / "stock_beat2.mp4"
    run_cmd([
        "ffmpeg", "-y", "-stream_loop", "-1", "-i", str(raw_stock),
        "-t", f"{b2['duration']:.3f}",
        "-vf", "scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,fps=60,eq=saturation=0.84:brightness=-0.04,format=yuv420p",
        "-an", "-c:v", "libx264", "-preset", "fast", "-crf", "16",
        str(stock_norm),
    ])

    # 3. Mix Voiceover + SFX + Ambient Bed
    master_wav = build_master_audio(beat_results, timeline, work_dir)

    # 4. Serve Template & Render 60fps Overlay via Playwright -> FFmpeg Single-Pass Composite
    fps = int(manifest.get("fps", 60))
    width = int(manifest.get("width", 1080))
    height = int(manifest.get("height", 1920))
    bitrate = manifest.get("video_bitrate", "22M")
    out_mp4 = OUTPUT_DIR / f"{manifest['id']}.mp4"

    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(ROOT))
    handler.log_message = lambda *args, **kwargs: None

    class QuietTCPServer(socketserver.TCPServer):
        allow_reuse_address = True

    ffmpeg_log_path = work_dir / "ffmpeg_render.log"
    with QuietTCPServer(("127.0.0.1", 0), handler) as httpd:
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()

        total_frames = int(math.ceil(timeline["total_duration"] * fps))
        ff_cmd = [
            "ffmpeg", "-y",
            "-f", "lavfi", "-i", f"color=c=#020B1F:s={width}x{height}:r={fps}:d={timeline['total_duration']:.3f}",
            "-itsoffset", f"{b2['start']:.3f}", "-i", str(stock_norm),
            "-f", "image2pipe", "-vcodec", "png", "-r", str(fps), "-i", "-",
            "-i", str(master_wav),
            "-filter_complex",
            f"[0:v][1:v]overlay=0:0:enable='between(t,{b2['start']:.3f},{b2['end']:.3f})'[base];[base][2:v]overlay=0:0:shortest=1[vout]",
            "-map", "[vout]", "-map", "3:a",
            "-c:v", "libx264", "-preset", "fast", "-pix_fmt", "yuv420p",
            "-r", str(fps), "-b:v", bitrate, "-maxrate", "28M", "-bufsize", "44M",
            "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart",
            "-t", f"{timeline['total_duration']:.3f}",
            str(out_mp4),
        ]
        with open(ffmpeg_log_path, "wb") as ff_log:
            ff_proc = subprocess.Popen(ff_cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=ff_log)

            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                page = browser.new_page(viewport={"width": width, "height": height}, device_scale_factor=1)
                page.goto(f"http://127.0.0.1:{port}/templates/motion_scene.html", wait_until="networkidle")
                page.evaluate("t => window.initTimeline(t)", timeline)
                page.evaluate("() => document.fonts.ready")
                cdp = page.context.new_cdp_session(page)
                cdp.send("Emulation.setDefaultBackgroundColorOverride", {"color": {"r": 0, "g": 0, "b": 0, "a": 0}})

                for frame_idx in range(total_frames):
                    t = frame_idx / fps
                    page.evaluate("t => window.setFrame(t)", t)
                    res = cdp.send("Page.captureScreenshot", {"format": "png", "optimizeForSpeed": True, "fromSurface": True})
                    png_bytes = base64.b64decode(res["data"])
                    ff_proc.stdin.write(png_bytes)
                    if frame_idx % 240 == 0:
                        print(f"[render] Frame {frame_idx}/{total_frames}", flush=True)

                browser.close()

            ff_proc.stdin.close()
            ret = ff_proc.wait()

        httpd.shutdown()
        if ret != 0:
            err_tail = ffmpeg_log_path.read_text(encoding="utf-8", errors="ignore")[-2000:]
            raise RuntimeError(f"FFmpeg encode failed ({ret}):\n{err_tail}")

    # 5. Automated QA Check
    probe = run_cmd([
        "ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(out_mp4)
    ])
    info = json.loads(probe.stdout)
    v_stream = next(s for s in info["streams"] if s["codec_type"] == "video")
    a_stream = next(s for s in info["streams"] if s["codec_type"] == "audio")
    qa = {
        "file": out_mp4.name,
        "size_bytes": out_mp4.stat().st_size,
        "duration_sec": float(info["format"]["duration"]),
        "width": v_stream["width"],
        "height": v_stream["height"],
        "r_frame_rate": v_stream["r_frame_rate"],
        "video_codec": v_stream["codec_name"],
        "audio_codec": a_stream["codec_name"],
        "overall_bitrate_mbps": round(int(info["format"]["bit_rate"]) / 1_000_000, 2),
        "tts_provider": tts_used,
        "stock_attribution": stock_meta,
    }
    assert qa["width"] == 1080 and qa["height"] == 1920, f"Bad dimensions: {qa}"
    assert qa["r_frame_rate"] == "60/1", f"Bad fps: {qa}"
    assert qa["size_bytes"] > 1_000_000, "Output file suspiciously small"
    (OUTPUT_DIR / "qa_report.json").write_text(json.dumps(qa, indent=2), encoding="utf-8")
    print("[qa] PASSED:", json.dumps(qa, indent=2), flush=True)


if __name__ == "__main__":
    main()
