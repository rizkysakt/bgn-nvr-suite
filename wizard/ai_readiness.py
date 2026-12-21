"""Opt-In AI-Readiness Pre-Flight Audit for BGN SIPGN Kitchen Compliance (Zero GPU / Zero Heavy ML Deps).

Evaluates whether each camera's SIPGN stream meets computer-vision PPE detection standards
(hairnet, mask, gloves, apron): HD resolution (>= 720p), FPS stability, H.264/H.265 codec,
keyframe response latency, brightness/exposure, and lens sharpness (steam/blur detection).
All thresholds and the 10 mandatory BGN kitchen zones are loaded dynamically from policy_state.json.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from wizard.db import load_policy


def get_ai_readiness_policy(policy_path: Path | None = None) -> dict[str, Any]:
    """Load dynamic AI-readiness thresholds and 10 mandatory BGN kitchen zones."""
    pol = load_policy(policy_path).get("ai_readiness") or {}
    return {
        "min_width": int(pol.get("min_width", 1280)),
        "min_height": int(pol.get("min_height", 720)),
        "min_fps": float(pol.get("min_fps", 10.0)),
        "max_keyframe_latency_ms": int(pol.get("max_keyframe_latency_ms", 2500)),
        "min_mean_luma": float(pol.get("min_mean_luma", 38.0)),
        "max_mean_luma": float(pol.get("max_mean_luma", 225.0)),
        "min_sharpness_score": float(pol.get("min_sharpness_score", 6.5)),
        "probe_timeout_sec": max(2, int(pol.get("probe_timeout_sec", 6))),
        "max_workers": max(1, min(8, int(pol.get("max_workers", 4)))),
        "bgn_zones": list(pol.get("bgn_zones") or []),
    }


def _parse_fps(raw_rate: str) -> float:
    text = (raw_rate or "").strip()
    if not text or text == "0/0":
        return 0.0
    if "/" in text:
        num, den = text.split("/", 1)
        try:
            d = float(den)
            return round(float(num) / d, 2) if d > 0 else 0.0
        except ValueError:
            return 0.0
    try:
        return round(float(text), 2)
    except ValueError:
        return 0.0


def analyze_grayscale_frame(raw_gray: bytes, width: int = 160, height: int = 90) -> dict[str, float]:
    """Compute mean luminance (brightness) and mean spatial gradient (sharpness) in pure Python (<5 ms)."""
    expected = width * height
    if not raw_gray or len(raw_gray) < expected or width < 4 or height < 4:
        return {"mean_luma": 0.0, "sharpness_score": 0.0, "frame_ok": 0.0}

    buf = raw_gray[:expected]
    mean_luma = sum(buf) / float(expected)

    # Pure-Python horizontal + vertical first-order edge energy (detects fine 1-px edges too)
    grad_sum = 0
    sample_cnt = 0
    for y in range(0, height - 1, 2):
        row_off = y * width
        next_off = (y + 1) * width
        for x in range(0, width - 1, 2):
            cur = buf[row_off + x]
            gx = abs(buf[row_off + x + 1] - cur)
            gy = abs(buf[next_off + x] - cur)
            grad_sum += gx + gy
            sample_cnt += 1
    sharpness = (grad_sum / float(sample_cnt)) if sample_cnt > 0 else 0.0
    return {
        "mean_luma": round(mean_luma, 1),
        "sharpness_score": round(sharpness, 2),
        "frame_ok": 1.0,
    }


def evaluate_camera_metrics(
    width: int,
    height: int,
    fps: float,
    codec: str,
    keyframe_latency_ms: int,
    frame_stats: dict[str, float] | None = None,
    policy: dict[str, Any] | None = None,
    url: str = "",
) -> dict[str, Any]:
    """Score a single camera stream against BGN AI Vision PPE compliance thresholds."""
    pol = policy or get_ai_readiness_policy()
    issues: list[str] = []
    warnings: list[str] = []
    score = 100

    if width <= 0 or height <= 0:
        return {
            "status": "FAIL",
            "score": 0,
            "width": 0,
            "height": 0,
            "fps": 0.0,
            "codec": codec or "-",
            "keyframe_latency_ms": keyframe_latency_ms,
            "mean_luma": 0.0,
            "sharpness_score": 0.0,
            "issues": ["Stream kamera tidak merespons atau gagal dibuka oleh ffprobe."],
            "warnings": [],
        }

    # 1. Resolution check (hairnet/gloves need >= 720p HD)
    if width < pol["min_width"] or height < pol["min_height"]:
        score -= 40
        hint = " (terdeteksi sub-stream ch00_1 — gunakan ch00_0 untuk jalur SIPGN!)" if "ch00_1" in (url or "").lower() else ""
        issues.append(
            f"Resolusi {width}×{height} di bawah minimal AI BGN ({pol['min_width']}×{pol['min_height']}){hint}."
        )

    # 2. Codec check
    clean_codec = (codec or "").strip().lower()
    if clean_codec not in ("h264", "hevc", "h265"):
        score -= 15
        warnings.append(f"Codec '{codec or 'unknown'}' kurang standar — disarankan H.264/H.265.")

    # 3. FPS check
    if fps > 0 and fps < pol["min_fps"]:
        score -= 15
        warnings.append(f"FPS rendah ({fps} fps < {pol['min_fps']} fps) — berisiko blur saat petugas bergerak.")

    # 4. Keyframe response latency check (anti capture_failed)
    if keyframe_latency_ms > pol["max_keyframe_latency_ms"]:
        score -= 15
        warnings.append(
            f"Respon keyframe lambat ({keyframe_latency_ms} ms > {pol['max_keyframe_latency_ms']} ms) — rawan capture_failed di SIPGN."
        )

    # 5. Optical brightness & sharpness (blur / kitchen steam check)
    fs = frame_stats or {}
    mean_luma = float(fs.get("mean_luma", 0.0))
    sharpness = float(fs.get("sharpness_score", 0.0))
    if fs.get("frame_ok", 0.0) >= 1.0:
        if mean_luma < pol["min_mean_luma"]:
            score -= 20
            warnings.append(f"Gambar terlalu gelap (luma {mean_luma} < {pol['min_mean_luma']}) — tambah penerangan dapur agar hairnet/sarung tangan terbaca AI.")
        elif mean_luma > pol["max_mean_luma"]:
            score -= 15
            warnings.append(f"Gambar terlalu silau/backlight (luma {mean_luma} > {pol['max_mean_luma']}) — atur sudut kamera menghindari lampu langsung.")
        if sharpness < pol["min_sharpness_score"]:
            score -= 20
            warnings.append(f"Gambar buram/berembun (ketajaman {sharpness} < {pol['min_sharpness_score']}) — bersihkan lensa dari uap minyak/air dapur.")

    score = max(0, min(100, score))
    if issues or score < 60:
        status = "FAIL"
    elif warnings or score < 85:
        status = "WARN"
    else:
        status = "READY"

    return {
        "status": status,
        "score": score,
        "width": width,
        "height": height,
        "fps": fps,
        "codec": clean_codec or "-",
        "keyframe_latency_ms": keyframe_latency_ms,
        "mean_luma": mean_luma,
        "sharpness_score": sharpness,
        "issues": issues,
        "warnings": warnings,
    }


def audit_camera_rtsp(cam: dict[str, Any], policy_path: Path | None = None) -> dict[str, Any]:
    """Run live ffprobe + lightweight 160x90 grayscale frame analysis on a single camera RTSP URL."""
    pol = get_ai_readiness_policy(policy_path)
    name = str(cam.get("name") or cam.get("cam_path") or "cam")
    url = str(cam.get("main_url") or cam.get("rtsp_local") or "").strip()
    zone = str(cam.get("ai_zone") or "").strip()
    timeout_sec = pol["probe_timeout_sec"]

    if not url.startswith("rtsp://"):
        res = evaluate_camera_metrics(0, 0, 0.0, "", 0, None, pol, url=url)
        return {"name": name, "display_name": cam.get("display_name") or name, "ai_zone": zone, "url": url, **res}

    ffprobe_bin = shutil.which("ffprobe")
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffprobe_bin:
        res = evaluate_camera_metrics(0, 0, 0.0, "", 0, None, pol, url=url)
        res["issues"] = ["ffprobe tidak terpasang di sistem."]
        return {"name": name, "display_name": cam.get("display_name") or name, "ai_zone": zone, "url": url, **res}

    t0 = time.monotonic()
    width, height, fps, codec = 0, 0, 0.0, ""
    try:
        r = subprocess.run(
            [
                ffprobe_bin, "-v", "error", "-rtsp_transport", "tcp",
                "-select_streams", "v:0",
                "-show_entries", "stream=width,height,codec_name,avg_frame_rate,r_frame_rate",
                "-of", "json", url,
            ],
            capture_output=True,
            text=True,
            timeout=timeout_sec,
        )
        latency_ms = int(round((time.monotonic() - t0) * 1000))
        if r.returncode == 0 and r.stdout.strip():
            data = json.loads(r.stdout)
            streams = data.get("streams") or []
            if streams:
                s0 = streams[0]
                width = int(s0.get("width") or 0)
                height = int(s0.get("height") or 0)
                codec = str(s0.get("codec_name") or "")
                fps = _parse_fps(str(s0.get("avg_frame_rate") or "")) or _parse_fps(str(s0.get("r_frame_rate") or ""))
    except Exception:
        latency_ms = int(round((time.monotonic() - t0) * 1000))

    frame_stats: dict[str, float] | None = None
    if width > 0 and height > 0 and ffmpeg_bin:
        try:
            rf = subprocess.run(
                [
                    ffmpeg_bin, "-nostdin", "-hide_banner", "-nostats", "-loglevel", "fatal",
                    "-allowed_media_types", "video", "-rtsp_transport", "tcp",
                    "-skip_frame", "nokey", "-i", url,
                    "-frames:v", "1", "-vf", "scale=160:90", "-f", "rawvideo", "-pix_fmt", "gray", "pipe:1",
                ],
                capture_output=True,
                timeout=timeout_sec,
            )
            if rf.returncode == 0 and len(rf.stdout) >= 160 * 90:
                frame_stats = analyze_grayscale_frame(rf.stdout, 160, 90)
        except Exception:
            frame_stats = None

    evaluated = evaluate_camera_metrics(width, height, fps, codec, latency_ms, frame_stats, pol, url=url)
    return {
        "name": name,
        "display_name": cam.get("display_name") or name,
        "ai_zone": zone,
        "url": url,
        **evaluated,
    }


def audit_cameras_batch(cameras: list[dict[str, Any]], policy_path: Path | None = None) -> dict[str, Any]:
    """Audit multiple cameras concurrently with bounded workers and compute kitchen-wide AI readiness summary."""
    pol = get_ai_readiness_policy(policy_path)
    if not cameras:
        return {
            "ok": True,
            "total": 0,
            "ready_count": 0,
            "warn_count": 0,
            "fail_count": 0,
            "overall_score": 0,
            "zones_covered": [],
            "bgn_zones_total": len(pol["bgn_zones"]),
            "results": [],
        }

    with ThreadPoolExecutor(max_workers=pol["max_workers"]) as pool:
        results = list(pool.map(lambda c: audit_camera_rtsp(c, policy_path=policy_path), cameras))

    ready_cnt = sum(1 for r in results if r["status"] == "READY")
    warn_cnt = sum(1 for r in results if r["status"] == "WARN")
    fail_cnt = sum(1 for r in results if r["status"] == "FAIL")
    avg_score = int(round(sum(r["score"] for r in results) / len(results))) if results else 0
    zones_covered = sorted({r["ai_zone"] for r in results if r.get("ai_zone")})

    return {
        "ok": True,
        "total": len(results),
        "ready_count": ready_cnt,
        "warn_count": warn_cnt,
        "fail_count": fail_cnt,
        "overall_score": avg_score,
        "zones_covered": zones_covered,
        "bgn_zones_total": len(pol["bgn_zones"]),
        "results": results,
    }
