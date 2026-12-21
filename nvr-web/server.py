#!/usr/bin/env python3
"""Cross-Platform Lightweight Web NVR Server for MediaMTX (BGN NVR Suite — Linux & Windows)."""

import csv
import hashlib
import html as html_mod
import io
import ipaddress
import json
import os
import platform
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

try:
    import psutil as _psutil
except ImportError:
    _psutil = None

BASE_DIR = Path(__file__).resolve().parent
_FAVICON_SVG = (
    b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
    b'<rect width="64" height="64" rx="14" fill="#0f172a"/>'
    b'<defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1">'
    b'<stop offset="0%" stop-color="#10b981"/><stop offset="100%" stop-color="#38bdf8"/>'
    b'</linearGradient></defs>'
    b'<path d="M32 10L50 18V32C50 43.5 42.2 51.4 32 55C21.8 51.4 14 43.5 14 32V18L32 10Z" fill="none" stroke="url(#g)" stroke-width="4"/>'
    b'<circle cx="32" cy="31" r="8" fill="none" stroke="url(#g)" stroke-width="3.5"/>'
    b'<circle cx="32" cy="31" r="3" fill="#38bdf8"/>'
    b'</svg>'
)
SUITE_DIR = BASE_DIR.parent
if str(SUITE_DIR) not in sys.path:
    sys.path.insert(0, str(SUITE_DIR))

CONFIG_FILE = Path(os.environ.get("NVR_CONFIG", str(SUITE_DIR / "nvr_config.json")))
POLICY_FILE = Path(os.environ.get("NVR_POLICY", str(SUITE_DIR / "policy_state.json")))
SETTINGS_FILE = BASE_DIR / "settings.json"
SESSIONS_FILE = BASE_DIR / "sessions.json"
_DEFAULT_USERS_FILE = BASE_DIR / "users.json"
USERS_FILE = _DEFAULT_USERS_FILE
_USERS_LOCK = threading.Lock()
_DEFAULT_AUDIT_LOG_FILE = BASE_DIR / "audit_access.jsonl"
AUDIT_LOG_FILE = _DEFAULT_AUDIT_LOG_FILE
_AUDIT_LOCK = threading.Lock()
_AUDIT_DEDUP_CACHE: dict[tuple[str, str, str], float] = {}
_AUDIT_LINE_COUNT: int | None = None
_AUDIT_COUNT_PATH = ""
AI_EVENTS_FILE = BASE_DIR / "ai_events.json"
_AI_EVENTS_LOCK = threading.Lock()
_AI_DISPATCH_LOCK = threading.Lock()
_AI_DISPATCH_LAST_TS = 0.0
RECONCILE_LOG_FILE = BASE_DIR / "reconcile_events.json"
_RECONCILE_LOCK = threading.Lock()
_RECONCILE_LAST_BY_CAM: dict[str, float] = {}


def load_suite_config() -> dict:
    if CONFIG_FILE.exists():
        try:
            return json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


def load_suite_policy() -> dict:
    if POLICY_FILE.exists():
        try:
            return json.loads(POLICY_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {
        "storage_model": {
            "substream_kbps": 148.0,
            "mainstream_kbps": 430.0,
            "ondemand_activity_ratio": 0.15,
            "archive_compression_factor": 2.8,
            "cleanup_trigger_percent": 85.0,
            "cleanup_target_percent": 82.0,
            "target_retention_days": 30,
            "min_pool_candidate_gb": 8.0,
        },
        "nvr_defaults": {"max_priority_cameras": 8, "snap_workers": 2},
        "kiosk": {
            "session_ttl_days": 30,
            "localhost_kiosk_autologin": True,
            "clean_card_autohide": True,
            "soft_reload_hour": 3,
            "soft_reload_minute": 30,
            "bgn_status_cache_sec": 30,
        },
        "archive_compress": {
            "enabled": True,
            "min_age_hours": 24,
            "min_size_bytes": 1_048_576,
            "compress_trigger_disk_pct": 65.0,
            "pause_above_disk_pct": 80.0,
            "max_load_avg": 1.5,
            "crf": 28,
            "fps": 8,
            "max_width": 960,
            "preset": "ultrafast",
            "threads": 1,
            "max_per_pass": 1,
            "timeout_sec": 240,
            "adaptive_grades": {
                "grade1": {"max_width": 960, "fps": 8, "crf": 28},
                "grade2": {"max_width": 640, "fps": 5, "crf": 32},
                "grade3": {"max_width": 480, "fps": 3, "crf": 35},
            },
        },
        "cloud_archive": {
            "enabled": False,
            "rclone_remote": "gdrive_shared",
            "remote_root": "BGN-NVR-Archive",
            "bwlimit_schedule": "06:00,128K 22:00,512K",
            "cloud_quota_gb": 300.0,
            "eviction_trigger_pct": 75.0,
            "max_upload_gb_per_day": 15.0,
            "index_sync_interval_sec": 21600,
            "timeout_sec": 240,
            "max_concurrent_cloud_streams": 3,
            "max_range_chunk_bytes": 2_097_152,
        },
    }


def get_cloud_archive_policy() -> dict:
    pol = load_suite_policy().get("cloud_archive", {})
    return {
        "enabled": bool(pol.get("enabled", False)),
        "rclone_remote": str(pol.get("rclone_remote", "gdrive_shared")).strip() or "gdrive_shared",
        "remote_root": str(pol.get("remote_root", "BGN-NVR-Archive")).strip().strip("/") or "BGN-NVR-Archive",
        "bwlimit_schedule": str(pol.get("bwlimit_schedule", "06:00,128K 22:00,512K")).strip() or "06:00,128K 22:00,512K",
        "cloud_quota_gb": max(10.0, float(pol.get("cloud_quota_gb", 300.0))),
        "eviction_trigger_pct": max(50.0, min(85.0, float(pol.get("eviction_trigger_pct", 75.0)))),
        "max_upload_gb_per_day": max(1.0, float(pol.get("max_upload_gb_per_day", 15.0))),
        "index_sync_interval_sec": max(300, int(pol.get("index_sync_interval_sec", 21600))),
        "timeout_sec": max(60, min(240, int(pol.get("timeout_sec", 240)))),
        "max_concurrent_cloud_streams": max(1, min(8, int(pol.get("max_concurrent_cloud_streams", 3)))),
        "max_range_chunk_bytes": max(262_144, min(8_388_608, int(pol.get("max_range_chunk_bytes", 2_097_152)))),
    }


def get_archive_compress_policy() -> dict:
    pol = load_suite_policy().get("archive_compress", {})
    raw_grades = pol.get("adaptive_grades") or {}
    default_grades = {
        "grade1": {"max_width": 960, "fps": 8, "crf": 28},
        "grade2": {"max_width": 640, "fps": 5, "crf": 32},
        "grade3": {"max_width": 480, "fps": 3, "crf": 35},
    }
    grades: dict[str, dict[str, int]] = {}
    for gname, dvals in default_grades.items():
        g = raw_grades.get(gname) or {}
        grades[gname] = {
            "max_width": max(320, min(1920, int(g.get("max_width", dvals["max_width"])))),
            "fps": max(1, min(30, int(g.get("fps", dvals["fps"])))),
            "crf": max(18, min(40, int(g.get("crf", dvals["crf"])))),
        }
    return {
        "enabled": bool(pol.get("enabled", True)),
        "min_age_hours": max(1.0, float(pol.get("min_age_hours", 24))),
        "min_size_bytes": max(1024, int(pol.get("min_size_bytes", 1_048_576))),
        "compress_trigger_disk_pct": max(30.0, min(85.0, float(pol.get("compress_trigger_disk_pct", 65.0)))),
        "pause_above_disk_pct": max(60.0, min(90.0, float(pol.get("pause_above_disk_pct", 80.0)))),
        "max_load_avg": max(0.5, min(8.0, float(pol.get("max_load_avg", 1.5)))),
        "crf": max(18, min(40, int(pol.get("crf", 28)))),
        "fps": max(1, min(30, int(pol.get("fps", 8)))),
        "max_width": max(320, min(1920, int(pol.get("max_width", 960)))),
        "preset": str(pol.get("preset", "ultrafast")).strip() or "ultrafast",
        "threads": max(1, min(2, int(pol.get("threads", 1)))),
        "max_per_pass": max(1, min(5, int(pol.get("max_per_pass", 1)))),
        "timeout_sec": max(60, min(240, int(pol.get("timeout_sec", 240)))),
        "adaptive_grades": grades,
    }


def select_adaptive_archive_grade(cloud_used_pct: float = 0.0, cfg: dict | None = None) -> tuple[str, dict[str, int]]:
    """Select Grade 1 (<70%), Grade 2 (70-85%), or Grade 3 (>85%) based on cloud quota usage."""
    pol = cfg if cfg is not None else get_archive_compress_policy()
    grades = pol["adaptive_grades"]
    if cloud_used_pct > 85.0:
        return "grade3", grades["grade3"]
    if cloud_used_pct >= 70.0:
        return "grade2", grades["grade2"]
    return "grade1", grades["grade1"]


def get_kiosk_policy() -> dict:
    pol = load_suite_policy().get("kiosk", {})
    w_pct = max(65, min(90, int(pol.get("focus_hero_width_pct", 85))))
    h_pct = max(65, min(90, int(pol.get("focus_hero_height_pct", 84))))
    fit = str(pol.get("video_fit_default", "cover")).strip().lower()
    if fit not in ("cover", "contain"):
        fit = "cover"
    return {
        "session_ttl_days": max(1, int(pol.get("session_ttl_days", 30))),
        "localhost_kiosk_autologin": bool(pol.get("localhost_kiosk_autologin", True)),
        "clean_card_autohide": bool(pol.get("clean_card_autohide", True)),
        "soft_reload_hour": int(pol.get("soft_reload_hour", 3)),
        "soft_reload_minute": int(pol.get("soft_reload_minute", 30)),
        "bgn_status_cache_sec": max(5, int(pol.get("bgn_status_cache_sec", 30))),
        "default_wall_layout": str(pol.get("default_wall_layout", "focus-auto")).strip() or "focus-auto",
        "focus_hero_width_pct": w_pct,
        "focus_hero_height_pct": h_pct,
        "tile_target_aspect": max(1.2, min(2.4, float(pol.get("tile_target_aspect", 1.7778)))),
        "lshape_hero_min_width_pct": max(55, min(80, int(pol.get("lshape_hero_min_width_pct", 68)))),
        "lshape_hero_max_width_pct": max(70, min(90, int(pol.get("lshape_hero_max_width_pct", 84)))),
        "lshape_hero_min_height_pct": max(55, min(80, int(pol.get("lshape_hero_min_height_pct", 68)))),
        "lshape_hero_max_height_pct": max(70, min(90, int(pol.get("lshape_hero_max_height_pct", 82)))),
        "lshape_min_bottom_height_px": max(80, min(320, int(pol.get("lshape_min_bottom_height_px", 130)))),
        "lshape_min_right_width_px": max(120, min(420, int(pol.get("lshape_min_right_width_px", 190)))),
        "tour_interval_sec": max(5, min(300, int(pol.get("tour_interval_sec", 20)))),
        "tour_skip_offline": bool(pol.get("tour_skip_offline", True)),
        "video_fit_default": fit,
    }


def get_streaming_policy() -> dict:
    pol = load_suite_policy().get("streaming", {})
    return {
        "native_rtsp_for_standard_brands": bool(pol.get("native_rtsp_for_standard_brands", True)),
        "prefer_vaapi_archive": bool(pol.get("prefer_vaapi_archive", True)),
        "wan_default_hero_hd": bool(pol.get("wan_default_hero_hd", False)),
        "default_hero_audio_on": bool(pol.get("default_hero_audio_on", False)),
        "grid_tiles_force_substream": bool(pol.get("grid_tiles_force_substream", True)),
        "pause_streams_when_tab_hidden": bool(pol.get("pause_streams_when_tab_hidden", True)),
        "wan_snapshot_interval_sec": max(2, min(30, int(pol.get("wan_snapshot_interval_sec", 6)))),
        "whep_timeout_ms": max(1500, min(15000, int(pol.get("whep_timeout_ms", 4500)))),
        "whep_ice_servers": list(pol.get("whep_ice_servers") or ["stun:stun.cloudflare.com:3478"]),
    }


def _sanitize_hhmm(raw: str | None, fallback: str) -> str:
    txt = str(raw or "").strip()
    m = re.match(r"^([01]\d|2[0-3]):([0-5]\d)$", txt)
    return f"{m.group(1)}:{m.group(2)}" if m else fallback


def get_ai_hooks_policy() -> dict:
    pol = load_suite_policy().get("ai_hooks", {})
    min_iv = max(1, int(pol.get("min_interval_min", 1)))
    max_iv = max(min_iv, int(pol.get("max_interval_min", 120)))
    iv = max(min_iv, min(max_iv, int(pol.get("interval_min", 10))))
    return {
        "enabled": bool(pol.get("enabled", False)),
        "ai_snapshot_jpeg_q": max(1, min(10, int(pol.get("ai_snapshot_jpeg_q", 2)))),
        "ai_snapshot_timeout_sec": max(3, min(20, int(pol.get("ai_snapshot_timeout_sec", 8)))),
        "schedule_start": _sanitize_hhmm(pol.get("schedule_start"), "04:00"),
        "schedule_end": _sanitize_hhmm(pol.get("schedule_end"), "13:00"),
        "interval_min": iv,
        "min_interval_min": min_iv,
        "max_interval_min": max_iv,
        "max_event_log": max(20, min(2000, int(pol.get("max_event_log", 200)))),
        "webhook_timeout_sec": max(3, min(30, int(pol.get("webhook_timeout_sec", 12)))),
        "default_telegram_alerts": bool(pol.get("default_telegram_alerts", False)),
    }


def get_network_resilience_policy() -> dict:
    pol = load_suite_policy().get("network_resilience", {})
    return {
        "reconcile_enabled": bool(pol.get("reconcile_enabled", True)),
        "reconcile_offline_sec": max(15, int(pol.get("reconcile_offline_sec", 45))),
        "reconcile_cooldown_sec": max(30, int(pol.get("reconcile_cooldown_sec", 180))),
        "reconcile_probe_timeout_sec": max(0.15, float(pol.get("reconcile_probe_timeout_sec", 0.35))),
        "reconcile_max_workers": max(8, min(128, int(pol.get("reconcile_max_workers", 48)))),
        "reconcile_max_log": max(20, min(500, int(pol.get("reconcile_max_log", 100)))),
    }


FIXED_USER_ROLES: tuple[str, ...] = (
    "mitra",
    "teknisi",
    "kasppg",
    "ahli_gizi",
    "akuntan",
    "admin_kantor",
    "aslap",
    "security",
)
TIER1_GOVERNANCE_ROLES: frozenset[str] = frozenset({"mitra", "teknisi"})
TIER3_STAFF_ROLES: frozenset[str] = frozenset({"ahli_gizi", "akuntan", "admin_kantor", "aslap", "security"})

_FALLBACK_RBAC_ROLES: dict[str, dict] = {
    "mitra": {
        "tier": 1,
        "level": 100,
        "label": "Mitra / Owner",
        "default_zones": ["*"],
        "default_permissions": [
            "live:view", "live:hd", "live:audio", "ptz:control",
            "recordings:view", "recordings:export", "recordings:delete",
            "ai_events:view", "cameras:manage", "settings:manage",
            "users:manage_all", "users:manage_staff", "audit:view_all", "audit:view_staff",
        ],
    },
    "teknisi": {
        "tier": 1,
        "level": 100,
        "label": "Teknisi Maintenance",
        "default_zones": ["*"],
        "default_permissions": [
            "live:view", "live:hd", "live:audio", "ptz:control",
            "recordings:view", "recordings:export", "recordings:delete",
            "ai_events:view", "cameras:manage", "settings:manage",
            "users:manage_all", "users:manage_staff", "audit:view_all", "audit:view_staff",
        ],
    },
    "kasppg": {
        "tier": 2,
        "level": 70,
        "label": "Kepala SPPG",
        "default_zones": ["*"],
        "default_permissions": [
            "live:view", "live:hd", "live:audio", "ptz:control",
            "recordings:view", "recordings:export", "ai_events:view",
        ],
    },
    "ahli_gizi": {
        "tier": 3,
        "level": 40,
        "label": "Ahli Gizi",
        "default_zones": ["gudang_kering", "gudang_basah", "persiapan", "masak", "packing", "cuci_ompreng"],
        "default_permissions": ["live:view", "live:hd", "recordings:view", "recordings:export", "ai_events:view"],
    },
    "akuntan": {
        "tier": 3,
        "level": 40,
        "label": "Akuntan",
        "default_zones": ["loading", "gudang_kering", "gudang_basah", "distribusi"],
        "default_permissions": ["live:view", "recordings:view"],
    },
    "admin_kantor": {
        "tier": 3,
        "level": 40,
        "label": "Admin Kantor",
        "default_zones": ["*"],
        "default_permissions": ["live:view", "recordings:view"],
    },
    "aslap": {
        "tier": 3,
        "level": 40,
        "label": "Asisten Lapangan",
        "default_zones": ["loading", "packing", "distribusi", "luar"],
        "default_permissions": ["live:view", "live:hd", "live:audio", "recordings:view"],
    },
    "security": {
        "tier": 3,
        "level": 40,
        "label": "Security",
        "default_zones": ["*"],
        "default_permissions": ["live:view", "live:hd", "live:audio", "ptz:control", "recordings:view"],
    },
    "kiosk": {
        "tier": 0,
        "level": 10,
        "label": "Monitor TV Kiosk",
        "default_zones": ["*"],
        "default_permissions": ["live:view", "live:hd", "live:audio"],
    },
}


def get_rbac_policy() -> dict:
    pol = load_suite_policy().get("rbac", {})
    raw_roles = pol.get("roles") if isinstance(pol.get("roles"), dict) else {}
    roles: dict[str, dict] = {}
    for rkey, fb in _FALLBACK_RBAC_ROLES.items():
        src = raw_roles.get(rkey) if isinstance(raw_roles.get(rkey), dict) else {}
        roles[rkey] = {
            "tier": int(src.get("tier", fb["tier"])),
            "level": int(src.get("level", fb["level"])),
            "label": str(src.get("label") or fb["label"]),
            "default_zones": [str(z) for z in (src.get("default_zones") or fb["default_zones"])],
            "default_permissions": [str(p) for p in (src.get("default_permissions") or fb["default_permissions"])],
        }
    all_perms = [str(p) for p in (pol.get("all_permissions") or _FALLBACK_RBAC_ROLES["teknisi"]["default_permissions"])]
    audit_cfg = pol.get("audit_log") if isinstance(pol.get("audit_log"), dict) else {}
    kdef = str(pol.get("kiosk_default_role") or "kiosk").strip().lower()
    if kdef not in roles:
        kdef = "kiosk"
    return {
        "kiosk_default_role": kdef,
        "kiosk_elevation_ttl_min": max(5, min(480, int(pol.get("kiosk_elevation_ttl_min", 30)))),
        "kasppg_can_manage_staff_default": bool(pol.get("kasppg_can_manage_staff_default", False)),
        "wizard_protect_lan_default": bool(pol.get("wizard_protect_lan_default", False)),
        "min_password_length": max(6, min(64, int(pol.get("min_password_length", 6)))),
        "max_login_fails": max(3, min(20, int(pol.get("max_login_fails", 5)))),
        "lockout_sec": max(30, min(3600, int(pol.get("lockout_sec", 300)))),
        "audit_max_entries": max(100, min(10000, int(audit_cfg.get("max_entries", 2000)))),
        "live_view_dedup_sec": max(30, min(3600, int(audit_cfg.get("live_view_dedup_sec", 300)))),
        "playback_dedup_sec": max(1, min(300, int(audit_cfg.get("playback_dedup_sec", 15)))),
        "all_permissions": all_perms,
        "roles": roles,
    }


def is_within_schedule(now_hhmm: str, start_hhmm: str, end_hhmm: str) -> bool:
    """Check whether HH:MM is inside operational window (supports both daytime and overnight spans)."""
    now_v = _sanitize_hhmm(now_hhmm, "00:00")
    st_v = _sanitize_hhmm(start_hhmm, "04:00")
    en_v = _sanitize_hhmm(end_hhmm, "13:00")
    if st_v == en_v:
        return True
    if st_v < en_v:
        return st_v <= now_v <= en_v
    return now_v >= st_v or now_v <= en_v


def get_bgn_zones_map() -> dict[str, dict]:
    zones = load_suite_policy().get("ai_readiness", {}).get("bgn_zones", [])
    out: dict[str, dict] = {}
    for z in zones:
        if isinstance(z, dict) and z.get("code"):
            out[str(z["code"])] = {
                "code": str(z["code"]),
                "label": str(z.get("label") or z["code"]),
                "required_ppe": [str(p) for p in (z.get("required_ppe") or [])],
            }
    return out


def get_camera_zone_map() -> dict[str, str]:
    zones: dict[str, str] = {}
    cfg = load_suite_config()
    for cam in cfg.get("cameras", []) or []:
        if not isinstance(cam, dict):
            continue
        cname = str(cam.get("name") or cam.get("path") or "").strip()
        zcode = str(cam.get("ai_zone") or "").strip()
        if cname and zcode:
            zones[cname] = zcode
    s = load_settings()
    for k, v in (s.get("camera_zones") or {}).items():
        if str(k).strip() and str(v).strip():
            zones[str(k).strip()] = str(v).strip()
    return zones


def _resolve_snap_dir() -> Path:
    """Prefer RAM-backed tmpfs (/dev/shm) on Linux to eliminate SSD write wear from periodic snapshots."""
    env_dir = os.environ.get("SNAP_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    if platform.system() == "Linux":
        shm = Path("/dev/shm")
        if shm.is_dir() and os.access(shm, os.W_OK):
            return shm / "bgn_nvr_snaps"
    return Path(tempfile.gettempdir()) / "bgn_nvr_snaps"


_VAAPI_CACHE: dict[str, object] = {"checked": False, "device": None}


def detect_vaapi_device(force: bool = False) -> str | None:
    """Detect writable Intel/AMD VAAPI render node + ffmpeg h264_vaapi encoder once (zero overhead if absent)."""
    if _VAAPI_CACHE["checked"] and not force:
        return _VAAPI_CACHE["device"]  # type: ignore[return-value]
    dev: str | None = None
    try:
        if (
            platform.system() == "Linux"
            and get_streaming_policy().get("prefer_vaapi_archive", True)
            and shutil.which("ffmpeg")
        ):
            render_node = Path("/dev/dri/renderD128")
            if render_node.exists() and os.access(render_node, os.R_OK | os.W_OK):
                r = subprocess.run(
                    ["ffmpeg", "-hide_banner", "-encoders"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                if r.returncode == 0 and "h264_vaapi" in (r.stdout or ""):
                    dev = str(render_node)
    except Exception:
        dev = None
    _VAAPI_CACHE["checked"] = True
    _VAAPI_CACHE["device"] = dev
    return dev


def _parse_overflow_env() -> list[Path]:
    raw = os.environ.get("OVERFLOW_DIRS", "")
    if raw.strip():
        return [Path(p.strip()) for p in raw.split(os.pathsep) if p.strip()]
    if platform.system() == "Windows":
        return []
    sm = load_suite_policy().get("storage_model", {})
    base = Path(str(sm.get("overflow_mount_base", "/mnt/nvr_data")).strip() or "/mnt/nvr_data")
    subdir = str(sm.get("overflow_subdir", "rekaman_cctv")).strip() or "rekaman_cctv"
    parent = base.parent
    prefix = base.name
    found: list[Path] = []
    if parent.exists():
        for child in sorted(parent.iterdir()):
            if child.is_dir() and (child.name == prefix or child.name.startswith(prefix)):
                if os.path.ismount(str(child)) or (child / subdir).exists():
                    found.append(child / subdir)
    return found or [base / subdir]


_INIT_CFG = load_suite_config()
_INIT_POLICY = load_suite_policy()

PORT = int(os.environ.get("NVR_PORT", "8080"))
WIZARD_PORT = int(os.environ.get("WIZARD_PORT", "8090"))
MEDIAMTX_API = os.environ.get("MEDIAMTX_API", "http://127.0.0.1:9997")
MEDIAMTX_YML = Path(
    os.environ.get(
        "MEDIAMTX_YML",
        str(SUITE_DIR / "mediamtx.generated.yml")
        if (SUITE_DIR / "mediamtx.generated.yml").exists()
        else str(Path.home() / "mediamtx/mediamtx.yml"),
    )
)
RECORDINGS_DIR = Path(
    os.environ.get("RECORDINGS_DIR", _INIT_CFG.get("record_dir") or str(Path.home() / "rekaman_cctv"))
)
OVERFLOW_DIRS = _parse_overflow_env()
ARCHIVE_COMPRESS = os.environ.get("ARCHIVE_COMPRESS", "1") == "1"
NVR_USER = os.environ.get("NVR_USER", "admin")
NVR_PASS = os.environ.get("NVR_PASS", "ChangeMe123!")
MAX_DISK_PERCENT = float(
    os.environ.get("MAX_DISK_PERCENT", str(_INIT_POLICY.get("storage_model", {}).get("cleanup_trigger_percent", 85.0)))
)
TARGET_DISK_PERCENT = float(
    os.environ.get("TARGET_DISK_PERCENT", str(_INIT_POLICY.get("storage_model", {}).get("cleanup_target_percent", 82.0)))
)

SESSIONS: dict[str, dict] = {}
_SESSIONS_LOCK = threading.Lock()
LOGIN_ATTEMPTS: dict[str, list[float]] = {}
MAX_LOGIN_FAILS = int(_INIT_POLICY.get("rbac", {}).get("max_login_fails", 5))
LOCKOUT_SEC = int(_INIT_POLICY.get("rbac", {}).get("lockout_sec", 300))
_prev_cpu = None
SNAP_DIR = _resolve_snap_dir()
SNAP_META: dict[str, dict] = {}
SNAP_WORKERS = int(
    os.environ.get("SNAP_WORKERS", str(_INIT_POLICY.get("nvr_defaults", {}).get("snap_workers", 2)))
)
_UNUSED_STORAGE_CACHE: dict = {"ts": 0.0, "unused_gb": 0.0, "count": 0, "projected_days": 0.0}
_BGN_HEALTH_CACHE: dict = {"ts": 0.0, "data": None}


def _normalize_session_record(raw_val, now: float) -> dict | None:
    """Support both legacy scalar expiry `{tok: float}` and RBAC `{tok: {user, role, exp, ...}}`."""
    if isinstance(raw_val, (int, float)):
        exp = float(raw_val)
        if exp > now:
            return {
                "user": NVR_USER.lower(),
                "role": "teknisi",
                "exp": exp,
                "elevated_kiosk": False,
                "created_at": now,
            }
        return None
    if isinstance(raw_val, dict):
        try:
            exp = float(raw_val.get("exp", 0))
        except (TypeError, ValueError):
            return None
        if exp <= now:
            return None
        role = str(raw_val.get("role") or "teknisi").strip().lower()
        if role == "admin":
            role = "teknisi"
        return {
            "user": str(raw_val.get("user") or NVR_USER).strip().lower(),
            "role": role,
            "exp": exp,
            "elevated_kiosk": bool(raw_val.get("elevated_kiosk", False)),
            "created_at": float(raw_val.get("created_at") or now),
        }
    return None


def load_sessions() -> dict[str, dict]:
    """Load persistent login sessions from disk and prune expired tokens (backward-compatible)."""
    now = time.time()
    loaded: dict[str, dict] = {}
    if SESSIONS_FILE.exists():
        try:
            raw = json.loads(SESSIONS_FILE.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for tok, val in raw.items():
                    if isinstance(tok, str):
                        norm = _normalize_session_record(val, now)
                        if norm is not None:
                            loaded[tok] = norm
        except Exception:
            pass
    with _SESSIONS_LOCK:
        SESSIONS.clear()
        SESSIONS.update(loaded)
        return dict(SESSIONS)


def save_sessions() -> None:
    """Persist active non-expired sessions atomically (`0o600`) across restarts."""
    now = time.time()
    with _SESSIONS_LOCK:
        pruned: dict[str, dict] = {}
        for tok, val in list(SESSIONS.items()):
            norm = _normalize_session_record(val, now)
            if norm is not None:
                pruned[tok] = norm
        SESSIONS.clear()
        SESSIONS.update(pruned)
    tmp = SESSIONS_FILE.with_suffix(".tmp")
    try:
        tmp.write_text(json.dumps(pruned, indent=2), encoding="utf-8")
        if platform.system() != "Windows":
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
        os.replace(tmp, SESSIONS_FILE)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass


def create_session(
    username: str | None = None,
    role: str = "teknisi",
    ttl_sec: int | None = None,
    elevated_kiosk: bool = False,
) -> tuple[str, int]:
    eff_ttl = int(ttl_sec) if ttl_sec is not None else (get_kiosk_policy()["session_ttl_days"] * 86400)
    eff_user = (username or NVR_USER).strip().lower()
    eff_role = "teknisi" if role == "admin" else role.strip().lower()
    now = time.time()
    token = secrets.token_hex(24)
    with _SESSIONS_LOCK:
        SESSIONS[token] = {
            "user": eff_user,
            "role": eff_role,
            "exp": now + eff_ttl,
            "elevated_kiosk": bool(elevated_kiosk),
            "created_at": now,
        }
    save_sessions()
    return token, eff_ttl


def get_session_data(token: str | None) -> dict | None:
    """Return active, authoritative session metadata (auto-invalidates disabled/expired accounts)."""
    if not token:
        return None
    now = time.time()
    entry: dict | None = None
    need_disk_load = False
    with _SESSIONS_LOCK:
        raw = SESSIONS.get(token)
        if raw is None and not SESSIONS and SESSIONS_FILE.exists():
            need_disk_load = True
        elif raw is not None:
            entry = _normalize_session_record(raw, now)
            if entry is None:
                SESSIONS.pop(token, None)
                return None
            SESSIONS[token] = entry
    if need_disk_load:
        load_sessions()
        with _SESSIONS_LOCK:
            raw = SESSIONS.get(token)
            entry = _normalize_session_record(raw, now) if raw is not None else None
            if entry is None:
                SESSIONS.pop(token, None)
                return None

    if entry is None:
        return None

    # Sync against authoritative user store if initialized on disk
    ufile = _resolve_users_file()
    if ufile.exists():
        store = load_users_store()
        urec = store["users"].get(entry["user"])
        if urec is None or not urec.get("enabled", True) or _is_user_tenure_expired(urec):
            revoke_session(token)
            return None
        entry = {**entry, "role": urec["role"]}
    return entry


def validate_session(token: str | None) -> bool:
    return get_session_data(token) is not None


def revoke_session(token: str | None) -> None:
    if not token:
        return
    with _SESSIONS_LOCK:
        SESSIONS.pop(token, None)
    save_sessions()


def revoke_user_sessions(
    username: str | None = None,
    role: str | None = None,
    keep_token: str | None = None,
) -> int:
    """Instantly terminate active sessions for a specific user and/or role (0-second rolling revocation)."""
    target_u = username.strip().lower() if username else None
    target_r = role.strip().lower() if role else None
    removed = 0
    now = time.time()
    if SESSIONS_FILE.exists() and not SESSIONS:
        load_sessions()
    with _SESSIONS_LOCK:
        for tok, raw in list(SESSIONS.items()):
            if keep_token and tok == keep_token:
                continue
            norm = _normalize_session_record(raw, now)
            if norm is None:
                SESSIONS.pop(tok, None)
                continue
            match_u = target_u is not None and norm["user"] == target_u
            match_r = target_r is not None and norm["role"] == target_r
            if match_u or match_r:
                SESSIONS.pop(tok, None)
                removed += 1
    if removed:
        save_sessions()
    return removed


def get_camera_label_map() -> dict[str, str]:
    """Resolve human-readable display names without altering SIPGN RTSP path names."""
    labels: dict[str, str] = {}
    cfg = load_suite_config()
    for cam in cfg.get("cameras") or []:
        cname = str(cam.get("name") or "").strip()
        dname = str(cam.get("display_name") or cam.get("label") or "").strip()
        if cname and dname:
            labels[cname] = dname
    s = load_settings()
    for cname, dname in (s.get("camera_labels") or {}).items():
        if str(cname).strip() and str(dname).strip():
            labels[str(cname).strip()] = str(dname).strip()
    return labels


def get_bgn_health(force: bool = False) -> dict:
    """Cached lightweight check for Tailscale VPN BGN + onvif-agent SIPGN (zero extra threads)."""
    kp = get_kiosk_policy()
    now = time.time()
    if not force and _BGN_HEALTH_CACHE.get("data") is not None and (now - _BGN_HEALTH_CACHE["ts"]) < kp["bgn_status_cache_sec"]:
        return _BGN_HEALTH_CACHE["data"]

    vpn_ok = False
    vpn_ip = ""
    agent_ok = False
    agent_state = "unknown"
    agent_status = ""
    sipgn_total = 0

    ts_bin = shutil.which("tailscale")
    if ts_bin:
        try:
            r = subprocess.run([ts_bin, "ip", "-4"], capture_output=True, text=True, timeout=2)
            ip_line = (r.stdout or "").strip().splitlines()
            if r.returncode == 0 and ip_line:
                vpn_ip = ip_line[0].strip()
                vpn_ok = bool(re.match(r"^\d+\.\d+\.\d+\.\d+$", vpn_ip))
        except Exception:
            pass

    if platform.system() != "Windows":
        if shutil.which("systemctl"):
            try:
                r = subprocess.run(["systemctl", "is-active", "onvif-agent"], capture_output=True, text=True, timeout=2)
                agent_state = (r.stdout or r.stderr or "").strip() or "inactive"
                agent_ok = r.returncode == 0 and agent_state == "active"
            except Exception:
                agent_state = "unavailable"
        try:
            dev_file = Path("/var/lib/onvif-agent/device.json")
            if dev_file.is_file():
                dev = json.loads(dev_file.read_text(encoding="utf-8"))
                agent_status = str(dev.get("status") or "")
        except Exception:
            pass
        try:
            cache_file = Path("/var/lib/onvif-agent/config.cache.json")
            if cache_file.is_file():
                cdata = json.loads(cache_file.read_text(encoding="utf-8"))
                cams = cdata.get("cameras") if isinstance(cdata, dict) else None
                if isinstance(cams, list):
                    sipgn_total = len(cams)
        except Exception:
            pass
    else:
        agent_state = "windows-check"

    result = {
        "vpn_ok": vpn_ok,
        "vpn_ip": vpn_ip,
        "agent_ok": agent_ok,
        "agent_state": agent_state,
        "agent_status": agent_status,
        "sipgn_total": sipgn_total,
    }
    _BGN_HEALTH_CACHE["ts"] = now
    _BGN_HEALTH_CACHE["data"] = result
    return result


def get_active_recordings_dir() -> Path:
    cfg = load_suite_config()
    if cfg.get("record_dir") and not os.environ.get("RECORDINGS_DIR"):
        return Path(cfg["record_dir"])
    return RECORDINGS_DIR


def get_active_overflow_dirs() -> list[Path]:
    seen: list[Path] = []
    cfg = load_suite_config()
    for p_str in cfg.get("overflow_dirs") or []:
        p = Path(str(p_str).strip())
        if str(p) and p not in seen:
            seen.append(p)
    for p in OVERFLOW_DIRS:
        if p not in seen:
            seen.append(p)
    return seen


def get_kitchen_identity() -> dict:
    cfg = load_suite_config()
    return {
        "kitchen_name": os.environ.get("NVR_KITCHEN_NAME") or cfg.get("kitchen_name") or "BGN Local NVR",
        "sppg_id": os.environ.get("NVR_SPPG_ID") or cfg.get("sppg_id") or "",
        "wizard_port": WIZARD_PORT,
    }


def pair_dual_stream_paths(cfg_items: list[dict], live_map: dict[str, dict]) -> list[dict]:
    """Pair `<cam>_sub` companion paths with `<cam>` so dashboard never renders duplicate cards."""
    by_name = {c["name"]: c for c in cfg_items if c.get("name") and c["name"] != "all_others"}
    labels = get_camera_label_map()
    cameras = []
    for name in sorted(by_name.keys()):
        if name.endswith("_sub") and name[:-4] in by_name:
            continue
        c = by_name[name]
        sub_name = f"{name}_sub"
        sub_cfg = by_name.get(sub_name)
        lp = live_map.get(name, {})
        sub_lp = live_map.get(sub_name, {}) if sub_cfg else {}

        src = c.get("source", "")
        cmd_str = c.get("runOnInit") or c.get("runOnDemand") or ""
        if (not src or src == "publisher") and cmd_str:
            m = re.search(r"rtsp://\S+", cmd_str)
            src = m.group(0) if m else cmd_str

        sub_src = ""
        if sub_cfg:
            raw_sub = sub_cfg.get("runOnInit") or sub_cfg.get("runOnDemand") or sub_cfg.get("source") or ""
            m_sub = re.search(r"rtsp://\S+", raw_sub)
            sub_src = m_sub.group(0) if m_sub else ""

        is_native_rtsp = str(c.get("source", "")).startswith("rtsp://")
        is_prio = bool(c.get("runOnInit") or (is_native_rtsp and not c.get("sourceOnDemand", False)))
        sm = SNAP_META.get(name, {})
        cameras.append({
            "name": name,
            "display_name": labels.get(name) or name,
            "source": src,
            "sub_path": sub_name if sub_cfg else None,
            "sub_source": sub_src or None,
            "sub_ready": bool(sub_lp.get("ready", False)) if sub_cfg else False,
            "has_sub": bool(sub_cfg),
            "priority": is_prio,
            "native_rtsp": is_native_rtsp,
            "ready": bool(lp.get("ready", False)),
            "snap_ts": sm.get("ts", 0),
            "snap_ok": bool(sm.get("ok", False)),
            "bytesReceived": lp.get("bytesReceived", 0),
            "readers": len(lp.get("readers", [])),
            "rtsp_local": f"rtsp://127.0.0.1:8554/{name}",
        })
    return cameras


def capture_one_snapshot(name: str, source: str, is_ready: bool = False, mtx_path: str | None = None):
    SNAP_DIR.mkdir(parents=True, exist_ok=True)
    tmp_jpg = SNAP_DIR / f"{name}.tmp.jpg"
    final_jpg = SNAP_DIR / f"{name}.jpg"
    target_url = f"rtsp://127.0.0.1:8554/{mtx_path or name}" if is_ready else source
    cmd = [
        "ffmpeg", "-nostdin", "-hide_banner", "-nostats", "-loglevel", "fatal",
        "-allowed_media_types", "video",
        "-rtsp_transport", "tcp", "-timeout", "5000000",
        "-skip_frame", "nokey", "-i", target_url,
        "-frames:v", "1", "-update", "1", "-q:v", "6", "-y", str(tmp_jpg),
    ]
    try:
        r = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=8)
        if r.returncode == 0 and tmp_jpg.exists() and tmp_jpg.stat().st_size > 500:
            os.replace(tmp_jpg, final_jpg)
            SNAP_META[name] = {"ts": time.time(), "ok": True}
            return
    except Exception:
        pass
    try:
        tmp_jpg.unlink(missing_ok=True)
    except Exception:
        pass
    prev = SNAP_META.get(name, {})
    SNAP_META[name] = {"ts": prev.get("ts", 0), "ok": False}


def snapshot_scheduler_worker():
    """Round-robin keyframe capture (Frigate-style) preferring _sub streams for minimal Wi-Fi load."""
    pool = ThreadPoolExecutor(max_workers=SNAP_WORKERS)
    while True:
        try:
            _, cfg = mtx_request("GET", "/v3/config/paths/list")
            _, live = mtx_request("GET", "/v3/paths/list")
            live_map = {p["name"]: p for p in live.get("items", [])}
            paired = pair_dual_stream_paths(cfg.get("items", []), live_map)
            tasks = []
            for cam in paired:
                if cam["has_sub"] and cam["sub_ready"]:
                    tasks.append((cam["name"], cam["sub_source"] or cam["source"], True, cam["sub_path"]))
                elif cam["ready"]:
                    tasks.append((cam["name"], cam["source"], True, cam["name"]))
                elif cam["sub_source"]:
                    tasks.append((cam["name"], cam["sub_source"], False, cam["sub_path"]))
                elif cam["source"]:
                    tasks.append((cam["name"], cam["source"], False, cam["name"]))
            if tasks:
                futs = [pool.submit(capture_one_snapshot, n, src, rdy, mp) for n, src, rdy, mp in tasks]
                for f in futs:
                    try:
                        f.result(timeout=8)
                    except Exception:
                        pass
            time.sleep(1.0)
        except Exception:
            time.sleep(3.0)


def hash_password(pwd: str, salt_hex: str | None = None) -> str:
    """OWASP-compliant memory-hard password hashing using Python stdlib hashlib.scrypt (zero extra deps)."""
    salt = bytes.fromhex(salt_hex) if salt_hex else secrets.token_bytes(16)
    dk = hashlib.scrypt(pwd.encode("utf-8"), salt=salt, n=16384, r=8, p=1, dklen=32)
    return f"scrypt${salt.hex()}${dk.hex()}"


def _verify_hash_value(pwd: str, stored_hash: str) -> tuple[bool, str | None]:
    """Verify password against scrypt$ or legacy SHA-256 hash; return (ok, upgraded_scrypt_or_none)."""
    sh = str(stored_hash or "").strip()
    if not sh:
        return False, None
    if sh.startswith("scrypt$"):
        parts = sh.split("$")
        if len(parts) == 3:
            try:
                expected = hash_password(pwd, salt_hex=parts[1])
                return secrets.compare_digest(sh, expected), None
            except ValueError:
                return False, None
        return False, None
    legacy_sha = hashlib.sha256(pwd.encode("utf-8")).hexdigest()
    if secrets.compare_digest(sh, legacy_sha):
        return True, hash_password(pwd)
    return False, None


def verify_password(pwd: str) -> bool:
    s = load_settings()
    stored_hash = str(s.get("password_hash") or "").strip()
    if stored_hash:
        ok, upgraded = _verify_hash_value(pwd, stored_hash)
        if ok and upgraded:
            try:
                save_settings({"password_hash": upgraded})
            except Exception:
                pass
        return ok
    return secrets.compare_digest(pwd, NVR_PASS)


def _resolve_users_file() -> Path:
    if USERS_FILE != _DEFAULT_USERS_FILE:
        return USERS_FILE
    return SETTINGS_FILE.parent / "users.json"


def _sanitize_username(raw: str) -> str:
    return re.sub(r"[^a-z0-9_.-]", "", str(raw or "").strip().lower())[:32]


def _sanitize_valid_until(raw: str | None) -> str:
    txt = str(raw or "").strip()
    if not txt:
        return ""
    if re.match(r"^\d{4}-\d{2}-\d{2}$", txt):
        return txt
    raise ValueError("Format tanggal masa berlaku wajib YYYY-MM-DD")


def _is_user_tenure_expired(urec: dict) -> bool:
    vu = str(urec.get("valid_until") or "").strip()
    if not vu:
        return False
    today = datetime.now().strftime("%Y-%m-%d")
    return today > vu


def _sanitize_allowed_cameras(raw_cams) -> list[str]:
    if not raw_cams or raw_cams == "*" or (isinstance(raw_cams, list) and "*" in raw_cams):
        return ["*"]
    items = raw_cams if isinstance(raw_cams, list) else re.split(r"[\s,;]+", str(raw_cams))
    out: list[str] = []
    for item in items:
        s = str(item or "").strip()
        if not s:
            continue
        if s == "*":
            return ["*"]
        if s.startswith("zone:"):
            z = re.sub(r"[^a-zA-Z0-9_-]", "", s[5:])
            tok = f"zone:{z}" if z else ""
        else:
            tok = re.sub(r"[^a-zA-Z0-9_-]", "", s)
        if tok and tok not in out:
            out.append(tok)
    return out or ["*"]


def _sanitize_permissions_list(raw_perms, rbac_pol: dict | None = None) -> list[str]:
    pol = rbac_pol or get_rbac_policy()
    valid_set = set(pol["all_permissions"])
    if not isinstance(raw_perms, list):
        return []
    out: list[str] = []
    for p in raw_perms:
        ps = str(p or "").strip()
        if ps in valid_set and ps not in out:
            out.append(ps)
    return out


def _bootstrap_primary_user_record(s: dict | None = None) -> dict:
    st = s if s is not None else load_settings()
    stored_hash = str(st.get("password_hash") or "").strip() or hash_password(NVR_PASS)
    uname = _sanitize_username(NVR_USER) or "admin"
    return {
        "username": uname,
        "display_name": "Teknisi Maintenance",
        "role": "teknisi",
        "password_hash": stored_hash,
        "enabled": True,
        "permissions": None,
        "allowed_cameras": ["*"],
        "valid_until": "",
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "updated_by": "system",
    }


def load_users_store() -> dict:
    """Load multi-user RBAC store (`users.json`), transparently bootstrapping primary Teknisi account."""
    pol = get_rbac_policy()
    ufile = _resolve_users_file()
    users: dict[str, dict] = {}
    role_defaults: dict[str, dict] = {}
    with _USERS_LOCK:
        if ufile.exists():
            try:
                raw = json.loads(ufile.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    raw_users = raw.get("users") if isinstance(raw.get("users"), dict) else {}
                    for k, rec in raw_users.items():
                        if not isinstance(rec, dict):
                            continue
                        uname = _sanitize_username(rec.get("username") or k)
                        if not uname:
                            continue
                        role = str(rec.get("role") or "admin_kantor").strip().lower()
                        if role == "admin":
                            role = "teknisi"
                        if role not in FIXED_USER_ROLES:
                            continue
                        raw_perms = rec.get("permissions")
                        perms = _sanitize_permissions_list(raw_perms, pol) if isinstance(raw_perms, list) else None
                        users[uname] = {
                            "username": uname,
                            "display_name": str(rec.get("display_name") or uname).strip()[:64],
                            "role": role,
                            "password_hash": str(rec.get("password_hash") or "").strip(),
                            "enabled": bool(rec.get("enabled", True)),
                            "permissions": perms,
                            "allowed_cameras": _sanitize_allowed_cameras(rec.get("allowed_cameras")),
                            "valid_until": str(rec.get("valid_until") or "").strip()[:10],
                            "updated_at": str(rec.get("updated_at") or ""),
                            "updated_by": str(rec.get("updated_by") or "system"),
                        }
                    raw_rd = raw.get("role_defaults") if isinstance(raw.get("role_defaults"), dict) else {}
                    for rkey, rcfg in raw_rd.items():
                        if rkey in FIXED_USER_ROLES and rkey not in TIER1_GOVERNANCE_ROLES and isinstance(rcfg, dict):
                            entry_rd: dict = {}
                            if isinstance(rcfg.get("permissions"), list):
                                entry_rd["permissions"] = _sanitize_permissions_list(rcfg["permissions"], pol)
                            if "allowed_cameras" in rcfg:
                                entry_rd["allowed_cameras"] = _sanitize_allowed_cameras(rcfg.get("allowed_cameras"))
                            if entry_rd:
                                role_defaults[rkey] = entry_rd
            except Exception:
                pass
        if not users:
            boot = _bootstrap_primary_user_record()
            users[boot["username"]] = boot
    return {"users": users, "role_defaults": role_defaults}


def _count_active_tier1_users(users_map: dict[str, dict]) -> int:
    cnt = 0
    for u in users_map.values():
        if (
            u.get("role") in TIER1_GOVERNANCE_ROLES
            and u.get("enabled", True)
            and not _is_user_tenure_expired(u)
        ):
            cnt += 1
    return cnt


def save_users_store(store: dict) -> dict:
    users_map = dict(store.get("users") or {})
    if _count_active_tier1_users(users_map) < 1:
        raise ValueError("Wajib menyisakan minimal 1 akun aktif Mitra atau Teknisi (anti-lockout)")
    payload = {
        "users": users_map,
        "role_defaults": dict(store.get("role_defaults") or {}),
    }
    ufile = _resolve_users_file()
    ufile.parent.mkdir(parents=True, exist_ok=True)
    tmp = ufile.with_suffix(".tmp")
    with _USERS_LOCK:
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        if platform.system() != "Windows":
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
        os.replace(tmp, ufile)
    return payload


def resolve_role_effective_permissions(
    role: str,
    explicit_perms: list[str] | None = None,
    settings: dict | None = None,
    role_defaults: dict | None = None,
    rbac_pol: dict | None = None,
) -> list[str]:
    pol = rbac_pol or get_rbac_policy()
    st = settings if settings is not None else load_settings()
    if role in TIER1_GOVERNANCE_ROLES:
        return list(pol["all_permissions"])
    role_meta = pol["roles"].get(role) or pol["roles"]["kiosk"]
    if isinstance(explicit_perms, list):
        perms = _sanitize_permissions_list(explicit_perms, pol)
    elif role_defaults and role in role_defaults and isinstance(role_defaults[role].get("permissions"), list):
        perms = _sanitize_permissions_list(role_defaults[role]["permissions"], pol)
    else:
        perms = list(role_meta["default_permissions"])

    if role == "kasppg":
        can_delegate = bool(st.get("kasppg_can_manage_staff", pol["kasppg_can_manage_staff_default"]))
        if can_delegate:
            for dp in ("users:manage_staff", "audit:view_staff"):
                if dp not in perms:
                    perms.append(dp)
        else:
            perms = [p for p in perms if p not in ("users:manage_staff", "audit:view_staff", "users:manage_all", "audit:view_all")]
    else:
        perms = [p for p in perms if p not in ("users:manage_all", "users:manage_staff", "audit:view_all", "audit:view_staff")]
    return perms


def authenticate_user_credentials(username: str, password: str) -> tuple[dict | None, str]:
    """Authenticate multi-user login; returns (user_record_or_none, error_reason)."""
    uname = _sanitize_username(username)
    if not uname or not password:
        return None, "invalid"
    store = load_users_store()
    urec = store["users"].get(uname)
    primary_uname = _sanitize_username(NVR_USER) or "admin"

    if urec is None:
        return None, "invalid"
    if not urec.get("enabled", True):
        return None, "disabled"
    if _is_user_tenure_expired(urec):
        return None, "expired"

    sh = str(urec.get("password_hash") or "").strip()
    if sh:
        ok, upgraded = _verify_hash_value(password, sh)
        if not ok and uname == primary_uname:
            # Check settings.json fallback in case password_hash was updated via legacy save_settings
            s = load_settings()
            s_hash = str(s.get("password_hash") or "").strip()
            if s_hash and s_hash != sh:
                ok, upgraded = _verify_hash_value(password, s_hash)
                if ok:
                    sh = upgraded or s_hash
                    upgraded = sh
        if ok:
            if upgraded:
                urec["password_hash"] = upgraded
                store["users"][uname] = urec
                try:
                    save_users_store(store)
                    if uname == primary_uname:
                        save_settings({"password_hash": upgraded})
                except Exception:
                    pass
            return urec, ""
        return None, "invalid"

    if uname == primary_uname and verify_password(password):
        return urec, ""
    return None, "invalid"


def public_user_view(urec: dict, store: dict | None = None, settings: dict | None = None) -> dict:
    pol = get_rbac_policy()
    st = settings if settings is not None else load_settings()
    rd = (store or {}).get("role_defaults") or {}
    role = urec["role"]
    rmeta = pol["roles"].get(role, pol["roles"]["admin_kantor"])
    eff_perms = resolve_role_effective_permissions(role, urec.get("permissions"), settings=st, role_defaults=rd, rbac_pol=pol)
    now = time.time()
    active_sessions = 0
    with _SESSIONS_LOCK:
        for raw in SESSIONS.values():
            norm = _normalize_session_record(raw, now)
            if norm and norm["user"] == urec["username"]:
                active_sessions += 1
    return {
        "username": urec["username"],
        "display_name": urec.get("display_name") or urec["username"],
        "role": role,
        "role_label": rmeta["label"],
        "tier": rmeta["tier"],
        "enabled": bool(urec.get("enabled", True)),
        "tenure_expired": _is_user_tenure_expired(urec),
        "custom_permissions": urec.get("permissions"),
        "effective_permissions": eff_perms,
        "allowed_cameras": urec.get("allowed_cameras") or ["*"],
        "valid_until": urec.get("valid_until") or "",
        "active_sessions": active_sessions,
        "updated_at": urec.get("updated_at") or "",
        "updated_by": urec.get("updated_by") or "",
    }


def is_camera_allowed(ctx: dict, cam_name: str) -> bool:
    """Server-side BOLA check supporting wildcard `*`, explicit camera names, and `zone:<code>`."""
    if not ctx.get("authenticated"):
        return False
    allowed = ctx.get("allowed_cameras") or ["*"]
    if "*" in allowed:
        return True
    clean = re.sub(r"[^a-zA-Z0-9_-]", "", str(cam_name or "").strip())
    if not clean:
        return False
    base_cam = clean[:-4] if clean.endswith("_sub") and len(clean) > 4 else clean
    if base_cam in allowed or clean in allowed:
        return True
    zmap = get_camera_zone_map()
    zcode = zmap.get(base_cam, "")
    if zcode and f"zone:{zcode}" in allowed:
        return True
    return False


def _enforce_actor_user_governance(
    actor_ctx: dict,
    target_role: str,
    existing_user: dict | None,
    proposed_perms: list[str] | None,
    proposed_cams: list[str],
    store: dict,
    settings: dict,
) -> tuple[list[str] | None, list[str]]:
    """Enforce 3-tier hierarchy & Strict Privilege Ceiling when `kasppg` manages Tier 3 staff."""
    pol = get_rbac_policy()
    if target_role not in FIXED_USER_ROLES:
        raise ValueError(f"Role '{target_role}' tidak valid. Pilih satu dari 8 role baku SPPG.")

    actor_perms = set(actor_ctx.get("permissions") or [])
    if "users:manage_all" in actor_perms:
        return proposed_perms, proposed_cams

    if "users:manage_staff" not in actor_perms:
        raise PermissionError("Anda tidak memiliki otorisasi untuk mengelola akun pengguna")

    # Delegated Ka. SPPG path: strictly limited to Tier 3 staff roles
    if existing_user is not None and existing_user.get("role") not in TIER3_STAFF_ROLES:
        raise PermissionError("Kepala SPPG tidak berwenang mengubah akun Mitra, Teknisi, atau Ka. SPPG")
    if target_role not in TIER3_STAFF_ROLES:
        raise PermissionError("Kepala SPPG hanya berwenang mengatur akun Staf Kantor & Security (Tier 3)")

    # Strict Privilege Ceiling on permissions
    if isinstance(proposed_perms, list):
        clean_p = _sanitize_permissions_list(proposed_perms, pol)
        disallowed = [p for p in clean_p if p not in actor_perms]
        if disallowed:
            raise PermissionError(f"Melebihi plafon izin Kepala SPPG: {', '.join(disallowed)}")
        final_perms: list[str] | None = clean_p
    else:
        role_eff = resolve_role_effective_permissions(
            target_role,
            None,
            settings=settings,
            role_defaults=store.get("role_defaults"),
            rbac_pol=pol,
        )
        # Clamp inherited role template to Ka. SPPG's own current permissions
        clamped = [p for p in role_eff if p in actor_perms]
        final_perms = clamped if len(clamped) != len(role_eff) else None

    # Strict Privilege Ceiling on camera scope
    actor_cams = actor_ctx.get("allowed_cameras") or ["*"]
    if "*" not in actor_cams:
        if "*" in proposed_cams:
            proposed_cams = list(actor_cams)
        else:
            outside = [c for c in proposed_cams if c not in actor_cams]
            if outside:
                raise PermissionError(f"Cakupan kamera di luar akses Kepala SPPG: {', '.join(outside)}")

    return final_perms, proposed_cams


def upsert_user_account(actor_ctx: dict, payload: dict, target_username: str | None = None, is_create: bool = False) -> dict:
    """Create or update a user account under 3-tier RBAC & anti-lockout invariants."""
    pol = get_rbac_policy()
    st = load_settings()
    store = load_users_store()
    uname = _sanitize_username(target_username or payload.get("username") or "")
    if not uname or len(uname) < 2:
        raise ValueError("Username minimal 2 karakter (huruf kecil, angka, titik, garis bawah, strip)")

    existing = store["users"].get(uname)
    if is_create and existing is not None:
        raise ValueError(f"Username '{uname}' sudah terdaftar")
    if not is_create and existing is None and target_username is not None:
        raise KeyError(f"Akun '{uname}' tidak ditemukan")

    role = str(payload.get("role") or (existing["role"] if existing else "admin_kantor")).strip().lower()
    if role not in FIXED_USER_ROLES:
        raise ValueError(f"Role '{role}' tidak dikenal")

    raw_perms = payload["permissions"] if "permissions" in payload else (existing.get("permissions") if existing else None)
    if raw_perms is not None and not isinstance(raw_perms, list):
        raw_perms = None

    raw_cams = (
        _sanitize_allowed_cameras(payload.get("allowed_cameras"))
        if "allowed_cameras" in payload
        else (existing.get("allowed_cameras") if existing else ["*"])
    )
    final_perms, final_cams = _enforce_actor_user_governance(
        actor_ctx=actor_ctx,
        target_role=role,
        existing_user=existing,
        proposed_perms=raw_perms,
        proposed_cams=raw_cams,
        store=store,
        settings=st,
    )

    new_pwd = str(payload.get("password") or "")
    if existing is None and not new_pwd:
        raise ValueError("Password wajib diisi untuk akun baru")
    if new_pwd and len(new_pwd) < pol["min_password_length"]:
        raise ValueError(f"Password minimal {pol['min_password_length']} karakter")

    pwd_hash = hash_password(new_pwd) if new_pwd else existing["password_hash"]  # type: ignore[index]
    valid_until = (
        _sanitize_valid_until(payload.get("valid_until"))
        if "valid_until" in payload
        else (existing.get("valid_until", "") if existing else "")
    )
    enabled = bool(payload["enabled"]) if "enabled" in payload else (existing.get("enabled", True) if existing else True)
    display_name = str(
        payload.get("display_name")
        if "display_name" in payload
        else (existing.get("display_name") if existing else pol["roles"][role]["label"])
    ).strip()[:64] or uname

    updated_rec = {
        "username": uname,
        "display_name": display_name,
        "role": role,
        "password_hash": pwd_hash,
        "enabled": enabled,
        "permissions": final_perms,
        "allowed_cameras": final_cams,
        "valid_until": valid_until,
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "updated_by": str(actor_ctx.get("user") or "system"),
    }
    store["users"][uname] = updated_rec
    save_users_store(store)

    primary_uname = _sanitize_username(NVR_USER) or "admin"
    if uname == primary_uname and new_pwd:
        save_settings({"password_hash": pwd_hash})

    # Revoke active sessions if password changed, disabled, role changed, or permissions restricted
    if existing is not None:
        should_revoke = (
            bool(new_pwd)
            or not enabled
            or existing.get("role") != role
            or existing.get("permissions") != final_perms
            or existing.get("allowed_cameras") != final_cams
            or _is_user_tenure_expired(updated_rec)
        )
        if should_revoke:
            revoke_user_sessions(username=uname)

    return public_user_view(updated_rec, store=store, settings=st)


def delete_user_account(actor_ctx: dict, target_username: str) -> bool:
    uname = _sanitize_username(target_username)
    if not uname:
        raise ValueError("Username tidak valid")
    if uname == str(actor_ctx.get("user") or "").lower():
        raise ValueError("Tidak dapat menghapus akun yang sedang Anda gunakan sendiri")

    store = load_users_store()
    existing = store["users"].get(uname)
    if existing is None:
        raise KeyError(f"Akun '{uname}' tidak ditemukan")

    actor_perms = set(actor_ctx.get("permissions") or [])
    if "users:manage_all" not in actor_perms:
        if "users:manage_staff" not in actor_perms or existing.get("role") not in TIER3_STAFF_ROLES:
            raise PermissionError("Anda tidak berwenang menghapus akun ini")

    del store["users"][uname]
    save_users_store(store)
    revoke_user_sessions(username=uname)
    return True


def rotate_or_freeze_kasppg(actor_ctx: dict, payload: dict) -> dict:
    """1-Click Rolling / Freeze mitigation for Kepala SPPG (exclusively Tier 1 Mitra & Teknisi)."""
    actor_perms = set(actor_ctx.get("permissions") or [])
    if "users:manage_all" not in actor_perms or actor_ctx.get("role") not in TIER1_GOVERNANCE_ROLES:
        raise PermissionError("Hanya Mitra atau Teknisi yang berwenang melakukan Rolling / Freeze Kepala SPPG")

    pol = get_rbac_policy()
    action = str(payload.get("action") or "rotate").strip().lower()
    store = load_users_store()
    st = load_settings()
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    actor_name = str(actor_ctx.get("user") or "tier1")

    if action == "freeze":
        frozen_users: list[str] = []
        for uname, urec in store["users"].items():
            if urec.get("role") == "kasppg" and urec.get("enabled", True):
                urec["enabled"] = False
                urec["updated_at"] = now_str
                urec["updated_by"] = actor_name
                frozen_users.append(uname)
        save_users_store(store)
        if payload.get("reset_delegation", True):
            st = save_settings({"kasppg_can_manage_staff": False})
        revoked = revoke_user_sessions(role="kasppg")
        return {
            "ok": True,
            "action": "freeze",
            "frozen_accounts": frozen_users,
            "revoked_sessions": revoked,
            "kasppg_can_manage_staff": bool(st.get("kasppg_can_manage_staff", False)),
        }

    if action != "rotate":
        raise ValueError("Aksi rolling harus 'rotate' atau 'freeze'")

    target_uname = _sanitize_username(payload.get("username") or "kasppg") or "kasppg"
    existing_target = store["users"].get(target_uname)
    if existing_target is not None and existing_target.get("role") in TIER1_GOVERNANCE_ROLES:
        raise ValueError(f"Username '{target_uname}' adalah akun Tier 1; gunakan username khusus Kepala SPPG")

    new_pwd = str(payload.get("new_password") or payload.get("password") or "")
    if len(new_pwd) < pol["min_password_length"]:
        raise ValueError(f"Password pejabat Ka. SPPG baru minimal {pol['min_password_length']} karakter")

    new_display = str(payload.get("new_display_name") or payload.get("display_name") or "Kepala SPPG").strip()[:64]
    valid_until = _sanitize_valid_until(payload.get("valid_until"))
    raw_perms = payload.get("permissions")
    perms = _sanitize_permissions_list(raw_perms, pol) if isinstance(raw_perms, list) else None
    cams = _sanitize_allowed_cameras(payload.get("allowed_cameras")) if "allowed_cameras" in payload else ["*"]

    # Disable any previous distinct kasppg accounts so outgoing official's personal login is locked immediately
    previous_accounts: list[str] = []
    for uname, urec in store["users"].items():
        if urec.get("role") == "kasppg" and uname != target_uname:
            if urec.get("enabled", True):
                previous_accounts.append(uname)
            urec["enabled"] = False
            urec["updated_at"] = now_str
            urec["updated_by"] = actor_name

    new_rec = {
        "username": target_uname,
        "display_name": new_display,
        "role": "kasppg",
        "password_hash": hash_password(new_pwd),
        "enabled": True,
        "permissions": perms,
        "allowed_cameras": cams,
        "valid_until": valid_until,
        "updated_at": now_str,
        "updated_by": actor_name,
    }
    store["users"][target_uname] = new_rec
    save_users_store(store)

    if "kasppg_can_manage_staff" in payload:
        st = save_settings({"kasppg_can_manage_staff": bool(payload.get("kasppg_can_manage_staff"))})
    elif payload.get("reset_delegation", True):
        st = save_settings({"kasppg_can_manage_staff": False})

    revoked = revoke_user_sessions(role="kasppg")
    return {
        "ok": True,
        "action": "rotate",
        "deactivated_previous": previous_accounts,
        "revoked_sessions": revoked,
        "kasppg_can_manage_staff": bool(st.get("kasppg_can_manage_staff", False)),
        "user": public_user_view(new_rec, store=store, settings=st),
    }


def _resolve_audit_file() -> Path:
    if AUDIT_LOG_FILE != _DEFAULT_AUDIT_LOG_FILE:
        return AUDIT_LOG_FILE
    return SETTINGS_FILE.parent / "audit_access.jsonl"


def _summarize_user_agent(ua_raw: str) -> str:
    ua = str(ua_raw or "").strip()
    if not ua:
        return "CLI/API"
    ul = ua.lower()
    if "iphone" in ul:
        os_tag = "iPhone"
    elif "ipad" in ul:
        os_tag = "iPad"
    elif "android" in ul:
        os_tag = "Android"
    elif "windows" in ul:
        os_tag = "Windows"
    elif "macintosh" in ul or "mac os" in ul:
        os_tag = "macOS"
    elif "linux" in ul or "x11" in ul:
        os_tag = "Linux"
    else:
        os_tag = "Other"

    if "edg/" in ul:
        br_tag = "Edge"
    elif "chrome/" in ul or "crios/" in ul:
        br_tag = "Chrome"
    elif "firefox/" in ul or "fxios/" in ul:
        br_tag = "Firefox"
    elif "safari/" in ul:
        br_tag = "Safari"
    elif "curl" in ul or "python" in ul:
        br_tag = "Script"
    else:
        br_tag = "App"
    return f"{os_tag}/{br_tag}"[:32]


def record_access_audit(
    *,
    ctx: dict | None,
    action: str,
    target: str = "",
    result: str = "ALLOW",
    client_ip: str = "",
    channel: str = "LAN",
    device: str = "",
    detail: str = "",
    dedup_sec: int = 0,
) -> dict | None:
    """Append-only forensic role-based access & violation logger (`audit_access.jsonl`, 0o600, non-deletable)."""
    global _AUDIT_LINE_COUNT, _AUDIT_COUNT_PATH
    pol = get_rbac_policy()
    now = time.time()
    c = ctx or {}
    actor_user = str(c.get("user") or "anonymous").strip()[:48]
    actor_role = str(c.get("role") or "anonymous").strip().lower()[:32]
    rmeta = pol["roles"].get(actor_role)
    actor_role_label = str(c.get("role_label") or (rmeta["label"] if rmeta else "Anonim"))[:48]
    actor_name = str(c.get("display_name") or actor_user).strip()[:64]
    actor_tier = int(c.get("tier") if c.get("tier") is not None else (rmeta["tier"] if rmeta else 0))

    act_clean = re.sub(r"[^A-Z0-9_]", "_", str(action or "EVENT").strip().upper())[:48]
    tgt_clean = str(target or "").strip()[:120]
    res_clean = "DENY" if str(result).upper() == "DENY" else "ALLOW"

    with _AUDIT_LOCK:
        if dedup_sec > 0 and res_clean == "ALLOW":
            dkey = (actor_user, act_clean, tgt_clean)
            last_ts = _AUDIT_DEDUP_CACHE.get(dkey, 0.0)
            if (now - last_ts) < dedup_sec:
                return None
            if len(_AUDIT_DEDUP_CACHE) >= 512:
                # Prune oldest half to bound memory strictly on 4GB RAM hardware
                cutoff_items = sorted(_AUDIT_DEDUP_CACHE.items(), key=lambda kv: kv[1])[256:]
                _AUDIT_DEDUP_CACHE.clear()
                _AUDIT_DEDUP_CACHE.update(cutoff_items)
            _AUDIT_DEDUP_CACHE[dkey] = now

        entry = {
            "ts": datetime.fromtimestamp(now).strftime("%Y-%m-%d %H:%M:%S"),
            "epoch": round(now, 3),
            "actor_user": actor_user,
            "actor_name": actor_name,
            "actor_role": actor_role,
            "actor_role_label": actor_role_label,
            "actor_tier": actor_tier,
            "action": act_clean,
            "target": tgt_clean,
            "result": res_clean,
            "client_ip": str(client_ip or "").strip()[:48],
            "channel": str(channel or "LAN").strip()[:24],
            "device": str(device or "").strip()[:32],
            "detail": str(detail or "").strip()[:200],
        }

        afile = _resolve_audit_file()
        afile.parent.mkdir(parents=True, exist_ok=True)
        afile_key = str(afile)
        max_entries = pol["audit_max_entries"]
        is_new = not afile.exists()

        # Track exact active line count (initialized once per path) so `max_entries` is strictly enforced.
        if _AUDIT_LINE_COUNT is None or _AUDIT_COUNT_PATH != afile_key:
            if is_new:
                _AUDIT_LINE_COUNT = 0
            else:
                try:
                    _AUDIT_LINE_COUNT = sum(
                        1 for ln in afile.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()
                    )
                except OSError:
                    _AUDIT_LINE_COUNT = 0
            _AUDIT_COUNT_PATH = afile_key

        # Rotate BEFORE appending once active file reaches the cap: active <= max_entries, archive `.1` bounded.
        if not is_new and _AUDIT_LINE_COUNT >= max_entries:
            arch = afile.with_suffix(".jsonl.1")
            try:
                os.replace(afile, arch)
                if platform.system() != "Windows":
                    try:
                        os.chmod(arch, 0o600)
                    except OSError:
                        pass
                _AUDIT_LINE_COUNT = 0
            except OSError:
                pass

        line_bytes = (json.dumps(entry, ensure_ascii=False) + "\n").encode("utf-8")
        # Create with 0o600 from the first syscall (no 0644 race window), then harden pre-existing files.
        fd = os.open(afile, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "ab") as fh:
            fh.write(line_bytes)
        if platform.system() != "Windows":
            try:
                os.chmod(afile, 0o600)
            except OSError:
                pass
        _AUDIT_LINE_COUNT += 1
        return entry


def query_access_audit(
    actor_ctx: dict,
    *,
    role_filter: str = "",
    result_filter: str = "",
    action_filter: str = "",
    user_filter: str = "",
    search_q: str = "",
    limit: int = 100,
) -> dict:
    """Read & filter append-only forensic access logs enforcing Tier 1 vs Delegated Tier 2 visibility."""
    perms = set(actor_ctx.get("permissions") or [])
    can_view_all = "audit:view_all" in perms
    can_view_staff = "audit:view_staff" in perms
    if not (can_view_all or can_view_staff):
        raise PermissionError("Anda tidak berwenang melihat log audit akses")

    pol = get_rbac_policy()
    cap_limit = max(1, min(pol["audit_max_entries"], int(limit)))
    rf = str(role_filter or "").strip().lower()
    resf = str(result_filter or "").strip().upper()
    af = str(action_filter or "").strip().upper()
    uf = str(user_filter or "").strip().lower()
    qf = str(search_q or "").strip().lower()

    afile = _resolve_audit_file()
    arch = afile.with_suffix(".jsonl.1")
    raw_lines: list[str] = []
    with _AUDIT_LOCK:
        for fp in (arch, afile):
            if fp.is_file():
                try:
                    raw_lines.extend(fp.read_text(encoding="utf-8", errors="replace").splitlines())
                except OSError:
                    pass

    matched: list[dict] = []
    by_role: dict[str, int] = {}
    deny_count = 0

    for line in reversed(raw_lines):
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        r_role = str(rec.get("actor_role") or "").lower()
        if not can_view_all and r_role not in TIER3_STAFF_ROLES:
            continue

        by_role[r_role] = by_role.get(r_role, 0) + 1
        if rec.get("result") == "DENY":
            deny_count += 1

        if rf and r_role != rf:
            continue
        if resf in ("ALLOW", "DENY") and rec.get("result") != resf:
            continue
        if af and af not in str(rec.get("action") or "").upper():
            continue
        if uf and str(rec.get("actor_user") or "").lower() != uf:
            continue
        if qf:
            hay = " ".join(
                str(rec.get(k) or "")
                for k in ("actor_user", "actor_name", "actor_role_label", "action", "target", "detail", "client_ip")
            ).lower()
            if qf not in hay:
                continue
        matched.append(rec)

    return {
        "ok": True,
        "scope": "all" if can_view_all else "tier3_staff",
        "summary": {
            "total_matched": len(matched),
            "total_visible": sum(by_role.values()),
            "deny_count": deny_count,
            "by_role": by_role,
        },
        "items": matched[:cap_limit],
    }


def _csv_safe_cell(val: object) -> str:
    """Prevent OWASP CSV formula injection in Excel/LibreOffice exports."""
    s = str(val if val is not None else "").replace("\r", " ").replace("\n", " ").strip()
    if s and s[0] in ("=", "+", "-", "@", "\t"):
        return "'" + s
    return s


def export_access_audit_csv(records: list[dict]) -> bytes:
    """Render filtered forensic audit entries to UTF-8 CSV bytes."""
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "Waktu",
        "Role",
        "Jabatan",
        "Tier",
        "Username",
        "Nama_Pejabat_Staf",
        "Aksi",
        "Target",
        "Hasil",
        "IP_Klien",
        "Jalur_Akses",
        "Perangkat",
        "Keterangan",
    ])
    for r in records:
        writer.writerow([
            _csv_safe_cell(r.get("ts")),
            _csv_safe_cell(r.get("actor_role")),
            _csv_safe_cell(r.get("actor_role_label")),
            _csv_safe_cell(r.get("actor_tier")),
            _csv_safe_cell(r.get("actor_user")),
            _csv_safe_cell(r.get("actor_name")),
            _csv_safe_cell(r.get("action")),
            _csv_safe_cell(r.get("target")),
            _csv_safe_cell(r.get("result")),
            _csv_safe_cell(r.get("client_ip")),
            _csv_safe_cell(r.get("channel")),
            _csv_safe_cell(r.get("device")),
            _csv_safe_cell(r.get("detail")),
        ])
    return buf.getvalue().encode("utf-8")


def sanitize_trusted_ips(raw_ips) -> list[str]:
    """Validate explicit IPv4/IPv6 addresses for trusted Kiosk auto-login (rejects wildcards/CIDRs)."""
    if isinstance(raw_ips, str):
        tokens = re.split(r"[\s,;]+", raw_ips.strip())
    elif isinstance(raw_ips, list):
        tokens = [str(x).strip() for x in raw_ips]
    else:
        return []
    out: list[str] = []
    for tok in tokens:
        if not tok:
            continue
        clean = tok[7:] if tok.startswith("::ffff:") else tok
        try:
            canon = str(ipaddress.ip_address(clean))
        except ValueError:
            continue
        if canon not in out:
            out.append(canon)
    return out


def load_settings() -> dict:
    kp = get_kiosk_policy()
    ap = get_ai_hooks_policy()
    np = get_network_resilience_policy()
    rp = get_rbac_policy()
    default = {
        "telegram_enabled": False,
        "telegram_bot_token": "",
        "telegram_chat_id": "",
        "offline_threshold_sec": 60,
        "kiosk_autologin_localhost": kp["localhost_kiosk_autologin"],
        "kiosk_trusted_ips": [],
        "kiosk_default_role": rp["kiosk_default_role"],
        "kasppg_can_manage_staff": rp["kasppg_can_manage_staff_default"],
        "wizard_protect_lan": rp["wizard_protect_lan_default"],
        "clean_card_autohide": kp["clean_card_autohide"],
        "camera_labels": {},
        "camera_zones": {},
        "reconcile_enabled": np["reconcile_enabled"],
        "ai_hooks_enabled": ap["enabled"],
        "ai_api_key": "",
        "ai_webhook_url": "",
        "ai_schedule_start": ap["schedule_start"],
        "ai_schedule_end": ap["schedule_end"],
        "ai_interval_min": ap["interval_min"],
        "ai_telegram_alerts": ap["default_telegram_alerts"],
    }
    if SETTINGS_FILE.exists():
        try:
            data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                default.update(data)
        except Exception:
            pass
    if not isinstance(default.get("camera_labels"), dict):
        default["camera_labels"] = {}
    if not isinstance(default.get("camera_zones"), dict):
        default["camera_zones"] = {}
    default["kiosk_trusted_ips"] = sanitize_trusted_ips(default.get("kiosk_trusted_ips", []))
    krole = str(default.get("kiosk_default_role") or rp["kiosk_default_role"]).strip().lower()
    default["kiosk_default_role"] = krole if krole in rp["roles"] else rp["kiosk_default_role"]
    default["kasppg_can_manage_staff"] = bool(default.get("kasppg_can_manage_staff", rp["kasppg_can_manage_staff_default"]))
    default["wizard_protect_lan"] = bool(default.get("wizard_protect_lan", rp["wizard_protect_lan_default"]))
    default["ai_hooks_enabled"] = bool(default.get("ai_hooks_enabled", False))
    default["ai_api_key"] = str(default.get("ai_api_key") or "").strip()[:128]
    default["ai_webhook_url"] = str(default.get("ai_webhook_url") or "").strip()[:512]
    default["ai_schedule_start"] = _sanitize_hhmm(default.get("ai_schedule_start"), ap["schedule_start"])
    default["ai_schedule_end"] = _sanitize_hhmm(default.get("ai_schedule_end"), ap["schedule_end"])
    try:
        iv = int(default.get("ai_interval_min", ap["interval_min"]))
    except (TypeError, ValueError):
        iv = ap["interval_min"]
    default["ai_interval_min"] = max(ap["min_interval_min"], min(ap["max_interval_min"], iv))
    default["ai_telegram_alerts"] = bool(default.get("ai_telegram_alerts", False))
    return default


def save_settings(data: dict):
    cur = load_settings()
    cur.update(data)
    SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
    SETTINGS_FILE.write_text(json.dumps(cur, indent=2), encoding="utf-8")
    if "password_hash" in data and _resolve_users_file().exists():
        try:
            store = load_users_store()
            puname = _sanitize_username(NVR_USER) or "admin"
            if puname in store["users"]:
                store["users"][puname]["password_hash"] = str(data["password_hash"])
                save_users_store(store)
        except Exception:
            pass
    return cur


def send_telegram(text: str, token: str | None = None, chat_id: str | None = None) -> tuple[bool, str]:
    s = load_settings()
    tok = token if token is not None else s.get("telegram_bot_token", "")
    cid = chat_id if chat_id is not None else s.get("telegram_chat_id", "")
    if not tok or not cid:
        return False, "Bot Token atau Chat ID belum diisi"
    url = f"https://api.telegram.org/bot{tok}/sendMessage"
    payload = json.dumps({"chat_id": cid, "text": text}).encode("utf-8")
    req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            return resp.status == 200, "Terkirim"
    except Exception as exc:
        return False, str(exc)


_ONVIF_PORT_CACHE: dict[str, int] = {}
_NETIP_PTZ_IPS: set[str] = set()


def _sofia_md5(password: str) -> str:
    """Standard XMEye/Sofia/Xihancam 8-char password hash for NETIP port 34567."""
    import hashlib
    digest = hashlib.md5(password.encode("utf-8")).digest()
    chars = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
    return "".join(chars[(digest[2 * i] + digest[2 * i + 1]) % 62] for i in range(8))


def _netip_packet(session_id: int, seq: int, msg_id: int, payload: dict) -> bytes:
    import struct
    data = (json.dumps(payload, separators=(",", ":")) + "\n\x00").encode("utf-8")
    hdr = struct.pack("<BBBBIIHH I", 0xFF, 0x00, 0x00, 0x00, session_id, seq, 0, msg_id, len(data))
    return hdr + data


def send_netip_ptz(ip: str, action: str, username: str = "admin", password: str = "", port: int = 34567) -> tuple[bool, str]:
    """On-demand NETIP/XMEye (port 34567) PTZ control for Xihancam cameras. Zero background overhead."""
    import struct
    cmd_map = {
        "left": "DirectionLeft",
        "right": "DirectionRight",
        "up": "DirectionUp",
        "down": "DirectionDown",
        "stop": "DirectionLeft",
    }
    if action not in cmd_map:
        return False, "Aksi PTZ tidak dikenal"
    try:
        with socket.create_connection((ip, port), timeout=2.5) as s:
            s.settimeout(2.5)
            # Try provided password first, then empty & 'admin' fallback
            session_hex = ""
            session_int = 0
            for pw in dict.fromkeys((password, "", "admin")):
                login_payload = {
                    "EncryptType": "MD5",
                    "LoginType": "DVRIP-Web",
                    "PassWord": _sofia_md5(pw),
                    "UserName": username or "admin",
                }
                s.sendall(_netip_packet(0, 0, 1000, login_payload))
                hdr = s.recv(20)
                if len(hdr) < 20:
                    continue
                _, _, _, _, sid, _, _, _, dlen = struct.unpack("<BBBBIIHHI", hdr)
                raw = b""
                while len(raw) < dlen:
                    chunk = s.recv(min(4096, dlen - len(raw)))
                    if not chunk:
                        break
                    raw += chunk
                resp = json.loads(raw.decode("utf-8", "ignore").rstrip("\x00\n"))
                if resp.get("Ret") == 100 and resp.get("SessionID"):
                    session_hex = str(resp["SessionID"])
                    session_int = int(session_hex, 16) if session_hex.startswith("0x") else sid
                    break
            if not session_hex:
                return False, "NETIP login ditolak"
            ptz_payload = {
                "Name": "OPPTZControl",
                "OPPTZControl": {
                    "Command": cmd_map[action],
                    "Parameter": {
                        "AUX": {"Number": 0, "Status": "Closed"},
                        "Channel": 0,
                        "MenuOpts": "Enter",
                        "POINT": {"bottom": 0, "left": 0, "right": 0, "top": 0},
                        "Pattern": "SetBegin",
                        "Preset": -1 if action == "stop" else 65535,
                        "Step": 0 if action == "stop" else 5,
                        "Tour": 0,
                    },
                },
                "SessionID": session_hex,
            }
            s.sendall(_netip_packet(session_int, 1, 1400, ptz_payload))
            _NETIP_PTZ_IPS.add(ip)
            return True, f"OK (NETIP {port})"
    except Exception as exc:
        return False, f"NETIP error: {exc}"


def _build_wsse_header(username: str, password: str) -> str:
    """Standard ONVIF WS-Security UsernameToken PasswordDigest SOAP header."""
    import base64
    import hashlib
    import os
    from datetime import datetime, timezone
    nonce_bytes = os.urandom(16)
    created = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    digest = hashlib.sha1(nonce_bytes + created.encode("utf-8") + password.encode("utf-8")).digest()
    return (
        '<s:Header><Security s:mustUnderstand="1" xmlns="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd">'
        '<UsernameToken>'
        f'<Username>{username}</Username>'
        '<Password Type="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-username-token-profile-1.0#PasswordDigest">'
        f'{base64.b64encode(digest).decode()}</Password>'
        '<Nonce EncodingType="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-soap-message-security-1.0#Base64Binary">'
        f'{base64.b64encode(nonce_bytes).decode()}</Nonce>'
        f'<Created xmlns="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-utility-1.0.xsd">{created}</Created>'
        '</UsernameToken></Security></s:Header>'
    )


def send_onvif_ptz(ip: str, action: str, port: int = 8899, profile: str = "PROFILE_000", username: str = "admin", password: str = "") -> tuple[bool, str]:
    if ip in _NETIP_PTZ_IPS:
        return send_netip_ptz(ip, action, username=username, password=password)
    vectors = {
        "left": (-0.5, 0.0),
        "right": (0.5, 0.0),
        "up": (0.0, 0.5),
        "down": (0.0, -0.5),
    }
    if action == "stop":
        inner = (
            '<Stop xmlns="http://www.onvif.org/ver20/ptz/wsdl">'
            f'<ProfileToken>{profile}</ProfileToken>'
            '<PanTilt>true</PanTilt><Zoom>true</Zoom>'
            '</Stop>'
        )
    elif action in vectors:
        x, y = vectors[action]
        inner = (
            '<ContinuousMove xmlns="http://www.onvif.org/ver20/ptz/wsdl">'
            f'<ProfileToken>{profile}</ProfileToken>'
            '<Velocity><PanTilt x="' + str(x) + '" y="' + str(y) + '" xmlns="http://www.onvif.org/ver10/schema"/></Velocity>'
            '</ContinuousMove>'
        )
    else:
        return False, "Aksi PTZ tidak dikenal"

    cached = _ONVIF_PORT_CACHE.get(ip)
    ports = [cached] + [p for p in (port, 8899, 8088, 8080, 80) if p != cached] if cached else list(dict.fromkeys((port, 8899, 8088, 8080, 80)))
    last_err = "ONVIF PTZ tidak merespons"
    for p in ports:
        # On port 8088 (Xihancam), include WS-Security UsernameToken (admin:admin default)
        wsse = _build_wsse_header(username or "admin", password or "admin") if p in (8088, 8080, 80) else ""
        body = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope">'
            f'{wsse}<s:Body>{inner}</s:Body></s:Envelope>'
        )
        url = f"http://{ip}:{p}/onvif/ptz_service"
        req = urllib.request.Request(
            url,
            data=body.encode("utf-8"),
            headers={"Content-Type": "application/soap+xml; charset=utf-8"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=2.5) as resp:
                resp_txt = resp.read(2048).decode("utf-8", "ignore")
                if resp.status == 200 and "Envelope" in resp_txt and "Fault" not in resp_txt:
                    _ONVIF_PORT_CACHE[ip] = p
                    return True, f"OK (port {p})"
                last_err = f"port {p} non-SOAP response"
        except Exception as exc:
            last_err = str(exc)
    # Fallback to NETIP/XMEye (port 34567) for Xihancam cameras
    ok_netip, msg_netip = send_netip_ptz(ip, action, username=username, password=password)
    if ok_netip:
        return True, msg_netip
    return False, f"{last_err} | {msg_netip}"


def mtx_request(method: str, path: str, payload: dict | None = None):
    url = f"{MEDIAMTX_API}{path}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=5) as resp:
        body = resp.read()
        return resp.status, json.loads(body.decode("utf-8")) if body else {}


MAX_PRIORITY_CAMERAS = int(
    os.environ.get("MAX_PRIORITY_CAMERAS", str(_INIT_POLICY.get("nvr_defaults", {}).get("max_priority_cameras", 8)))
)


def build_ffmpeg_cmd(source: str) -> str:
    sp = load_suite_policy().get("streaming", {})
    if sp.get("audio_transcode_aac", True):
        br = str(sp.get("audio_aac_bitrate", "32k")).strip() or "32k"
        return (
            f"ffmpeg -nostdin -hide_banner -nostats -loglevel fatal -allowed_media_types video+audio "
            f"-rtsp_transport tcp -timeout 10000000 -i {source} "
            f"-c:v copy -c:a aac -b:a {br} -f rtsp rtsp://127.0.0.1:$RTSP_PORT/$MTX_PATH"
        )
    return (
        f"ffmpeg -nostdin -hide_banner -nostats -loglevel fatal -allowed_media_types video "
        f"-rtsp_transport tcp -timeout 10000000 -i {source} "
        f"-c:v copy -f rtsp rtsp://127.0.0.1:$RTSP_PORT/$MTX_PATH"
    )


def save_camera_to_yml(name: str, source: str, priority: bool = True):
    if not MEDIAMTX_YML.exists():
        return
    text = MEDIAMTX_YML.read_text(encoding="utf-8")
    pattern = re.compile(rf"(?m)^  {re.escape(name)}:\n(?:    .*\n)*")
    text = pattern.sub("", text)
    if not text.endswith("\n"):
        text += "\n"
    if "\npaths:\n" not in text and not text.startswith("paths:\n"):
        text += "\npaths:\n"
    cmd = build_ffmpeg_cmd(source)
    if priority:
        block = f"  {name}:\n    record: yes\n    runOnInit: {cmd}\n    runOnInitRestart: yes\n"
    else:
        block = f"  {name}:\n    record: yes\n    runOnDemand: {cmd}\n    runOnDemandRestart: yes\n    runOnDemandCloseAfter: 15s\n"
    text += block
    MEDIAMTX_YML.write_text(text, encoding="utf-8")


def apply_camera_priorities(priority_names: list[str]) -> tuple[bool, str, list[str]]:
    if not MEDIAMTX_YML.exists():
        return False, "mediamtx.yml tidak ditemukan", []
    _, cfg = mtx_request("GET", "/v3/config/paths/list")
    cam_sources: dict[str, str] = {}
    for c in cfg.get("items", []):
        name = c["name"]
        # Never rewrite *_sub blocks — keep their record: no & runOnDemand/transcode intact!
        if name == "all_others" or name.endswith("_sub"):
            continue
        raw = c.get("runOnInit") or c.get("runOnDemand") or c.get("source") or ""
        m = re.search(r"rtsp://\S+", raw)
        if m:
            cam_sources[name] = m.group(0)
    clean_prio = []
    for n in priority_names:
        if n in cam_sources and n not in clean_prio:
            clean_prio.append(n)
    if len(clean_prio) > MAX_PRIORITY_CAMERAS:
        return False, f"Maksimal {MAX_PRIORITY_CAMERAS} kamera prioritas", []
    prio_set = set(clean_prio)
    close_after = str(load_suite_policy().get("nvr_defaults", {}).get("ondemand_close_after", "15s"))
    text = MEDIAMTX_YML.read_text(encoding="utf-8")
    for name in cam_sources:
        pattern = re.compile(rf"(?m)^  {re.escape(name)}:\n(?:    .*\n)*")
        text = pattern.sub("", text)
    # Remove trailing all_others temporarily so new blocks stay neatly above it
    has_all_others = bool(re.search(r"(?m)^  all_others:\s*$", text))
    text = re.sub(r"(?m)^  all_others:\s*\n?", "", text)
    if not text.endswith("\n"):
        text += "\n"
    for name in sorted(cam_sources.keys()):
        cmd = build_ffmpeg_cmd(cam_sources[name])
        if name in prio_set:
            text += f"  {name}:\n    record: yes\n    runOnInit: {cmd}\n    runOnInitRestart: yes\n"
        else:
            text += f"  {name}:\n    record: yes\n    runOnDemand: {cmd}\n    runOnDemandRestart: yes\n    runOnDemandCloseAfter: {close_after}\n"
    if has_all_others:
        text += "\n  all_others:\n"
    MEDIAMTX_YML.write_text(text, encoding="utf-8")
    return True, "Prioritas kamera berhasil diperbarui", clean_prio


def remove_camera_from_yml(name: str):
    if not MEDIAMTX_YML.exists():
        return
    text = MEDIAMTX_YML.read_text(encoding="utf-8")
    pattern = re.compile(rf"(?m)^  {re.escape(name)}:\n(?:    .*\n)*")
    text = pattern.sub("", text)
    MEDIAMTX_YML.write_text(text, encoding="utf-8")


def get_system_health():
    global _prev_cpu
    cpu_pct = 0.0
    mem_pct, mem_used_gb, mem_total_gb = 0.0, 0.0, 0.0
    temp_c = None

    if _psutil is not None:
        try:
            cpu_pct = round(float(_psutil.cpu_percent(interval=None)), 1)
            vm = _psutil.virtual_memory()
            mem_pct = round(float(vm.percent), 1)
            mem_used_gb = round((vm.total - vm.available) / (1024**3), 2)
            mem_total_gb = round(vm.total / (1024**3), 2)
        except Exception:
            pass
    else:
        try:
            parts = Path("/proc/stat").read_text().splitlines()[0].split()[1:]
            vals = [int(x) for x in parts[:8]]
            idle = vals[3] + vals[4]
            total = sum(vals)
            if _prev_cpu is not None:
                dt = total - _prev_cpu[0]
                di = idle - _prev_cpu[1]
                if dt > 0:
                    cpu_pct = round((1.0 - di / dt) * 100.0, 1)
            _prev_cpu = (total, idle)
        except Exception:
            pass
        try:
            mem = {}
            for line in Path("/proc/meminfo").read_text().splitlines():
                k, v = line.split(":", 1)
                mem[k] = int(v.strip().split()[0])
            total_kb = mem.get("MemTotal", 0)
            avail_kb = mem.get("MemAvailable", 0)
            used_kb = max(0, total_kb - avail_kb)
            if total_kb:
                mem_pct = round((used_kb / total_kb) * 100.0, 1)
                mem_used_gb = round(used_kb / (1024**2), 2)
                mem_total_gb = round(total_kb / (1024**2), 2)
        except Exception:
            pass

    if platform.system() == "Linux":
        try:
            temps = []
            for tz in Path("/sys/class/thermal").glob("thermal_zone*/temp"):
                try:
                    t = int(tz.read_text().strip()) / 1000.0
                    if 15.0 < t < 115.0:
                        temps.append(t)
                except Exception:
                    pass
            if temps:
                temp_c = round(max(temps), 1)
        except Exception:
            pass

    return {
        "cpu_percent": cpu_pct,
        "mem_percent": mem_pct,
        "mem_used_gb": mem_used_gb,
        "mem_total_gb": mem_total_gb,
        "temp_c": temp_c,
    }


def _get_unused_storage_hint(rec_dir: Path, ov_dirs: list[Path], cam_count: int, prio_count: int) -> dict:
    now = time.time()
    if now - _UNUSED_STORAGE_CACHE["ts"] < 300.0:
        return _UNUSED_STORAGE_CACHE
    try:
        from wizard.storage_manager import scan_storage_pool

        scan = scan_storage_pool(
            record_dir=str(rec_dir),
            overflow_dirs=[str(d) for d in ov_dirs],
            camera_count=max(1, cam_count),
            priority_count=max(1, prio_count),
        )
        _UNUSED_STORAGE_CACHE.update(
            {
                "ts": now,
                "unused_gb": float(scan.get("unused_internal_gb", 0.0)),
                "count": sum(1 for c in scan.get("candidates", []) if not c.get("removable")),
                "projected_days": float(scan.get("projected_est_days_active", 0.0)),
            }
        )
    except Exception:
        _UNUSED_STORAGE_CACHE["ts"] = now
    return _UNUSED_STORAGE_CACHE


def get_disk_info(cameras: list[dict] | None = None):
    rec_dir = get_active_recordings_dir()
    ov_dirs = get_active_overflow_dirs()
    policy = load_suite_policy()
    sm = policy.get("storage_model", {})
    comp_factor = float(sm.get("archive_compression_factor", 2.8))

    target = rec_dir.resolve() if rec_dir.exists() else (rec_dir.parent if rec_dir.parent.exists() else Path("/"))
    usage = shutil.disk_usage(target)
    rec_bytes = 0
    for root_dir in get_all_recording_roots():
        if root_dir.exists():
            for root, _, files in os.walk(root_dir):
                for f in files:
                    try:
                        rec_bytes += (Path(root) / f).stat().st_size
                    except OSError:
                        pass
    tier2_total = 0
    tier2_used = 0
    tier2_free = 0
    tier2_mounted = False
    tiers = [
        {
            "tier": "Tier 1 (Utama)",
            "path": str(rec_dir),
            "total_gb": round(usage.total / (1024**3), 2),
            "free_gb": round(usage.free / (1024**3), 2),
            "percent": round((usage.used / usage.total) * 100, 1) if usage.total else 0,
        }
    ]
    for idx, d in enumerate(ov_dirs, start=2):
        if d != rec_dir and d.exists() and d.is_dir():
            try:
                u2 = shutil.disk_usage(d.resolve())
                tier2_total += u2.total
                tier2_used += u2.used
                tier2_free += u2.free
                tier2_mounted = True
                tiers.append(
                    {
                        "tier": f"Tier {idx} (Overflow)",
                        "path": str(d),
                        "total_gb": round(u2.total / (1024**3), 2),
                        "free_gb": round(u2.free / (1024**3), 2),
                        "percent": round((u2.used / u2.total) * 100, 1) if u2.total else 0,
                    }
                )
            except Exception:
                pass
    t1_free_gb = round(usage.free / (1024**3), 2)
    t2_free_gb = round(tier2_free / (1024**3), 2)
    total_free_gb = round(t1_free_gb + t2_free_gb, 2)
    eff_free_gb = round(t1_free_gb + (t2_free_gb * (comp_factor if ARCHIVE_COMPRESS else 1.0)), 1)

    cams = cameras or []
    prio_count = sum(1 for c in cams if c.get("priority"))
    non_prio_count = max(0, len(cams) - prio_count)
    # Detect whether active sources look like sub-stream (ch00_1 / sub) or main-stream
    uses_sub_rec = bool(cams) and all(("ch00_1" in (c.get("source") or "") or "subtype=1" in (c.get("source") or "")) for c in cams)
    kbps = float(sm.get("substream_kbps", 148.0)) if uses_sub_rec else float(sm.get("mainstream_kbps", 430.0))
    gb_cam_day = (kbps * 1000.0 / 8.0 * 86400.0) / (1024.0**3)
    od_ratio = float(sm.get("ondemand_activity_ratio", 0.15))
    eff_cams = max(1.0, prio_count + (non_prio_count * od_ratio)) if cams else 1.0
    daily_gb = round(eff_cams * gb_cam_day, 2)
    usable_eff_gb = eff_free_gb * (MAX_DISK_PERCENT / 100.0)
    est_days = round(usable_eff_gb / daily_gb, 1) if daily_gb > 0 else 0.0

    hint = _get_unused_storage_hint(rec_dir, ov_dirs, len(cams), prio_count)
    return {
        "total_gb": round(usage.total / (1024**3), 2),
        "used_gb": round(usage.used / (1024**3), 2),
        "free_gb": t1_free_gb,
        "percent": round((usage.used / usage.total) * 100, 1) if usage.total else 0,
        "tier2_mounted": tier2_mounted,
        "tier2_total_gb": round(tier2_total / (1024**3), 2),
        "tier2_free_gb": t2_free_gb,
        "tier2_percent": round((tier2_used / tier2_total) * 100, 1) if tier2_total else 0,
        "total_free_gb": total_free_gb,
        "effective_free_gb": eff_free_gb,
        "daily_gb": daily_gb,
        "est_days": est_days,
        "tiers": tiers,
        "unused_storage_gb": hint["unused_gb"],
        "unused_candidates_count": hint["count"],
        "projected_days_with_unused": hint["projected_days"],
        "archive_compress": ARCHIVE_COMPRESS,
        "max_percent": MAX_DISK_PERCENT,
        "recordings_mb": round(rec_bytes / (1024**2), 2),
    }


def get_all_recording_roots() -> list[Path]:
    rec_dir = get_active_recordings_dir()
    roots = [rec_dir]
    for d in get_active_overflow_dirs():
        if d != rec_dir and d.exists() and d.is_dir():
            roots.append(d)
    return roots


def resolve_recording_file(rel: str) -> Path | None:
    for root in get_all_recording_roots():
        try:
            fp = (root / rel).resolve()
            if str(fp).startswith(str(root.resolve())) and fp.is_file():
                return fp
        except Exception:
            pass
    return None


def list_recordings(index_path: Path | None = None):
    items = []
    seen = set()
    for idx, root in enumerate(get_all_recording_roots()):
        if not root.exists():
            continue
        tier = "primary" if idx == 0 else "archive"
        for cam_dir in sorted(root.iterdir()):
            if not cam_dir.is_dir():
                continue
            for f in cam_dir.iterdir():
                if f.is_file() and f.suffix.lower() in (".mp4", ".ts", ".mkv") and not f.name.endswith(".tmp.mp4"):
                    key = (cam_dir.name, f.name)
                    if key in seen:
                        continue
                    seen.add(key)
                    try:
                        st = f.stat()
                        dt = datetime.fromtimestamp(st.st_mtime)
                        tier_tag = "arsip" if (f.name.endswith(".arch.mp4") or tier == "archive") else "hd"
                        items.append({
                            "camera": cam_dir.name,
                            "filename": f.name,
                            "tier": tier,
                            "tier_tag": tier_tag,
                            "size_mb": round(st.st_size / (1024**2), 2),
                            "date": dt.strftime("%Y-%m-%d"),
                            "mtime": dt.strftime("%Y-%m-%d %H:%M:%S"),
                            "ts": st.st_mtime,
                            "url": f"/recordings/{urllib.parse.quote(cam_dir.name)}/{urllib.parse.quote(f.name)}",
                        })
                    except OSError:
                        pass
    # Merge cloud_index.json (deduplicated: local always wins)
    cloud_idx = load_cloud_index(index_path)
    for _rel_key, meta in (cloud_idx.get("items") or {}).items():
        if not isinstance(meta, dict):
            continue
        cam = str(meta.get("cam") or "").strip()
        fname = str(meta.get("name") or "").strip()
        fid = str(meta.get("id") or "").strip()
        if not cam or not fname or not fid or (cam, fname) in seen:
            continue
        seen.add((cam, fname))
        ts = float(meta.get("mtime") or meta.get("uploaded_at") or 0.0)
        dt = datetime.fromtimestamp(ts) if ts > 0 else datetime.now()
        items.append({
            "camera": cam,
            "filename": fname,
            "tier": "cloud",
            "tier_tag": "cloud",
            "file_id": fid,
            "size_mb": round(int(meta.get("size", 0)) / (1024**2), 2),
            "date": dt.strftime("%Y-%m-%d"),
            "mtime": dt.strftime("%Y-%m-%d %H:%M:%S"),
            "ts": ts,
            "url": f"/api/recordings/cloud/{urllib.parse.quote(fid)}",
        })
    items.sort(key=lambda x: x["ts"], reverse=True)
    return items


def compress_and_move_to_overflow(src: Path, dst_root: Path) -> bool:
    """Kompresi arsip hemat (5fps CRF 32, langsung bisa diputar tanpa dekompresi) lalu pindahkan ke Tier 2."""
    cam_name = src.parent.name
    dst_dir = dst_root / cam_name
    dst_dir.mkdir(parents=True, exist_ok=True)
    dst_file = dst_dir / src.name
    tmp_file = dst_dir / (src.stem + ".tmp.mp4")
    try:
        st = src.stat()
        orig_size = st.st_size
        orig_mtime = (st.st_atime, st.st_mtime)
        if ARCHIVE_COMPRESS and orig_size > 2 * 1024 * 1024:
            run_kwargs: dict = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL, "timeout": 300}
            if platform.system() == "Windows":
                run_kwargs["creationflags"] = getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0)

            vaapi_dev = detect_vaapi_device()
            encoded_ok = False
            if vaapi_dev:
                vaapi_cmd = [
                    "nice", "-n", "19", "ffmpeg", "-nostdin", "-hide_banner", "-nostats", "-loglevel", "fatal",
                    "-vaapi_device", vaapi_dev, "-i", str(src),
                    "-vf", "fps=5,format=nv12,hwupload", "-c:v", "h264_vaapi", "-qp", "32",
                    "-movflags", "+faststart", "-an", "-y", str(tmp_file),
                ]
                rv = subprocess.run(vaapi_cmd, **run_kwargs)
                encoded_ok = rv.returncode == 0 and tmp_file.exists() and 1024 < tmp_file.stat().st_size < orig_size
                if not encoded_ok:
                    tmp_file.unlink(missing_ok=True)

            if not encoded_ok:
                base_cmd = [
                    "ffmpeg", "-nostdin", "-hide_banner", "-nostats", "-loglevel", "fatal",
                    "-i", str(src), "-vf", "fps=5", "-c:v", "libx264", "-preset", "veryfast", "-crf", "32",
                    "-movflags", "+faststart", "-an", "-y", str(tmp_file),
                ]
                cmd = base_cmd if platform.system() == "Windows" else ["nice", "-n", "19"] + base_cmd
                r = subprocess.run(cmd, **run_kwargs)
                encoded_ok = r.returncode == 0 and tmp_file.exists() and 1024 < tmp_file.stat().st_size < orig_size

            if encoded_ok:
                os.replace(tmp_file, dst_file)
                os.utime(dst_file, orig_mtime)
                src.unlink(missing_ok=True)
                mode_tag = "VAAPI" if vaapi_dev else "CPU"
                print(
                    f"[Auto-Overflow+Compress:{mode_tag}] {src.name}: {orig_size/1e6:.1f}MB -> {dst_file.stat().st_size/1e6:.1f}MB ({dst_root})",
                    flush=True,
                )
                return True
        tmp_file.unlink(missing_ok=True)
        shutil.copy2(src, dst_file)
        src.unlink(missing_ok=True)
        print(f"[Auto-Overflow] Pindah {src.name} -> {dst_root}", flush=True)
        return True
    except Exception as exc:
        tmp_file.unlink(missing_ok=True)
        print(f"[Auto-Overflow] Gagal pindah {src}: {exc}", flush=True)
        return False


def pick_available_overflow() -> Path | None:
    rec_dir = get_active_recordings_dir()
    for d in get_active_overflow_dirs():
        if d == rec_dir or not d.exists() or not d.is_dir():
            continue
        try:
            u = shutil.disk_usage(d.resolve())
            if u.total and (u.used / u.total) * 100.0 < MAX_DISK_PERCENT:
                return d
        except Exception:
            pass
    return None


_ARCHIVE_FAIL_COOLDOWN: dict[str, float] = {}


def cleanup_orphan_archive_temps(rec_dir: Path | None = None) -> int:
    """Re-Check #11: Bersihkan file yatim *.arch.tmp.mp4 sisa crash/mati lampu saat startup."""
    base_dir = rec_dir if rec_dir is not None else get_active_recordings_dir()
    if not base_dir.exists() or not base_dir.is_dir():
        return 0
    removed = 0
    for cam_dir in base_dir.iterdir():
        if not cam_dir.is_dir():
            continue
        for f in cam_dir.iterdir():
            if f.is_file() and f.name.endswith(".arch.tmp.mp4"):
                try:
                    f.unlink(missing_ok=True)
                    removed += 1
                except OSError:
                    pass
    return removed


def compress_old_recordings_pass(
    rec_dir: Path | None = None,
    now_ts: float | None = None,
    runner=None,
    cloud_used_pct: float = 0.0,
    disk_used_pct: float | None = None,
    loadavg_fn=None,
) -> dict:
    """Lapis 2 (Adaptive Multi-Grade): Kompresi H.264 +faststart + Smart Downscale + CPU Load Guard."""
    cfg = get_archive_compress_policy()
    grade_name, grade = select_adaptive_archive_grade(cloud_used_pct, cfg)
    result = {
        "enabled": cfg["enabled"],
        "grade": grade_name,
        "compressed": 0,
        "skipped": 0,
        "failed": 0,
        "bytes_saved": 0,
        "skipped_reason": "",
    }
    if not cfg["enabled"]:
        result["skipped_reason"] = "disabled"
        return result

    # Re-Check #6: Head-of-Line Priority Gate (skip jika disk mendekati darurat)
    if disk_used_pct is not None and disk_used_pct >= cfg["pause_above_disk_pct"]:
        result["skipped_reason"] = "disk_high_priority_cleanup"
        return result

    # Re-Check #1: CPU Load Guard
    get_load = loadavg_fn if loadavg_fn is not None else (os.getloadavg if hasattr(os, "getloadavg") else None)
    if get_load is not None:
        try:
            load_1m = float(get_load()[0])
            if load_1m > cfg["max_load_avg"]:
                result["skipped_reason"] = "high_cpu_load"
                return result
        except OSError:
            pass

    base_dir = rec_dir if rec_dir is not None else get_active_recordings_dir()
    if not base_dir.exists() or not base_dir.is_dir():
        return result

    now = float(now_ts) if now_ts is not None else time.time()
    min_age_sec = cfg["min_age_hours"] * 3600.0
    disk_pressure = disk_used_pct is not None and disk_used_pct >= cfg["compress_trigger_disk_pct"]
    min_size = cfg["min_size_bytes"]
    run_fn = runner if runner is not None else subprocess.run
    has_ionice = shutil.which("ionice") is not None

    candidates: list[tuple[float, int, Path]] = []
    for cam_dir in base_dir.iterdir():
        if not cam_dir.is_dir():
            continue
        mp4s = [f for f in cam_dir.iterdir() if f.is_file() and f.suffix.lower() == ".mp4"]
        if not mp4s:
            continue
        mp4s.sort(key=lambda p: p.stat().st_mtime)
        # Skip the newest file per camera so active recordings are never touched
        active_newest = mp4s[-1]
        for f in mp4s:
            if f == active_newest:
                result["skipped"] += 1
                continue
            if f.name.endswith(".arch.mp4") or f.name.endswith(".arch.tmp.mp4") or f.name.endswith(".tmp.mp4"):
                result["skipped"] += 1
                continue
            try:
                st = f.stat()
            except OSError:
                continue
            # Re-Check #12: Clock Drift Guard + Cooldown bagi file gagal/timeout
            if st.st_mtime > now:
                result["skipped"] += 1
                continue
            if (now - _ARCHIVE_FAIL_COOLDOWN.get(str(f), 0.0)) < 3600.0:
                result["skipped"] += 1
                continue
            age_ok = (now - st.st_mtime) >= min_age_sec
            if (not age_ok and not disk_pressure) or st.st_size < min_size:
                result["skipped"] += 1
                continue
            candidates.append((st.st_mtime, st.st_size, f))

    candidates.sort(key=lambda item: item[0])
    scale_filter = f"scale='min({grade['max_width']},iw)':-2"
    for _mtime, orig_size, src in candidates[: cfg["max_per_pass"]]:
        tmp_out = src.with_name(f"{src.stem}.arch.tmp.mp4")
        final_out = src.with_name(f"{src.stem}.arch.mp4")
        prefix = ["ionice", "-c", "3", "nice", "-n", "19"] if has_ionice else ["nice", "-n", "19"]
        cmd = prefix + [
            "ffmpeg", "-nostdin", "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(src),
            "-vf", scale_filter,
            "-c:v", "libx264",
            "-preset", cfg["preset"],
            "-crf", str(grade["crf"]),
            "-r", str(grade["fps"]),
            "-threads", str(cfg["threads"]),
            "-movflags", "+faststart",
            "-an",
            str(tmp_out),
        ]
        try:
            proc = run_fn(cmd, capture_output=True, text=True, timeout=cfg["timeout_sec"])
            rc = getattr(proc, "returncode", 1)
            if rc == 0 and tmp_out.exists():
                new_size = tmp_out.stat().st_size
                if 0 < new_size < orig_size:
                    os.replace(tmp_out, final_out)
                    try:
                        os.utime(final_out, (_mtime, _mtime))
                    except OSError:
                        pass
                    src.unlink(missing_ok=True)
                    result["compressed"] += 1
                    result["bytes_saved"] += orig_size - new_size
                    print(
                        f"[Archive-Compress:{grade_name}] {src.name} -> {final_out.name} "
                        f"({orig_size // 1024}KB -> {new_size // 1024}KB)",
                        flush=True,
                    )
                else:
                    tmp_out.unlink(missing_ok=True)
                    result["skipped"] += 1
            else:
                tmp_out.unlink(missing_ok=True)
                _ARCHIVE_FAIL_COOLDOWN[str(src)] = now
                result["failed"] += 1
        except Exception as exc:
            tmp_out.unlink(missing_ok=True)
            _ARCHIVE_FAIL_COOLDOWN[str(src)] = now
            result["failed"] += 1
            print(f"[Archive-Compress:{grade_name}] Gagal kompres {src.name}: {exc}", flush=True)

    return result


CLOUD_INDEX_FILE = Path("/etc/nvr-web/cloud_index.json")
_CLOUD_ACTIVE_STREAMS = 0
_CLOUD_ACTIVE_STREAMS_LOCK = threading.Lock()
_CLOUD_AUTH_FAIL_STREAK = 0


def load_cloud_index(index_path: Path | None = None) -> dict:
    """Re-Check #13: Baca cloud_index.json dengan fallback aman {} jika korup."""
    p = index_path if index_path is not None else CLOUD_INDEX_FILE
    if p.exists():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data.setdefault("items", {})
                data.setdefault("daily_upload", {"date": "", "bytes": 0})
                data.setdefault("last_full_sync", 0.0)
                data.setdefault("auth_ok", True)
                return data
        except Exception:
            pass
    return {"items": {}, "daily_upload": {"date": "", "bytes": 0}, "last_full_sync": 0.0, "auth_ok": True}


def save_cloud_index(data: dict, index_path: Path | None = None) -> None:
    """Re-Check #13: Atomic write cloud_index.json (.tmp -> os.replace)."""
    p = index_path if index_path is not None else CLOUD_INDEX_FILE
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f"{p.name}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)


def get_cloud_used_pct(index_data: dict | None = None, cfg: dict | None = None) -> tuple[float, float]:
    """Kembalikan (used_gb, used_pct) terhadap cloud_quota_gb dapur."""
    pol = cfg if cfg is not None else get_cloud_archive_policy()
    idx = index_data if index_data is not None else load_cloud_index()
    total_bytes = sum(int(v.get("size", 0)) for v in (idx.get("items") or {}).values() if isinstance(v, dict))
    used_gb = total_bytes / (1024 ** 3)
    quota_gb = max(1.0, float(pol["cloud_quota_gb"]))
    return round(used_gb, 3), round((used_gb / quota_gb) * 100.0, 2)


def _build_cloud_summary(index_path: Path | None = None) -> dict:
    c_cfg = get_cloud_archive_policy()
    c_idx = load_cloud_index(index_path)
    used_gb, used_pct = get_cloud_used_pct(c_idx, c_cfg)
    active_grade, _ = select_adaptive_archive_grade(used_pct)
    return {
        "enabled": c_cfg["enabled"],
        "used_gb": used_gb,
        "quota_gb": c_cfg["cloud_quota_gb"],
        "used_pct": used_pct,
        "active_grade": active_grade,
        "auth_ok": bool(c_idx.get("auth_ok", True)),
    }


def _cloud_date_from_filename(name: str) -> str:
    m = re.match(r"^(\d{4}-\d{2}-\d{2})_", name)
    return m.group(1) if m else datetime.now().strftime("%Y-%m-%d")


def resolve_cloud_file_by_id(file_id: str, index_path: Path | None = None) -> dict | None:
    """Re-Check #4: Whitelist lookup file_id di cloud_index.json dapur ini (anti-IDOR lintas dapur)."""
    fid = str(file_id or "").strip()
    if not fid:
        return None
    idx = load_cloud_index(index_path)
    for meta in (idx.get("items") or {}).values():
        if isinstance(meta, dict) and str(meta.get("id") or "") == fid:
            return meta
    return None


def resolve_cloud_file_by_rel(rel: str, index_path: Path | None = None) -> dict | None:
    """Re-Check #11: Seamless fallback saat file lokal baru saja di-evict ke Cloud."""
    clean = str(rel or "").lstrip("/")
    if not clean:
        return None
    idx = load_cloud_index(index_path)
    meta = (idx.get("items") or {}).get(clean)
    return meta if isinstance(meta, dict) and meta.get("id") else None


def compute_bounded_byte_range(
    range_header: str | None,
    total_size: int,
    max_chunk: int = 2_097_152,
) -> tuple[int, int] | None:
    """Re-Check #7: Parse HTTP Range header dan batasi panjang chunk ke max_chunk (default 2 MB)."""
    if total_size <= 0:
        return None
    cap = max(65_536, int(max_chunk))
    if not range_header or not str(range_header).strip().lower().startswith("bytes="):
        return (0, min(total_size - 1, cap - 1))
    spec = str(range_header).strip()[6:].split(",", 1)[0].strip()
    parts = spec.split("-", 1)
    if len(parts) != 2:
        return None
    try:
        if parts[0] == "":
            suffix = int(parts[1])
            start = max(0, total_size - suffix)
            end = total_size - 1
        else:
            start = int(parts[0])
            end = int(parts[1]) if parts[1] else (total_size - 1)
    except ValueError:
        return None
    if start < 0 or start >= total_size or end < start:
        return None
    end = min(end, total_size - 1, start + cap - 1)
    return (start, end)


def get_rclone_drive_access_token(remote: str | None = None, runner=None) -> str | None:
    """Ambil OAuth access_token aktif dari konfigurasi rclone lokal."""
    rclone = shutil.which("rclone")
    if not rclone:
        return None
    rem = remote or get_cloud_archive_policy()["rclone_remote"]
    run_fn = runner if runner is not None else subprocess.run
    try:
        proc = run_fn([rclone, "config", "dump"], capture_output=True, text=True, timeout=10)
        if getattr(proc, "returncode", 1) != 0:
            return None
        dump = json.loads(getattr(proc, "stdout", "{}") or "{}")
        tok_raw = (dump.get(rem) or {}).get("token")
        if not tok_raw:
            return None
        tok_obj = json.loads(tok_raw) if isinstance(tok_raw, str) else tok_raw
        return str(tok_obj.get("access_token") or "") or None
    except Exception:
        return None


def _get_sppg_folder_slug() -> str:
    cfg = load_suite_config()
    sppg_id = str(cfg.get("sppg_id") or "SPPG_LOCAL").strip()
    return re.sub(r"[^A-Za-z0-9_-]+", "_", sppg_id) or "SPPG_LOCAL"


def cloud_offload_pass(
    rec_dir: Path | None = None,
    disk_used_pct: float | None = None,
    now_ts: float | None = None,
    runner=None,
    rclone_bin: str | None = None,
    index_path: Path | None = None,
    cfg_override: dict | None = None,
) -> dict:
    """Slice 2: Smooth rclone offload + incremental cloud_index + Two-Phase Safe Eviction + Quota FIFO (--drive-use-trash=false)."""
    global _CLOUD_AUTH_FAIL_STREAK
    cfg = cfg_override if cfg_override is not None else get_cloud_archive_policy()
    res = {
        "enabled": bool(cfg.get("enabled", False)),
        "uploaded": 0,
        "evicted": 0,
        "fifo_deleted": 0,
        "skipped_reason": "",
        "auth_ok": True,
    }
    if not res["enabled"]:
        res["skipped_reason"] = "disabled"
        return res

    rclone = rclone_bin if rclone_bin is not None else shutil.which("rclone")
    if not rclone:
        res["skipped_reason"] = "rclone_not_installed"
        return res

    # Re-Check #15: Tunda upload jika ada user sedang menonton Cloud Playback
    with _CLOUD_ACTIVE_STREAMS_LOCK:
        if _CLOUD_ACTIVE_STREAMS > 0:
            res["skipped_reason"] = "active_cloud_playback"
            return res

    base_dir = rec_dir if rec_dir is not None else get_active_recordings_dir()
    if not base_dir.exists() or not base_dir.is_dir():
        return res

    now = float(now_ts) if now_ts is not None else time.time()
    today_str = datetime.fromtimestamp(now).strftime("%Y-%m-%d")
    idx = load_cloud_index(index_path)
    items: dict = idx.setdefault("items", {})
    daily = idx.setdefault("daily_upload", {"date": today_str, "bytes": 0})
    if daily.get("date") != today_str:
        daily["date"] = today_str
        daily["bytes"] = 0

    run_fn = runner if runner is not None else subprocess.run
    remote = cfg["rclone_remote"]
    sppg_slug = _get_sppg_folder_slug()
    remote_base = f"{remote}:{cfg['remote_root']}/{sppg_slug}"
    has_ionice = shutil.which("ionice") is not None
    prefix = ["ionice", "-c", "3", "nice", "-n", "19"] if has_ionice else ["nice", "-n", "19"]
    index_dirty = False

    # 1. Two-Phase Safe Eviction (Re-Check #3): hapus lokal ONLY jika sudah terverifikasi di cloud_index.json
    if disk_used_pct is not None and disk_used_pct >= float(cfg["eviction_trigger_pct"]):
        for cam_dir in sorted(base_dir.iterdir()):
            if not cam_dir.is_dir():
                continue
            for f in sorted(cam_dir.iterdir(), key=lambda p: p.stat().st_mtime if p.is_file() else 0):
                if not f.is_file() or not f.name.endswith(".arch.mp4"):
                    continue
                rel_key = f"{cam_dir.name}/{f.name}"
                entry = items.get(rel_key)
                if entry and int(entry.get("size", -1)) == f.stat().st_size:
                    try:
                        f.unlink(missing_ok=True)
                        res["evicted"] += 1
                    except OSError:
                        pass

    # Re-Check #6: Head-of-Line Priority Gate (skip upload baru jika disk >= 80%)
    if disk_used_pct is not None and disk_used_pct >= 80.0:
        res["skipped_reason"] = "disk_high_priority_cleanup"
        if index_dirty:
            save_cloud_index(idx, index_path)
        return res

    # 2. Per-Dapur Cloud Quota FIFO dengan --drive-use-trash=false (Re-Check #5 & #19)
    _used_gb, used_pct = get_cloud_used_pct(idx, cfg)
    if used_pct > 95.0 and items:
        oldest_key = min(items.keys(), key=lambda k: float(items[k].get("mtime", 0)))
        oldest = items[oldest_key]
        rpath = oldest.get("remote_path", "")
        if rpath:
            del_cmd = prefix + [rclone, "deletefile", f"{remote}:{rpath}", "--drive-use-trash=false"]
            try:
                dproc = run_fn(del_cmd, capture_output=True, text=True, timeout=cfg["timeout_sec"])
                if getattr(dproc, "returncode", 1) == 0:
                    items.pop(oldest_key, None)
                    res["fifo_deleted"] += 1
                    index_dirty = True
            except Exception:
                pass

    # 3. Daily Upload Cap (Re-Check #8)
    max_daily_bytes = int(float(cfg["max_upload_gb_per_day"]) * (1024 ** 3))
    if int(daily.get("bytes", 0)) >= max_daily_bytes:
        res["skipped_reason"] = "daily_upload_cap_reached"
        if index_dirty:
            save_cloud_index(idx, index_path)
        return res

    # 4. Upload 1 file *.arch.mp4 terlama yang belum ada di cloud_index.json (Re-Check #14)
    upload_candidates: list[tuple[float, int, str, Path]] = []
    for cam_dir in base_dir.iterdir():
        if not cam_dir.is_dir():
            continue
        for f in cam_dir.iterdir():
            if not f.is_file() or not f.name.endswith(".arch.mp4"):
                continue
            try:
                st = f.stat()
            except OSError:
                continue
            rel_key = f"{cam_dir.name}/{f.name}"
            existing = items.get(rel_key)
            if existing and int(existing.get("size", -1)) == st.st_size:
                continue
            upload_candidates.append((st.st_mtime, st.st_size, rel_key, f))

    upload_candidates.sort(key=lambda x: x[0])
    if upload_candidates:
        mtime, size, rel_key, src = upload_candidates[0]
        cam_name = src.parent.name
        date_dir = _cloud_date_from_filename(src.name)
        dest_dir = f"{remote_base}/{cam_name}/{date_dir}"
        up_cmd = prefix + [
            rclone, "copy", str(src), dest_dir,
            "--bwlimit", cfg["bwlimit_schedule"],
            "--transfers", "1",
            "--checkers", "1",
        ]
        try:
            proc = run_fn(up_cmd, capture_output=True, text=True, timeout=cfg["timeout_sec"])
            rc = getattr(proc, "returncode", 1)
            stderr = str(getattr(proc, "stderr", "") or "")
            if rc == 0:
                _CLOUD_AUTH_FAIL_STREAK = 0
                idx["auth_ok"] = True
                # Incremental index update (Re-Check #8)
                file_id = ""
                ls_cmd = [rclone, "lsjson", f"{dest_dir}/{src.name}"]
                ls_proc = run_fn(ls_cmd, capture_output=True, text=True, timeout=30)
                if getattr(ls_proc, "returncode", 1) == 0:
                    try:
                        arr = json.loads(getattr(ls_proc, "stdout", "[]") or "[]")
                        if isinstance(arr, list) and arr:
                            file_id = str(arr[0].get("ID") or "")
                    except Exception:
                        pass
                items[rel_key] = {
                    "id": file_id,
                    "cam": cam_name,
                    "name": src.name,
                    "size": size,
                    "mtime": mtime,
                    "remote_path": f"{cfg['remote_root']}/{sppg_slug}/{cam_name}/{date_dir}/{src.name}",
                    "uploaded_at": now,
                }
                daily["bytes"] = int(daily.get("bytes", 0)) + size
                res["uploaded"] += 1
                index_dirty = True
            else:
                low_err = stderr.lower()
                if "invalid_grant" in low_err or "401" in low_err or "token" in low_err:
                    _CLOUD_AUTH_FAIL_STREAK += 1
                    if _CLOUD_AUTH_FAIL_STREAK >= 2:
                        idx["auth_ok"] = False
                        res["auth_ok"] = False
                        index_dirty = True
                        try:
                            send_telegram(
                                f"⚠️ [Cloud Archive Auth Error] {sppg_slug}: rclone gagal auth ({_CLOUD_AUTH_FAIL_STREAK}x). Cek token OAuth Google Drive."
                            )
                        except Exception:
                            pass
        except Exception as exc:
            print(f"[Cloud-Offload] Gagal upload {src.name}: {exc}", flush=True)

    # 5. Periodic empty folder cleanup (Re-Check #17) setiap index_sync_interval_sec
    if (now - float(idx.get("last_full_sync", 0.0))) >= float(cfg["index_sync_interval_sec"]):
        try:
            run_fn([rclone, "rmdirs", remote_base, "--leave-root"], capture_output=True, text=True, timeout=60)
            idx["last_full_sync"] = now
            index_dirty = True
        except Exception:
            pass

    if index_dirty:
        save_cloud_index(idx, index_path)
    return res


def check_storage_write_permissions() -> list[str]:
    """Pre-Flight Check: Deteksi folder rekaman/overflow yang tidak writable (anti Permission denied diam-diam)."""
    unwritable: list[str] = []
    for root in get_all_recording_roots():
        if root.exists() and root.is_dir() and not os.access(root, os.W_OK):
            unwritable.append(str(root))
    if unwritable:
        msg = f"⚠️ [Storage-PreFlight] Permission denied pada: {', '.join(unwritable)}"
        print(msg, flush=True)
        try:
            send_telegram(msg)
        except Exception:
            pass
    return unwritable


def disk_cleanup_worker():
    """Auto-Overflow + Kompresi Arsip Tier 1 -> Tier 2 saat >85%, dan hapus tertua jika semua Tier penuh."""
    cleanup_orphan_archive_temps()
    check_storage_write_permissions()
    cycle_idx = 0
    while True:
        try:
            rec_dir = get_active_recordings_dir()
            ov_dirs = get_active_overflow_dirs()
            pct = 0.0
            # 1. Kelola Tier 1 (Primary)
            if rec_dir.exists():
                target = rec_dir.resolve()
                usage = shutil.disk_usage(target)
                pct = (usage.used / usage.total) * 100.0 if usage.total else 0.0
                if pct >= MAX_DISK_PERCENT:
                    all_files = []
                    for cam_dir in rec_dir.iterdir():
                        if not cam_dir.is_dir():
                            continue
                        cam_files = [
                            f for f in cam_dir.iterdir()
                            if f.is_file() and f.suffix.lower() in (".mp4", ".ts", ".mkv")
                        ]
                        cam_files.sort(key=lambda p: p.stat().st_mtime)
                        if len(cam_files) > 1:
                            all_files.extend(cam_files[:-1])
                    all_files.sort(key=lambda p: p.stat().st_mtime)
                    for old_file in all_files:
                        ov = pick_available_overflow()
                        if ov:
                            compress_and_move_to_overflow(old_file, ov)
                        else:
                            try:
                                old_file.unlink()
                                print(f"[Auto-Cleanup] Semua Tier penuh, hapus: {old_file}", flush=True)
                            except OSError:
                                pass
                        usage = shutil.disk_usage(target)
                        if (usage.used / usage.total) * 100.0 <= TARGET_DISK_PERCENT:
                            break

            # 2. Kelola Tier 2+ (Overflow): hapus paling lama jika >85%
            for ov in ov_dirs:
                if not ov.exists() or not ov.is_dir():
                    continue
                ov_target = ov.resolve()
                ov_usage = shutil.disk_usage(ov_target)
                if ov_usage.total and (ov_usage.used / ov_usage.total) * 100.0 >= MAX_DISK_PERCENT:
                    ov_files = []
                    for cam_dir in ov.iterdir():
                        if not cam_dir.is_dir():
                            continue
                        for f in cam_dir.iterdir():
                            if f.is_file() and f.suffix.lower() in (".mp4", ".ts", ".mkv") and not f.name.endswith(".tmp.mp4"):
                                ov_files.append(f)
                    ov_files.sort(key=lambda p: p.stat().st_mtime)
                    for old_file in ov_files:
                        try:
                            old_file.unlink()
                            print(f"[Auto-Cleanup Tier 2] Hapus arsip tertua: {old_file}", flush=True)
                        except OSError:
                            pass
                        ov_usage = shutil.disk_usage(ov_target)
                        if (ov_usage.used / ov_usage.total) * 100.0 <= TARGET_DISK_PERCENT:
                            break

            # 3. Alternating Pass (Re-Check #6): Kompresi ATAU Cloud Offload bergantian (0 thread baru)
            if cycle_idx % 2 == 0:
                _u_gb, c_pct = get_cloud_used_pct()
                compress_old_recordings_pass(rec_dir=rec_dir, cloud_used_pct=c_pct, disk_used_pct=pct)
            else:
                cloud_offload_pass(rec_dir=rec_dir, disk_used_pct=pct)
            cycle_idx += 1
        except Exception as exc:
            print(f"[Auto-Cleanup] Error: {exc}", flush=True)
        time.sleep(60)


def _validate_webhook_url(url: str) -> str:
    clean = str(url or "").strip()[:512]
    if not clean:
        return ""
    parsed = urllib.parse.urlparse(clean)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("URL Webhook AI harus diawali http:// atau https://")
    return clean


def load_ai_events(limit: int | None = None) -> list[dict]:
    with _AI_EVENTS_LOCK:
        items: list[dict] = []
        if AI_EVENTS_FILE.exists():
            try:
                raw = json.loads(AI_EVENTS_FILE.read_text(encoding="utf-8"))
                if isinstance(raw, list):
                    items = [x for x in raw if isinstance(x, dict)]
            except Exception:
                items = []
        if limit is not None and limit > 0:
            return items[:limit]
        return items


def clear_ai_events() -> None:
    with _AI_EVENTS_LOCK:
        tmp = AI_EVENTS_FILE.with_suffix(".tmp.json")
        tmp.write_text("[]", encoding="utf-8")
        os.replace(tmp, AI_EVENTS_FILE)


def record_ai_event(payload: dict, send_alerts: bool = True) -> dict:
    """Append an AI SOP compliance/alert event into a bounded ring-buffer (max_event_log from policy)."""
    ap = get_ai_hooks_policy()
    max_log = ap["max_event_log"]
    status = str(payload.get("status") or "info").strip().lower()
    if status not in ("ok", "warning", "violation", "info"):
        status = "info"
    cam = re.sub(r"[^a-zA-Z0-9_-]", "", str(payload.get("camera") or "").strip())[:64]
    zones_map = get_bgn_zones_map()
    cam_zones = get_camera_zone_map()
    zone_code = str(payload.get("zone") or cam_zones.get(cam, "")).strip()[:64]
    zone_label = zones_map.get(zone_code, {}).get("label") or zone_code
    missing_raw = payload.get("missing_ppe")
    if isinstance(missing_raw, list):
        missing_ppe = [str(x).strip()[:40] for x in missing_raw if str(x).strip()][:12]
    elif isinstance(missing_raw, str) and missing_raw.strip():
        missing_ppe = [x.strip()[:40] for x in missing_raw.split(",") if x.strip()][:12]
    else:
        missing_ppe = []
    conf = payload.get("confidence")
    try:
        conf_val = round(max(0.0, min(1.0, float(conf))), 3) if conf is not None and str(conf) != "" else None
    except (TypeError, ValueError):
        conf_val = None

    entry = {
        "id": secrets.token_hex(6),
        "ts": str(payload.get("ts") or datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
        "camera": cam or "unknown",
        "zone": zone_code,
        "zone_label": zone_label,
        "status": status,
        "summary": str(payload.get("summary") or "").strip()[:300],
        "missing_ppe": missing_ppe,
        "confidence": conf_val,
        "source": str(payload.get("source") or "external-ai").strip()[:64],
        "telegram_notified": False,
    }

    if send_alerts and status == "violation":
        s = load_settings()
        if (
            s.get("ai_hooks_enabled")
            and s.get("ai_telegram_alerts")
            and s.get("telegram_bot_token")
            and s.get("telegram_chat_id")
        ):
            ident = get_kitchen_identity()
            ppe_txt = f" | Kurang PPE: {', '.join(missing_ppe)}" if missing_ppe else ""
            zone_txt = f" ({zone_label})" if zone_label else ""
            msg = (
                f"[EARLY WARNING AI SOP — {ident['kitchen_name']}]\n"
                f"Kamera: {entry['camera']}{zone_txt}\n"
                f"Temuan: {entry['summary'] or 'Terdeteksi ketidaksesuaian SOP dapur'}{ppe_txt}\n"
                f"Waktu: {entry['ts']}\n"
                f"Mohon segera tindak lanjut internal sebelum audit BGN."
            )
            ok, _ = send_telegram(msg)
            entry["telegram_notified"] = bool(ok)

    with _AI_EVENTS_LOCK:
        items: list[dict] = []
        if AI_EVENTS_FILE.exists():
            try:
                raw = json.loads(AI_EVENTS_FILE.read_text(encoding="utf-8"))
                if isinstance(raw, list):
                    items = [x for x in raw if isinstance(x, dict)]
            except Exception:
                items = []
        items.insert(0, entry)
        items = items[:max_log]
        tmp = AI_EVENTS_FILE.with_suffix(".tmp.json")
        tmp.write_text(json.dumps(items, indent=2), encoding="utf-8")
        os.replace(tmp, AI_EVENTS_FILE)
    return entry


def get_ai_cameras_catalog() -> list[dict]:
    """Return read-only camera catalog enriched with BGN 10-Zone metadata and HD snapshot URLs."""
    zones_map = get_bgn_zones_map()
    cam_zones = get_camera_zone_map()
    labels = get_camera_label_map()
    cameras: list[dict] = []
    try:
        _, cfg = mtx_request("GET", "/v3/config/paths/list")
        _, live = mtx_request("GET", "/v3/paths/list")
        live_map = {p["name"]: p for p in live.get("items", [])}
        paired = pair_dual_stream_paths(cfg.get("items", []), live_map)
        for c in paired:
            zcode = cam_zones.get(c["name"], "")
            zinfo = zones_map.get(zcode, {})
            cameras.append({
                "name": c["name"],
                "display_name": c["display_name"],
                "ready": bool(c["ready"]),
                "priority": bool(c["priority"]),
                "ai_zone": zcode,
                "ai_zone_label": zinfo.get("label", ""),
                "required_ppe": zinfo.get("required_ppe", []),
                "snapshot_hd_url": f"/api/ai/snapshot/{urllib.parse.quote(c['name'])}",
                "rtsp_local": c["rtsp_local"],
            })
        return cameras
    except Exception:
        pass

    # Fallback to saved nvr_config.json when MediaMTX API is offline (e.g. unit/smoke test)
    for cam in load_suite_config().get("cameras", []) or []:
        if not isinstance(cam, dict):
            continue
        cname = str(cam.get("name") or cam.get("path") or "").strip()
        if not cname or cname.endswith("_sub"):
            continue
        zcode = cam_zones.get(cname, str(cam.get("ai_zone") or "").strip())
        zinfo = zones_map.get(zcode, {})
        cameras.append({
            "name": cname,
            "display_name": labels.get(cname) or cname,
            "ready": False,
            "priority": bool(cam.get("priority", False)),
            "ai_zone": zcode,
            "ai_zone_label": zinfo.get("label", ""),
            "required_ppe": zinfo.get("required_ppe", []),
            "snapshot_hd_url": f"/api/ai/snapshot/{urllib.parse.quote(cname)}",
            "rtsp_local": f"rtsp://127.0.0.1:8554/{cname}",
        })
    return cameras


def capture_hd_ai_snapshot(cam_name: str) -> tuple[Path | None, str]:
    """Capture a high-detail Main-Stream JPEG (policy q:v 2) into RAM-backed SNAP_DIR for AI vision."""
    ap = get_ai_hooks_policy()
    q_val = str(ap["ai_snapshot_jpeg_q"])
    timeout_sec = ap["ai_snapshot_timeout_sec"]
    SNAP_DIR.mkdir(parents=True, exist_ok=True)
    tmp_jpg = SNAP_DIR / f"{cam_name}_ai_hd.tmp.jpg"
    final_jpg = SNAP_DIR / f"{cam_name}_ai_hd.jpg"

    target_url = ""
    try:
        _, cfg = mtx_request("GET", f"/v3/config/paths/get/{urllib.parse.quote(cam_name)}")
        _, live = mtx_request("GET", "/v3/paths/list")
        live_map = {p["name"]: p for p in live.get("items", [])}
        if bool(live_map.get(cam_name, {}).get("ready", False)):
            target_url = f"rtsp://127.0.0.1:8554/{cam_name}"
        else:
            src = str(cfg.get("source") or "")
            cmd_str = str(cfg.get("runOnInit") or cfg.get("runOnDemand") or "")
            if src.startswith("rtsp://"):
                target_url = src
            elif cmd_str:
                m = re.search(r"rtsp://\S+", cmd_str)
                if m:
                    target_url = m.group(0)
    except Exception:
        pass

    if not target_url:
        for cam in load_suite_config().get("cameras", []) or []:
            if isinstance(cam, dict) and str(cam.get("name") or cam.get("path") or "") == cam_name:
                target_url = str(cam.get("main_url") or cam.get("source") or "").strip()
                break

    if target_url:
        cmd = [
            "ffmpeg", "-nostdin", "-hide_banner", "-nostats", "-loglevel", "fatal",
            "-allowed_media_types", "video",
            "-rtsp_transport", "tcp", "-timeout", str(timeout_sec * 1000000),
            "-skip_frame", "nokey", "-i", target_url,
            "-frames:v", "1", "-update", "1", "-q:v", q_val, "-y", str(tmp_jpg),
        ]
        try:
            r = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=timeout_sec + 2)
            if r.returncode == 0 and tmp_jpg.exists() and tmp_jpg.stat().st_size > 500:
                os.replace(tmp_jpg, final_jpg)
                return final_jpg, f"hd_q{q_val}"
        except Exception:
            pass
        try:
            tmp_jpg.unlink(missing_ok=True)
        except Exception:
            pass

    if final_jpg.is_file() and final_jpg.stat().st_size > 500:
        return final_jpg, f"cached_hd_q{q_val}"
    fallback = SNAP_DIR / f"{cam_name}.jpg"
    if fallback.is_file() and fallback.stat().st_size > 500:
        return fallback, "fallback_preview"
    return None, "unavailable"


def dispatch_ai_webhook(
    webhook_url: str,
    payload: dict,
    api_key: str = "",
    timeout_sec: int | None = None,
) -> tuple[bool, int, str]:
    """Send lightweight JSON metadata webhook to external AI worker (n8n / Cloud VLM / OpenVINO box)."""
    try:
        clean_url = _validate_webhook_url(webhook_url)
    except ValueError as exc:
        return False, 0, str(exc)
    if not clean_url:
        return False, 0, "URL Webhook AI belum diisi"
    ap = get_ai_hooks_policy()
    t_sec = timeout_sec if timeout_sec is not None else ap["webhook_timeout_sec"]
    data = json.dumps(payload).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "BGN-NVR-AI-Hook/1.0",
    }
    if api_key:
        headers["X-AI-Key"] = api_key
    req = urllib.request.Request(clean_url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=t_sec) as resp:
            return 200 <= resp.status < 300, resp.status, f"HTTP {resp.status}"
    except urllib.error.HTTPError as e:
        return False, e.code, f"HTTP {e.code}"
    except Exception as exc:
        return False, 0, str(exc)


def maybe_dispatch_periodic_ai_hook(now_ts: float | None = None, now_hhmm: str | None = None) -> dict | None:
    """Piggyback periodic AI SOP trigger (0 extra threads; instant no-op when ai_hooks_enabled is False)."""
    global _AI_DISPATCH_LAST_TS
    s = load_settings()
    if not s.get("ai_hooks_enabled"):
        return None
    webhook_url = str(s.get("ai_webhook_url") or "").strip()
    if not webhook_url:
        return None
    hhmm = now_hhmm or datetime.now().strftime("%H:%M")
    if not is_within_schedule(hhmm, s.get("ai_schedule_start", "04:00"), s.get("ai_schedule_end", "13:00")):
        return None
    ts = now_ts if now_ts is not None else time.time()
    interval_sec = max(60, int(s.get("ai_interval_min", 10)) * 60)
    with _AI_DISPATCH_LOCK:
        if _AI_DISPATCH_LAST_TS > 0 and (ts - _AI_DISPATCH_LAST_TS) < interval_sec:
            return None
        _AI_DISPATCH_LAST_TS = ts

    ident = get_kitchen_identity()
    cams = get_ai_cameras_catalog()
    payload = {
        "event": "periodic_sop_check",
        "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "sppg_id": ident["sppg_id"],
        "kitchen_name": ident["kitchen_name"],
        "schedule": {
            "start": s.get("ai_schedule_start"),
            "end": s.get("ai_schedule_end"),
            "interval_min": s.get("ai_interval_min"),
        },
        "cameras": cams,
    }
    ok, code, msg = dispatch_ai_webhook(webhook_url, payload, api_key=s.get("ai_api_key", ""))
    return {"ok": ok, "status_code": code, "message": msg, "camera_count": len(cams)}


def _normalize_mac(raw: str | None) -> str:
    txt = str(raw or "").strip().lower().replace("-", ":")
    if not re.match(r"^[0-9a-f]{2}(:[0-9a-f]{2}){5}$", txt):
        return ""
    if txt in ("00:00:00:00:00:00", "ff:ff:ff:ff:ff:ff"):
        return ""
    if int(txt[:2], 16) & 1:
        return ""
    return txt


def _replace_ip_in_rtsp_text(text: str, old_ip: str, new_ip: str) -> str:
    if not text or not old_ip or not new_ip or old_ip == new_ip:
        return text
    return re.sub(rf"(?<![0-9.]){re.escape(old_ip)}(?![0-9.])", new_ip, text)


def _extract_ip_and_port_from_url(url: str) -> tuple[str, int]:
    m = re.search(r"rtsp://(?:[^@/]+@)?(\d+\.\d+\.\d+\.\d+)(?::(\d+))?", str(url or ""))
    if not m:
        return "", 554
    return m.group(1), int(m.group(2) or 554)


def _detect_local_subnet_prefix(fallback_ip: str = "") -> str:
    if platform.system() == "Linux":
        try:
            r = subprocess.run(["ip", "-4", "route", "show", "default"], capture_output=True, text=True, timeout=3)
            m = re.search(r"src\s+(\d+\.\d+\.\d+)\.\d+", r.stdout)
            if m:
                return m.group(1)
            m_gw = re.search(r"via\s+(\d+\.\d+\.\d+)\.\d+", r.stdout)
            if m_gw:
                return m_gw.group(1)
        except Exception:
            pass
    if fallback_ip and re.match(r"^\d+\.\d+\.\d+\.\d+$", fallback_ip):
        return ".".join(fallback_ip.split(".")[:3])
    return "192.168.1"


def read_arp_mac_to_ip() -> dict[str, str]:
    """Read OS ARP/neighbor cache into {normalized_mac: ipv4}, preferring reachable/active entries."""
    out: dict[str, str] = {}
    if platform.system() == "Linux":
        try:
            r = subprocess.run(["ip", "-4", "neigh", "show"], capture_output=True, text=True, timeout=4)
            # First pass: STALE/DELAY/PROBE; second pass: REACHABLE overwrites
            for prefer in (False, True):
                for line in r.stdout.splitlines():
                    low = line.lower()
                    if "failed" in low or "incomplete" in low:
                        continue
                    is_reach = "reachable" in low
                    if is_reach != prefer:
                        continue
                    m = re.match(r"^(\d+\.\d+\.\d+\.\d+)\s+.*lladdr\s+([0-9a-fA-F:]{17})", line)
                    if m:
                        mac = _normalize_mac(m.group(2))
                        if mac:
                            out[mac] = m.group(1)
        except Exception:
            pass
        arp_proc = Path("/proc/net/arp")
        if arp_proc.is_file():
            try:
                for line in arp_proc.read_text(encoding="utf-8", errors="ignore").splitlines()[1:]:
                    parts = line.split()
                    if len(parts) >= 4 and parts[2] != "0x0":
                        mac = _normalize_mac(parts[3])
                        if mac and mac not in out:
                            out[mac] = parts[0]
            except Exception:
                pass
    else:
        try:
            r = subprocess.run(["arp", "-a"], capture_output=True, text=True, timeout=5)
            for line in r.stdout.splitlines():
                m = re.search(r"(\d+\.\d+\.\d+\.\d+)\s+([0-9a-fA-F-]{17}|[0-9a-fA-F:]{17})", line)
                if m:
                    mac = _normalize_mac(m.group(2))
                    if mac:
                        out[mac] = m.group(1)
        except Exception:
            pass
    return out


def _tcp_port_open(ip: str, port: int = 554, timeout_sec: float = 0.45) -> bool:
    try:
        with socket.create_connection((ip, int(port)), timeout=timeout_sec):
            return True
    except Exception:
        return False


def sweep_subnet_arp_for_cameras(subnet_prefix: str, timeout_sec: float = 0.35, max_workers: int = 48) -> None:
    """Populate kernel ARP neighbor table with one fast parallel sweep on RTSP/ONVIF ports (554, 8899)."""
    if not re.match(r"^\d+\.\d+\.\d+$", subnet_prefix):
        return
    ips = [f"{subnet_prefix}.{i}" for i in range(1, 255)]

    def _touch(ip: str):
        for p in (554, 8899):
            try:
                with socket.create_connection((ip, p), timeout=timeout_sec):
                    return
            except Exception:
                pass

    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        list(ex.map(_touch, ips))


def load_reconcile_events(limit: int | None = None) -> list[dict]:
    with _RECONCILE_LOCK:
        items: list[dict] = []
        if RECONCILE_LOG_FILE.exists():
            try:
                raw = json.loads(RECONCILE_LOG_FILE.read_text(encoding="utf-8"))
                if isinstance(raw, list):
                    items = [x for x in raw if isinstance(x, dict)]
            except Exception:
                items = []
        if limit is not None and limit > 0:
            return items[:limit]
        return items


def record_reconcile_event(entry: dict) -> dict:
    max_log = get_network_resilience_policy()["reconcile_max_log"]
    with _RECONCILE_LOCK:
        items: list[dict] = []
        if RECONCILE_LOG_FILE.exists():
            try:
                raw = json.loads(RECONCILE_LOG_FILE.read_text(encoding="utf-8"))
                if isinstance(raw, list):
                    items = [x for x in raw if isinstance(x, dict)]
            except Exception:
                items = []
        items.insert(0, entry)
        items = items[:max_log]
        tmp = RECONCILE_LOG_FILE.with_suffix(".tmp.json")
        tmp.write_text(json.dumps(items, indent=2), encoding="utf-8")
        os.replace(tmp, RECONCILE_LOG_FILE)
    return entry


def update_mediamtx_yml_camera_ip(cam_name: str, old_ip: str, new_ip: str, yml_path: Path | None = None) -> bool:
    """Targeted IP update in mediamtx.yml ONLY inside `<cam>` and `<cam>_sub` blocks (preserves FFmpeg, Native RTSP & record: no)."""
    target_yml = yml_path or MEDIAMTX_YML
    if not target_yml.exists() or not old_ip or not new_ip or old_ip == new_ip:
        return False
    text = target_yml.read_text(encoding="utf-8")
    changed = False
    for path_key in (cam_name, f"{cam_name}_sub"):
        pat = re.compile(rf"(?m)^  {re.escape(path_key)}:\n(?:    .*\n)*")

        def _repl(match: re.Match) -> str:
            nonlocal changed
            orig = match.group(0)
            upd = _replace_ip_in_rtsp_text(orig, old_ip, new_ip)
            if upd != orig:
                changed = True
            return upd

        text = pat.sub(_repl, text)
    if changed:
        tmp = target_yml.with_suffix(target_yml.suffix + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, target_yml)
    return changed


def patch_mediamtx_live_camera_ip(
    cam_name: str,
    old_ip: str,
    new_ip: str,
    cfg_by_name: dict[str, dict],
    mtx_requester=None,
) -> bool:
    """Hot-patch live MediaMTX paths (`<cam>` and `<cam>_sub`) without restarting MediaMTX or dropping other cameras."""
    req_fn = mtx_requester or mtx_request
    patched_any = False
    for path_key in (cam_name, f"{cam_name}_sub"):
        item = cfg_by_name.get(path_key)
        if not isinstance(item, dict):
            continue
        patch: dict = {}
        for field in ("source", "runOnInit", "runOnDemand"):
            val = item.get(field)
            if isinstance(val, str) and old_ip in val:
                upd = _replace_ip_in_rtsp_text(val, old_ip, new_ip)
                if upd != val:
                    patch[field] = upd
        if patch:
            try:
                req_fn("PATCH", f"/v3/config/paths/patch/{urllib.parse.quote(path_key)}", patch)
                patched_any = True
            except Exception:
                pass
    return patched_any


def _resolve_mac_for_ip(ip: str, port: int = 554, arp_reader=None, port_checker=None) -> str:
    """Resolve MAC address for a given LAN IP via ARP cache, probing TCP once if not yet cached."""
    if not ip:
        return ""
    read_fn = arp_reader or read_arp_mac_to_ip
    probe_fn = port_checker or (lambda target_ip, target_port: _tcp_port_open(target_ip, target_port, timeout_sec=0.5))
    try:
        arp_map = read_fn()
        for m, a_ip in arp_map.items():
            if a_ip == ip:
                return _normalize_mac(m)
        probe_fn(ip, port)
        arp_map = read_fn()
        for m, a_ip in arp_map.items():
            if a_ip == ip:
                return _normalize_mac(m)
    except Exception:
        pass
    return ""


def _upsert_camera_in_suite_config(
    name: str,
    source: str,
    mac: str = "",
    arp_reader=None,
    port_checker=None,
) -> dict:
    """Persist camera IP, RTSP URL, and resolved MAC into nvr_config.json atomically for Self-Healing MAC->IP."""
    ip, rtsp_port = _extract_ip_and_port_from_url(source)
    norm_mac = _normalize_mac(mac)
    if not norm_mac and ip:
        norm_mac = _resolve_mac_for_ip(ip, rtsp_port, arp_reader=arp_reader, port_checker=port_checker)

    cfg = load_suite_config()
    if not isinstance(cfg, dict):
        cfg = {}
    cams = cfg.get("cameras")
    if not isinstance(cams, list):
        cams = []
        cfg["cameras"] = cams

    existing = None
    for c in cams:
        if isinstance(c, dict) and str(c.get("name") or c.get("path") or "").strip() == name:
            existing = c
            break

    if existing is not None:
        if ip:
            existing["ip"] = ip
        if norm_mac:
            existing["mac"] = norm_mac
        existing["main_rtsp"] = source
        existing["main_url"] = source
        entry = existing
    else:
        entry = {
            "name": name,
            "display_name": name,
            "ip": ip,
            "mac": norm_mac,
            "main_rtsp": source,
            "main_url": source,
        }
        cams.append(entry)

    if CONFIG_FILE.parent.exists():
        tmp_cfg = CONFIG_FILE.with_suffix(".tmp.json")
        tmp_cfg.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        os.replace(tmp_cfg, CONFIG_FILE)
    return entry


def _upsert_nvr_unit_in_suite_config(
    name: str,
    ip: str,
    mac: str = "",
    ports: list[int] | None = None,
    arp_reader=None,
    port_checker=None,
) -> dict:
    """Persist dedicated NVR unit (e.g. Xihancam/XMEye) IP, MAC, and management ports into nvr_config.json atomically."""
    clean_ports = [int(p) for p in (ports or [34567, 80]) if isinstance(p, (int, str)) and str(p).isdigit()]
    if not clean_ports:
        clean_ports = [34567, 80]
    norm_mac = _normalize_mac(mac)
    if not norm_mac and ip:
        norm_mac = _resolve_mac_for_ip(ip, clean_ports[0], arp_reader=arp_reader, port_checker=port_checker)

    cfg = load_suite_config()
    if not isinstance(cfg, dict):
        cfg = {}
    units = cfg.get("nvr_units")
    if not isinstance(units, list):
        units = []
        cfg["nvr_units"] = units

    existing = None
    for u in units:
        if isinstance(u, dict) and str(u.get("name") or "").strip() == name:
            existing = u
            break

    if existing is not None:
        if ip:
            existing["ip"] = ip
        if norm_mac:
            existing["mac"] = norm_mac
        existing["ports"] = clean_ports
        entry = existing
    else:
        entry = {
            "name": name,
            "display_name": name,
            "ip": ip,
            "mac": norm_mac,
            "ports": clean_ports,
        }
        units.append(entry)

    if CONFIG_FILE.parent.exists():
        tmp_cfg = CONFIG_FILE.with_suffix(".tmp.json")
        tmp_cfg.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        os.replace(tmp_cfg, CONFIG_FILE)
    return entry


def reconcile_camera_ips_by_mac(
    force: bool = False,
    offline_names: set[str] | None = None,
    arp_reader=None,
    arp_sweeper=None,
    port_checker=None,
    mtx_requester=None,
    now_ts: float | None = None,
) -> dict:
    """Self-Healing Layer 3: automatically recover camera RTSP IPs after DHCP/power-outage shuffles using MAC addresses.

    Handles both simple IP changes AND cyclic IP swaps (e.g., cam_01 taking cam_03's old IP) in a single atomic pass!
    """
    pol = get_network_resilience_policy()
    s = load_settings()
    if not force and not s.get("reconcile_enabled", pol["reconcile_enabled"]):
        return {"ok": True, "enabled": False, "checked": 0, "updated_count": 0, "updated": []}

    cfg = load_suite_config()
    cams = cfg.get("cameras") or []
    mac_cams: list[dict] = []
    for c in cams:
        if not isinstance(c, dict):
            continue
        cname = str(c.get("name") or c.get("path") or "").strip()
        mac = _normalize_mac(c.get("mac"))
        if not cname or not mac:
            continue
        old_ip = str(c.get("ip") or "").strip()
        url_ip, rtsp_port = _extract_ip_and_port_from_url(
            str(c.get("main_rtsp") or c.get("main_url") or c.get("source") or "")
        )
        if not old_ip:
            old_ip = url_ip
        if not old_ip:
            continue
        mac_cams.append({"cam": c, "name": cname, "mac": mac, "old_ip": old_ip, "rtsp_port": rtsp_port})

    mac_nvrs: list[dict] = []
    for u in (cfg.get("nvr_units") or []):
        if not isinstance(u, dict):
            continue
        uname = str(u.get("name") or "").strip()
        umac = _normalize_mac(u.get("mac"))
        uip = str(u.get("ip") or "").strip()
        if not uname or not umac or not uip:
            continue
        uports = [int(p) for p in (u.get("ports") or [34567, 80]) if isinstance(p, (int, str)) and str(p).isdigit()]
        mac_nvrs.append({"unit": u, "name": uname, "mac": umac, "old_ip": uip, "ports": uports or [34567, 80]})

    if not mac_cams and not mac_nvrs:
        return {"ok": True, "enabled": True, "checked": 0, "updated_count": 0, "updated": [], "note": "Belum ada MAC kamera atau unit NVR tercatat di nvr_config.json"}

    ts = now_ts if now_ts is not None else time.time()
    cooldown = pol["reconcile_cooldown_sec"]

    if not force:
        if not offline_names:
            return {"ok": True, "enabled": True, "checked": 0, "updated_count": 0, "updated": []}
        # At least one due offline camera must be outside cooldown before running a network reconcile pass
        due_ready = [
            mc for mc in mac_cams
            if mc["name"] in offline_names and (ts - _RECONCILE_LAST_BY_CAM.get(mc["name"], 0.0)) >= cooldown
        ]
        if not due_ready:
            return {"ok": True, "enabled": True, "checked": 0, "updated_count": 0, "updated": []}

    req_fn = mtx_requester or mtx_request
    cfg_by_name: dict[str, dict] = {}
    try:
        _, mtx_cfg = req_fn("GET", "/v3/config/paths/list")
        cfg_by_name = {p["name"]: p for p in (mtx_cfg.get("items") or []) if isinstance(p, dict) and p.get("name")}
    except Exception:
        cfg_by_name = {}

    read_fn = arp_reader or read_arp_mac_to_ip
    sweep_fn = arp_sweeper or (
        lambda prefix: sweep_subnet_arp_for_cameras(
            prefix,
            timeout_sec=pol["reconcile_probe_timeout_sec"],
            max_workers=pol["reconcile_max_workers"],
        )
    )
    probe_fn = port_checker or (lambda ip, port: _tcp_port_open(ip, port, timeout_sec=0.5))

    arp_map = read_fn()
    # Run ONE subnet sweep if any tracked camera/NVR MAC is missing or still points to its offline old IP
    need_sweep = False
    for mc in mac_cams:
        mapped_ip = arp_map.get(mc["mac"])
        if not mapped_ip or (offline_names and mc["name"] in offline_names and mapped_ip == mc["old_ip"]):
            need_sweep = True
            break
    if not need_sweep:
        for mn in mac_nvrs:
            if not arp_map.get(mn["mac"]):
                need_sweep = True
                break
    if need_sweep:
        seed_ip = mac_cams[0]["old_ip"] if mac_cams else mac_nvrs[0]["old_ip"]
        prefix = _detect_local_subnet_prefix(seed_ip)
        try:
            sweep_fn(prefix)
            arp_map = read_fn()
        except Exception:
            pass

    # Build inverse ip -> mac map to guard against duplicate-IP anomalies
    ip_to_mac: dict[str, str] = {}
    for m_k, ip_v in arp_map.items():
        ip_to_mac[ip_v] = m_k

    updated: list[dict] = []
    cfg_dirty = False
    for mc in mac_cams:
        cname = mc["name"]
        mac = mc["mac"]
        old_ip = mc["old_ip"]
        rtsp_port = mc["rtsp_port"]
        _RECONCILE_LAST_BY_CAM[cname] = ts

        new_ip = arp_map.get(mac, "")
        if not new_ip or new_ip == old_ip:
            continue
        if ip_to_mac.get(new_ip) not in (None, mac):
            continue
        if not probe_fn(new_ip, rtsp_port):
            continue

        # 1. Update in-memory nvr_config.json camera entry
        cam_obj = mc["cam"]
        cam_obj["ip"] = new_ip
        for ukey in ("main_rtsp", "sub_rtsp", "main_url", "sub_url", "source"):
            if isinstance(cam_obj.get(ukey), str) and old_ip in cam_obj[ukey]:
                cam_obj[ukey] = _replace_ip_in_rtsp_text(cam_obj[ukey], old_ip, new_ip)
        cfg_dirty = True

        # 2. Update mediamtx.yml (both <cam> and <cam>_sub)
        yml_ok = update_mediamtx_yml_camera_ip(cname, old_ip, new_ip)

        # 3. Hot-patch MediaMTX API live
        mtx_ok = patch_mediamtx_live_camera_ip(cname, old_ip, new_ip, cfg_by_name, mtx_requester=req_fn)

        evt = {
            "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "camera": cname,
            "display_name": str(cam_obj.get("display_name") or cname),
            "mac": mac,
            "old_ip": old_ip,
            "new_ip": new_ip,
            "yml_updated": yml_ok,
            "mediamtx_patched": mtx_ok,
            "trigger": "manual" if force else "auto_watchdog",
        }
        record_reconcile_event(evt)
        updated.append(evt)

    # Piggyback dedicated NVR unit MAC->IP tracking on the same ARP pass (0 new threads)
    for mn in mac_nvrs:
        uname = mn["name"]
        umac = mn["mac"]
        old_ip = mn["old_ip"]
        new_ip = arp_map.get(umac, "")
        if not new_ip or new_ip == old_ip:
            continue
        if ip_to_mac.get(new_ip) not in (None, umac):
            continue
        if not any(probe_fn(new_ip, p) for p in mn["ports"]):
            continue

        mn["unit"]["ip"] = new_ip
        cfg_dirty = True
        evt = {
            "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "device_type": "nvr_unit",
            "camera": uname,
            "display_name": str(mn["unit"].get("display_name") or uname),
            "mac": umac,
            "old_ip": old_ip,
            "new_ip": new_ip,
            "yml_updated": False,
            "mediamtx_patched": False,
            "trigger": "manual" if force else "auto_watchdog",
        }
        record_reconcile_event(evt)
        updated.append(evt)

    if cfg_dirty and CONFIG_FILE.parent.exists():
        tmp_cfg = CONFIG_FILE.with_suffix(".tmp.json")
        tmp_cfg.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        os.replace(tmp_cfg, CONFIG_FILE)

    if updated and s.get("telegram_enabled") and s.get("telegram_bot_token") and s.get("telegram_chat_id"):
        ident = get_kitchen_identity()
        lines = [f"[NVR SPPG — {ident['kitchen_name']}] Self-Healing MAC→IP memulihkan {len(updated)} kamera pasca-perubahan DHCP:"]
        for u in updated:
            lines.append(f"• {u['display_name']} ({u['camera']} / {u['mac']}): {u['old_ip']} → {u['new_ip']}")
        send_telegram("\n".join(lines))

    return {
        "ok": True,
        "enabled": True,
        "checked": len(mac_cams) + len(mac_nvrs),
        "nvr_units_checked": len(mac_nvrs),
        "updated_count": len(updated),
        "updated": updated,
    }


def camera_watchdog_worker():
    """Pantau status kamera: notifikasi Telegram, Self-Healing MAC→IP Reconciler, & opt-in AI Hook (0 thread baru)."""
    offline_since: dict[str, float] = {}
    alerted: set[str] = set()
    while True:
        try:
            s = load_settings()
            np = get_network_resilience_policy()
            tg_ready = bool(s.get("telegram_enabled") and s.get("telegram_bot_token") and s.get("telegram_chat_id"))
            rec_enabled = bool(s.get("reconcile_enabled", np["reconcile_enabled"]))
            if tg_ready or rec_enabled:
                threshold = max(15, int(s.get("offline_threshold_sec", 60)))
                rec_offline_sec = np["reconcile_offline_sec"]
                _, cfg = mtx_request("GET", "/v3/config/paths/list")
                _, live = mtx_request("GET", "/v3/paths/list")
                live_map = {p["name"]: p for p in live.get("items", [])}
                now = time.time()
                active_names = set()
                due_reconcile: set[str] = set()
                for c in cfg.get("items", []):
                    name = c["name"]
                    if name == "all_others" or name.endswith("_sub"):
                        continue
                    active_names.add(name)
                    ready = bool(live_map.get(name, {}).get("ready", False))
                    if ready:
                        offline_since.pop(name, None)
                        if tg_ready and name in alerted:
                            alerted.discard(name)
                            ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                            send_telegram(f"[NVR SPPG] Kamera '{name}' kembali ONLINE ({ts})")
                    else:
                        if name not in offline_since:
                            offline_since[name] = now
                        offline_dur = now - offline_since[name]
                        if rec_enabled and offline_dur >= rec_offline_sec:
                            due_reconcile.add(name)
                        if tg_ready and name not in alerted and offline_dur >= threshold:
                            alerted.add(name)
                            ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                            send_telegram(f"[NVR SPPG] PERINGATAN: Kamera '{name}' OFFLINE > {threshold} detik ({ts})")
                for stale in list(offline_since.keys()):
                    if stale not in active_names:
                        offline_since.pop(stale, None)
                        alerted.discard(stale)
                if rec_enabled and due_reconcile:
                    reconcile_camera_ips_by_mac(force=False, offline_names=due_reconcile, now_ts=now)
            # Piggyback opt-in periodic AI SOP hook (0 extra threads; instant no-op when OFF)
            maybe_dispatch_periodic_ai_hook()
        except Exception:
            pass
        time.sleep(15)


class NVRHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _get_cookies(self) -> SimpleCookie:
        c = SimpleCookie()
        cookie_hdr = self.headers.get("Cookie", "")
        if cookie_hdr:
            try:
                c.load(cookie_hdr)
            except Exception:
                pass
        return c

    def _has_proxy_headers(self) -> bool:
        # Reverse proxies / Cloudflare Tunnel always attach forwarding headers — NEVER auto-login remote traffic!
        for hdr in ("X-Forwarded-For", "CF-Connecting-IP", "X-Real-IP", "Forwarded"):
            if self.headers.get(hdr):
                return True
        return False

    def _normalized_client_ip(self) -> str:
        raw = (self.client_address[0] or "").strip()
        clean = raw[7:] if raw.startswith("::ffff:") else raw
        try:
            return str(ipaddress.ip_address(clean))
        except ValueError:
            return clean

    def is_localhost_direct(self) -> bool:
        if self._has_proxy_headers():
            return False
        client_ip = (self.client_address[0] or "").strip()
        return client_ip in ("127.0.0.1", "::1", "::ffff:127.0.0.1")

    def is_localhost_kiosk_client(self) -> bool:
        if self._has_proxy_headers():
            return False
        s = load_settings()
        if not s.get("kiosk_autologin_localhost", True):
            return False
        allowed = self.is_localhost_direct()
        if not allowed:
            trusted = set(sanitize_trusted_ips(s.get("kiosk_trusted_ips", [])))
            allowed = self._normalized_client_ip() in trusted
        if not allowed:
            return False
        c = self._get_cookies()
        klogout = c.get("nvr_kiosk_logout")
        if klogout and klogout.value == "1":
            return False
        return True

    def is_authenticated(self) -> bool:
        return bool(self.get_auth_context().get("authenticated"))

    def _effective_ratelimit_ip(self) -> str:
        """Resolve real client IP behind local cloudflared loopback for login rate-limiting (never used for Kiosk trust)."""
        raw_ip = self._normalized_client_ip()
        if raw_ip in ("127.0.0.1", "::1"):
            for hdr in ("CF-Connecting-IP", "X-Real-IP", "X-Forwarded-For"):
                hval = str(self.headers.get(hdr) or "").split(",")[0].strip()
                if hval:
                    try:
                        return str(ipaddress.ip_address(hval))
                    except ValueError:
                        continue
        return raw_ip

    def _cookie_security_flags(self) -> str:
        proto = str(self.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
        if proto == "https":
            return "HttpOnly; SameSite=Lax; Secure"
        return "HttpOnly; SameSite=Lax"

    def _access_channel_and_ip(self) -> tuple[str, str]:
        raw_ip = self._normalized_client_ip()
        # Only genuine loopback peers (cloudflared / local reverse proxy) may claim proxy-forwarded channels.
        if raw_ip in ("127.0.0.1", "::1") and self._has_proxy_headers():
            channel = "CLOUDFLARE_WAN" if self.headers.get("CF-Connecting-IP") else "PROXY_WAN"
            return channel, self._effective_ratelimit_ip()
        if self.is_localhost_direct():
            return "KIOSK_LOCAL", "127.0.0.1"
        return "LAN", raw_ip

    def _audit_event(
        self,
        ctx: dict | None,
        action: str,
        target: str = "",
        result: str = "ALLOW",
        detail: str = "",
        dedup_sec: int = 0,
    ) -> None:
        channel, cip = self._access_channel_and_ip()
        dev = _summarize_user_agent(str(self.headers.get("User-Agent") or ""))
        record_access_audit(
            ctx=ctx,
            action=action,
            target=target,
            result=result,
            client_ip=cip,
            channel=channel,
            device=dev,
            detail=detail,
            dedup_sec=dedup_sec,
        )

    def _check_csrf_protection(self) -> bool:
        """OWASP Fetch-Metadata + Origin + Form-POST Custom Header CSRF defense."""
        sfs = str(self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if sfs == "cross-site":
            self._audit_event(self.get_auth_context(), "CSRF_BLOCKED", target=self.path, result="DENY", detail="Sec-Fetch-Site=cross-site")
            self.send_json({"ok": False, "error": "Permintaan lintas-situs ditolak (CSRF protection)"}, HTTPStatus.FORBIDDEN)
            return False
        origin = str(self.headers.get("Origin") or "").strip()
        if origin and origin != "null":
            try:
                orig_host = (urllib.parse.urlparse(origin).netloc or "").strip().lower()
            except Exception:
                orig_host = ""
            expected_hosts = {
                str(self.headers.get("Host") or "").strip().lower(),
                str(self.headers.get("X-Forwarded-Host") or "").split(",")[0].strip().lower(),
            }
            expected_hosts.discard("")
            if orig_host and expected_hosts and orig_host not in expected_hosts:
                self._audit_event(self.get_auth_context(), "CSRF_BLOCKED", target=self.path, result="DENY", detail=f"Origin={orig_host}")
                self.send_json({"ok": False, "error": "Origin tidak cocok (CSRF protection)"}, HTTPStatus.FORBIDDEN)
                return False
        ctype = str(self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype in ("application/x-www-form-urlencoded", "multipart/form-data", "text/plain"):
            if not str(self.headers.get("X-Requested-With") or "").strip():
                self._audit_event(self.get_auth_context(), "CSRF_BLOCKED", target=self.path, result="DENY", detail="Missing X-Requested-With")
                self.send_json({"ok": False, "error": "Header X-Requested-With wajib untuk form request"}, HTTPStatus.FORBIDDEN)
                return False
        return True

    def get_auth_context(self) -> dict:
        """Resolve authoritative 3-tier RBAC context for session cookie or Kiosk auto-login."""
        if hasattr(self, "_cached_auth_ctx") and self._cached_auth_ctx is not None:
            return self._cached_auth_ctx

        pol = get_rbac_policy()
        st = load_settings()
        c = self._get_cookies()
        tok_morsel = c.get("nvr_session")
        tok_val = tok_morsel.value if tok_morsel else None
        sess = get_session_data(tok_val) if tok_val else None

        if sess is not None:
            store = load_users_store()
            uname = sess["user"]
            urec = store["users"].get(uname)
            role = urec["role"] if urec else sess["role"]
            rmeta = pol["roles"].get(role) or pol["roles"]["admin_kantor"]
            perms = resolve_role_effective_permissions(
                role,
                urec.get("permissions") if urec else None,
                settings=st,
                role_defaults=store.get("role_defaults"),
                rbac_pol=pol,
            )
            cams = (urec.get("allowed_cameras") if urec else None) or ["*"]
            ctx = {
                "authenticated": True,
                "user": uname,
                "display_name": (urec.get("display_name") if urec else None) or uname,
                "role": role,
                "role_label": rmeta["label"],
                "tier": rmeta["tier"],
                "level": rmeta["level"],
                "permissions": perms,
                "allowed_cameras": cams,
                "is_kiosk": False,
                "elevated_kiosk": bool(sess.get("elevated_kiosk", False)),
                "can_elevate": self.is_localhost_kiosk_client(),
                "token": tok_val,
            }
            self._cached_auth_ctx = ctx
            return ctx

        if self.is_localhost_kiosk_client():
            krole = str(st.get("kiosk_default_role") or pol["kiosk_default_role"]).strip().lower()
            if krole not in pol["roles"]:
                krole = "kiosk"
            rmeta = pol["roles"][krole]
            store = load_users_store()
            perms = resolve_role_effective_permissions(
                krole,
                None,
                settings=st,
                role_defaults=store.get("role_defaults"),
                rbac_pol=pol,
            )
            cams = (store.get("role_defaults", {}).get(krole, {}).get("allowed_cameras")) or ["*"]
            ctx = {
                "authenticated": True,
                "user": "kiosk",
                "display_name": rmeta["label"],
                "role": krole,
                "role_label": rmeta["label"],
                "tier": rmeta["tier"],
                "level": rmeta["level"],
                "permissions": perms,
                "allowed_cameras": cams,
                "is_kiosk": True,
                "elevated_kiosk": False,
                "can_elevate": True,
                "token": None,
            }
            self._cached_auth_ctx = ctx
            return ctx

        unauth = {
            "authenticated": False,
            "user": None,
            "display_name": None,
            "role": None,
            "role_label": None,
            "tier": 0,
            "level": 0,
            "permissions": [],
            "allowed_cameras": [],
            "is_kiosk": False,
            "elevated_kiosk": False,
            "can_elevate": False,
            "token": None,
        }
        self._cached_auth_ctx = unauth
        return unauth

    def _require_perm(self, ctx: dict, perm: str) -> bool:
        if perm in (ctx.get("permissions") or []):
            return True
        self._audit_event(ctx, "ACCESS_DENIED", target=self.path.split("?", 1)[0], result="DENY", detail=f"Butuh izin {perm}")
        self.send_json(
            {"ok": False, "error": f"Akses ditolak untuk role '{ctx.get('role_label') or ctx.get('role')}' (butuh izin: {perm})"},
            HTTPStatus.FORBIDDEN,
        )
        return False

    def _require_camera_access(self, ctx: dict, cam_name: str) -> bool:
        if is_camera_allowed(ctx, cam_name):
            return True
        self._audit_event(ctx, "CAMERA_ACCESS_DENIED", target=cam_name, result="DENY", detail="Kamera di luar izin role/akun")
        self.send_json(
            {"ok": False, "error": f"Akses kamera '{cam_name}' tidak diizinkan untuk akun Anda"},
            HTTPStatus.FORBIDDEN,
        )
        return False

    def _is_ai_key_valid(self, query_params: dict | None = None) -> bool:
        s = load_settings()
        if not s.get("ai_hooks_enabled"):
            return False
        stored_key = str(s.get("ai_api_key") or "").strip()
        if not stored_key:
            return False
        provided = str(self.headers.get("X-AI-Key") or "").strip()
        if not provided:
            auth_hdr = str(self.headers.get("Authorization") or "").strip()
            if auth_hdr.lower().startswith("bearer "):
                provided = auth_hdr[7:].strip()
        if not provided and query_params:
            vals = query_params.get("api_key")
            if vals:
                provided = str(vals[0]).strip()
        if not provided:
            return False
        return secrets.compare_digest(provided, stored_key)

    def is_ai_authorized(self, query_params: dict | None = None) -> bool:
        """Allow authenticated user with ai_events:view/cameras:manage OR valid read-only X-AI-Key when AI hooks enabled."""
        if self._is_ai_key_valid(query_params):
            return True
        ctx = self.get_auth_context()
        if not ctx.get("authenticated"):
            return False
        perms = set(ctx.get("permissions") or [])
        return bool(perms & {"ai_events:view", "cameras:manage", "settings:manage"})

    def version_string(self):
        return "BGN-NVR"

    def send_error(self, code, message=None, explain=None):
        status_int = int(code)
        msg_txt = html_mod.escape(str(message or HTTPStatus(status_int).phrase))
        body = (
            "<!DOCTYPE html><html lang='id'><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'>"
            f"<title>{status_int} — BGN NVR</title>"
            "<style>body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;"
            "background:#0b1120;color:#f1f5f9;font-family:system-ui,-apple-system,sans-serif;padding:20px}"
            ".card{background:#162033;border:1px solid #26334d;border-radius:16px;padding:28px 32px;max-width:420px;text-align:center}"
            "h1{margin:0 0 8px;font-size:2rem;color:#38bdf8}p{margin:0 0 18px;color:#94a3b8;font-size:.95rem}"
            "a{display:inline-block;padding:9px 18px;border-radius:10px;background:#38bdf8;color:#082f49;text-decoration:none;font-weight:700}</style>"
            f"</head><body><div class='card'><h1>{status_int}</h1><p>{msg_txt}</p>"
            "<a href='/'>Kembali ke Dashboard</a></div></body></html>"
        ).encode("utf-8")
        try:
            self.send_response(status_int)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def send_json(self, data, status=HTTPStatus.OK, extra_headers=None):
        raw = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        if extra_headers:
            items = extra_headers.items() if isinstance(extra_headers, dict) else extra_headers
            for k, v in items:
                self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path in ("/favicon.ico", "/favicon.svg"):
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "image/svg+xml")
            self.send_header("Cache-Control", "public, max-age=86400")
            self.send_header("Content-Length", str(len(_FAVICON_SVG)))
            self.end_headers()
            if self.command != "HEAD":
                try:
                    self.wfile.write(_FAVICON_SVG)
                except (BrokenPipeError, ConnectionResetError):
                    pass
            return

        if path == "/" or path == "/index.html":
            ident = get_kitchen_identity()
            kname = html_mod.escape(str(ident.get("kitchen_name") or "BGN Local NVR"))
            html_str = (BASE_DIR / "index.html").read_text(encoding="utf-8")
            html_str = html_str.replace(
                "<title>BGN Local NVR Dashboard</title>",
                f"<title>{kname} — NVR</title>",
            )
            html_str = html_str.replace(
                '<h2 id="login-kitchen-title">BGN Local NVR</h2>',
                f'<h2 id="login-kitchen-title">{kname}</h2>',
            )
            html = html_str.encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            if self.command != "HEAD":
                try:
                    self.wfile.write(html)
                except (BrokenPipeError, ConnectionResetError):
                    pass
            return

        if path == "/api/me":
            ident = get_kitchen_identity()
            ctx = self.get_auth_context()
            authed = bool(ctx["authenticated"])
            s = load_settings()
            kp = get_kiosk_policy()
            rp = get_rbac_policy()
            roles_catalog = {
                rk: {
                    "tier": rv["tier"],
                    "level": rv["level"],
                    "label": rv["label"],
                    "default_zones": rv["default_zones"],
                    "default_permissions": rv["default_permissions"],
                }
                for rk, rv in rp["roles"].items()
                if rk in FIXED_USER_ROLES
            }
            self.send_json({
                "authenticated": authed,
                "user": ctx["user"] if authed else None,
                "display_name": ctx["display_name"] if authed else None,
                "role": ctx["role"] if authed else None,
                "role_label": ctx["role_label"] if authed else None,
                "tier": ctx["tier"] if authed else 0,
                "permissions": ctx["permissions"] if authed else [],
                "allowed_cameras": ctx["allowed_cameras"] if authed else [],
                "is_kiosk": ctx["is_kiosk"],
                "elevated_kiosk": ctx["elevated_kiosk"],
                "can_elevate": ctx["can_elevate"],
                "kasppg_can_manage_staff": bool(s.get("kasppg_can_manage_staff", False)),
                "wizard_protect_lan": bool(s.get("wizard_protect_lan", False)),
                "kiosk_default_role": s.get("kiosk_default_role", rp["kiosk_default_role"]),
                "roles_catalog": roles_catalog,
                "all_permissions": rp["all_permissions"],
                "bgn_zones": list(get_bgn_zones_map().values()),
                "kitchen_name": ident["kitchen_name"],
                "sppg_id": ident["sppg_id"],
                "wizard_port": ident["wizard_port"],
                "is_localhost": self.is_localhost_direct(),
                "client_ip": self._normalized_client_ip(),
                "kiosk_autologin_localhost": bool(s.get("kiosk_autologin_localhost", True)),
                "kiosk_trusted_ips": s.get("kiosk_trusted_ips", []),
                "clean_card_autohide": bool(s.get("clean_card_autohide", True)),
                "soft_reload_hour": kp["soft_reload_hour"],
                "soft_reload_minute": kp["soft_reload_minute"],
                "session_ttl_days": kp["session_ttl_days"],
                "wall_policy": {
                    "default_wall_layout": kp["default_wall_layout"],
                    "focus_hero_width_pct": kp["focus_hero_width_pct"],
                    "focus_hero_height_pct": kp["focus_hero_height_pct"],
                    "tour_interval_sec": kp["tour_interval_sec"],
                    "video_fit_default": kp["video_fit_default"],
                },
                "streaming_policy": {
                    **get_streaming_policy(),
                    "snap_dir_tmpfs": str(SNAP_DIR).startswith("/dev/shm"),
                    "vaapi_available": detect_vaapi_device() is not None,
                },
                "ai_hooks_enabled": bool(s.get("ai_hooks_enabled", False)),
                "reconcile_enabled": bool(s.get("reconcile_enabled", True)),
            })
            return

        if path == "/api/ai/cameras":
            qs = urllib.parse.parse_qs(parsed.query)
            if not self.is_ai_authorized(qs):
                self.send_json({"ok": False, "error": "Unauthorized (X-AI-Key diperlukan & fitur AI harus aktif)"}, HTTPStatus.UNAUTHORIZED)
                return
            s = load_settings()
            ap = get_ai_hooks_policy()
            ident = get_kitchen_identity()
            self.send_json({
                "ok": True,
                "enabled": bool(s.get("ai_hooks_enabled", False)),
                "sppg_id": ident["sppg_id"],
                "kitchen_name": ident["kitchen_name"],
                "ai_snapshot_jpeg_q": ap["ai_snapshot_jpeg_q"],
                "schedule": {
                    "start": s.get("ai_schedule_start"),
                    "end": s.get("ai_schedule_end"),
                    "interval_min": s.get("ai_interval_min"),
                },
                "zones": list(get_bgn_zones_map().values()),
                "cameras": get_ai_cameras_catalog(),
            })
            return

        if path.startswith("/api/ai/snapshot/"):
            qs = urllib.parse.parse_qs(parsed.query)
            if not self.is_ai_authorized(qs):
                self.send_json({"ok": False, "error": "Unauthorized (X-AI-Key diperlukan & fitur AI harus aktif)"}, HTTPStatus.UNAUTHORIZED)
                return
            cam_name = re.sub(r"[^a-zA-Z0-9_-]", "", urllib.parse.unquote(path[len("/api/ai/snapshot/"):]))
            if not cam_name:
                self.send_json({"ok": False, "error": "Nama kamera tidak valid"}, HTTPStatus.BAD_REQUEST)
                return
            if not self._is_ai_key_valid(qs):
                ctx_ai = self.get_auth_context()
                if not self._require_camera_access(ctx_ai, cam_name):
                    return
            snap_file, quality_tag = capture_hd_ai_snapshot(cam_name)
            if not snap_file or not snap_file.is_file():
                self.send_json({"ok": False, "error": f"Snapshot HD untuk '{cam_name}' belum tersedia"}, HTTPStatus.NOT_FOUND)
                return
            ident = get_kitchen_identity()
            zcode = get_camera_zone_map().get(cam_name, "")
            zppe = ",".join(get_bgn_zones_map().get(zcode, {}).get("required_ppe", []))
            data = snap_file.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.send_header("X-AI-Camera", cam_name)
            self.send_header("X-AI-Zone", zcode)
            self.send_header("X-AI-Required-PPE", zppe)
            self.send_header("X-AI-Quality", quality_tag)
            self.send_header("X-SPPG-ID", ident["sppg_id"])
            self.end_headers()
            self.wfile.write(data)
            return

        if path == "/api/ai/events":
            qs = urllib.parse.parse_qs(parsed.query)
            if not self.is_ai_authorized(qs):
                self.send_json({"ok": False, "error": "Unauthorized (X-AI-Key diperlukan & fitur AI harus aktif)"}, HTTPStatus.UNAUTHORIZED)
                return
            try:
                limit = int((qs.get("limit") or ["50"])[0])
            except ValueError:
                limit = 50
            limit = max(1, min(get_ai_hooks_policy()["max_event_log"], limit))
            s = load_settings()
            items = load_ai_events(limit=limit)
            if not self._is_ai_key_valid(qs):
                ctx_ai = self.get_auth_context()
                items = [ev for ev in items if is_camera_allowed(ctx_ai, str(ev.get("camera") or ""))]
            self.send_json({
                "ok": True,
                "enabled": bool(s.get("ai_hooks_enabled", False)),
                "items": items,
            })
            return

        ctx = self.get_auth_context()
        if not ctx["authenticated"]:
            self.send_json({"ok": False, "error": "Unauthorized"}, HTTPStatus.UNAUTHORIZED)
            return

        if path == "/api/status":
            if not self._require_perm(ctx, "live:view"):
                return
            self._audit_event(
                ctx,
                "DASHBOARD_VIEW",
                target="live_grid",
                detail=f"role={ctx['role']}",
                dedup_sec=get_rbac_policy()["live_view_dedup_sec"],
            )
            cameras = []
            mtx_ok = True
            ident = get_kitchen_identity()
            s = load_settings()
            kp = get_kiosk_policy()
            kiosk_info = {
                "is_localhost": self.is_localhost_direct(),
                "localhost_autologin": bool(s.get("kiosk_autologin_localhost", True)),
                "clean_card_autohide": bool(s.get("clean_card_autohide", True)),
                "soft_reload_hour": kp["soft_reload_hour"],
                "soft_reload_minute": kp["soft_reload_minute"],
                "max_priority_cameras": MAX_PRIORITY_CAMERAS,
                "default_wall_layout": kp["default_wall_layout"],
                "focus_hero_width_pct": kp["focus_hero_width_pct"],
                "focus_hero_height_pct": kp["focus_hero_height_pct"],
                "tour_interval_sec": kp["tour_interval_sec"],
                "video_fit_default": kp["video_fit_default"],
            }
            bgn_info = get_bgn_health()
            try:
                _, cfg = mtx_request("GET", "/v3/config/paths/list")
                _, live = mtx_request("GET", "/v3/paths/list")
                live_map = {p["name"]: p for p in live.get("items", [])}
                all_cameras = pair_dual_stream_paths(cfg.get("items", []), live_map)
                can_manage_cams = "cameras:manage" in ctx["permissions"]
                for cam_obj in all_cameras:
                    if not is_camera_allowed(ctx, cam_obj["name"]):
                        continue
                    if not can_manage_cams:
                        cam_obj = {**cam_obj, "source": "", "sub_source": None, "rtsp_local": ""}
                    cameras.append(cam_obj)
            except Exception as exc:
                mtx_ok = False
                return self.send_json({
                    "ok": False, "error": str(exc),
                    "kitchen_name": ident["kitchen_name"], "sppg_id": ident["sppg_id"], "wizard_port": ident["wizard_port"],
                    "disk": get_disk_info([]), "health": get_system_health(),
                    "bgn": bgn_info, "kiosk": kiosk_info,
                    "cloud_summary": _build_cloud_summary(),
                    "cameras": [],
                })

            self.send_json({
                "ok": mtx_ok,
                "kitchen_name": ident["kitchen_name"],
                "sppg_id": ident["sppg_id"],
                "wizard_port": ident["wizard_port"],
                "disk": get_disk_info(cameras),
                "health": get_system_health(),
                "bgn": bgn_info,
                "kiosk": kiosk_info,
                "cloud_summary": _build_cloud_summary(),
                "cameras": cameras,
            })
            return

        if path == "/api/export-hour":
            if not self._require_perm(ctx, "recordings:export"):
                return
            qs = urllib.parse.parse_qs(parsed.query)
            cam = re.sub(r"[^a-zA-Z0-9_-]", "", (qs.get("camera") or [""])[0])
            date_str = re.sub(r"[^0-9-]", "", (qs.get("date") or [""])[0])
            hour_str = re.sub(r"[^0-9]", "", (qs.get("hour") or [""])[0]).zfill(2)
            if not cam or not date_str or len(hour_str) != 2:
                self.send_error(HTTPStatus.BAD_REQUEST, "Parameter camera, date, hour wajib diisi")
                return
            if not self._require_camera_access(ctx, cam):
                return
            matched = []
            for r in list_recordings():
                if r["camera"] != cam:
                    continue
                m = re.search(r"(\d{4}-\d{2}-\d{2})_(\d{2})-(\d{2})-(\d{2})", r["filename"])
                r_date = m.group(1) if m else r["date"]
                r_hour = m.group(2) if m else r["mtime"][11:13]
                if r_date == date_str and r_hour == hour_str:
                    fp = resolve_recording_file(f"{cam}/{r['filename']}")
                    if fp:
                        matched.append((r["filename"], fp))
            matched.sort(key=lambda x: x[0])
            if not matched:
                self.send_error(HTTPStatus.NOT_FOUND, "Tidak ada rekaman di jam tersebut")
                return
            self._audit_event(ctx, "EXPORT_MP4_HOUR", target=f"{cam}/{date_str}_{hour_str}:00", detail=f"clips={len(matched)}")
            out_name = f"{cam}_{date_str}_{hour_str}00.mp4"
            if len(matched) == 1:
                data = matched[0][1].read_bytes()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Disposition", f'attachment; filename="{out_name}"')
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            tmp_id = secrets.token_hex(6)
            tmp_dir = Path(tempfile.gettempdir())
            list_txt = tmp_dir / f"nvr_concat_{tmp_id}.txt"
            out_mp4 = tmp_dir / f"nvr_export_{tmp_id}.mp4"
            try:
                lines = [f"file '{str(fp).replace(chr(39), chr(39)+chr(92)+chr(39)+chr(39))}'" for _, fp in matched]
                list_txt.write_text("\n".join(lines) + "\n", encoding="utf-8")
                cmd = [
                    "ffmpeg", "-nostdin", "-hide_banner", "-nostats", "-loglevel", "fatal",
                    "-f", "concat", "-safe", "0", "-i", str(list_txt),
                    "-c", "copy", "-movflags", "+faststart", "-y", str(out_mp4),
                ]
                r = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=120)
                if r.returncode != 0 or not out_mp4.is_file():
                    self.send_error(HTTPStatus.INTERNAL_SERVER_ERROR, "Gagal menggabungkan klip")
                    return
                size = out_mp4.stat().st_size
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Disposition", f'attachment; filename="{out_name}"')
                self.send_header("Content-Length", str(size))
                self.end_headers()
                with out_mp4.open("rb") as f:
                    while True:
                        chunk = f.read(65536)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
            finally:
                list_txt.unlink(missing_ok=True)
                out_mp4.unlink(missing_ok=True)
            return

        if path == "/api/recordings":
            if not self._require_perm(ctx, "recordings:view"):
                return
            items = [r for r in list_recordings() if is_camera_allowed(ctx, str(r.get("camera") or ""))]
            self.send_json({
                "items": items,
                "cloud_summary": _build_cloud_summary(),
            })
            return

        if path == "/api/settings":
            if not self._require_perm(ctx, "settings:manage"):
                return
            s = load_settings()
            s.pop("password_hash", None)
            self.send_json(s)
            return

        if path == "/api/users":
            perms = set(ctx["permissions"])
            if not (perms & {"users:manage_all", "users:manage_staff"}):
                self._audit_event(ctx, "ACCESS_DENIED", target="/api/users", result="DENY", detail="Butuh users:manage")
                self.send_json({"ok": False, "error": "Akses kelola pengguna ditolak"}, HTTPStatus.FORBIDDEN)
                return
            store = load_users_store()
            st = load_settings()
            rp = get_rbac_policy()
            manage_all = "users:manage_all" in perms
            visible_users = []
            for uname in sorted(store["users"].keys()):
                urec = store["users"][uname]
                if not manage_all and urec.get("role") not in TIER3_STAFF_ROLES:
                    continue
                visible_users.append(public_user_view(urec, store=store, settings=st))
            self.send_json({
                "ok": True,
                "manage_scope": "all" if manage_all else "tier3_staff",
                "kasppg_can_manage_staff": bool(st.get("kasppg_can_manage_staff", False)),
                "kiosk_default_role": st.get("kiosk_default_role", rp["kiosk_default_role"]),
                "actor_ceiling_permissions": ctx["permissions"],
                "actor_allowed_cameras": ctx["allowed_cameras"],
                "role_defaults": store.get("role_defaults") or {},
                "users": visible_users,
            })
            return

        if path in ("/api/audit-log", "/api/audit-log/export.csv"):
            qs = urllib.parse.parse_qs(parsed.query)
            role_f = (qs.get("role") or [""])[0]
            res_f = (qs.get("result") or [""])[0]
            act_f = (qs.get("action") or [""])[0]
            usr_f = (qs.get("user") or [""])[0]
            q_f = (qs.get("q") or [""])[0]
            default_lim = "2000" if path.endswith(".csv") else "100"
            try:
                lim = int((qs.get("limit") or [default_lim])[0])
            except ValueError:
                lim = int(default_lim)
            try:
                result_data = query_access_audit(
                    ctx,
                    role_filter=role_f,
                    result_filter=res_f,
                    action_filter=act_f,
                    user_filter=usr_f,
                    search_q=q_f,
                    limit=lim,
                )
            except PermissionError as exc:
                self._audit_event(ctx, "ACCESS_DENIED", target=path, result="DENY", detail=str(exc))
                self.send_json({"ok": False, "error": str(exc)}, HTTPStatus.FORBIDDEN)
                return
            if path.endswith(".csv"):
                csv_bytes = export_access_audit_csv(result_data["items"])
                ident = get_kitchen_identity()
                sppg_tag = re.sub(r"[^A-Za-z0-9_-]", "", ident["sppg_id"] or "SPPG")
                ts_tag = datetime.now().strftime("%Y%m%d_%H%M")
                fname = f"audit_akses_nvr_{sppg_tag}_{ts_tag}.csv"
                self._audit_event(
                    ctx,
                    "AUDIT_CSV_EXPORT",
                    target=fname,
                    detail=f"rows={len(result_data['items'])} role_filter={role_f or '*'}",
                )
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/csv; charset=utf-8")
                self.send_header("Content-Disposition", f'attachment; filename="{fname}"')
                self.send_header("Content-Length", str(len(csv_bytes)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(csv_bytes)
                return
            self.send_json(result_data)
            return

        if path == "/api/network/reconcile-log":
            if not self._require_perm(ctx, "cameras:manage"):
                return
            s = load_settings()
            self.send_json({
                "ok": True,
                "enabled": bool(s.get("reconcile_enabled", True)),
                "policy": get_network_resilience_policy(),
                "items": load_reconcile_events(limit=30),
            })
            return

        if path == "/api/network/nvr-units":
            if not self._require_perm(ctx, "cameras:manage"):
                return
            cfg = load_suite_config()
            self.send_json({"ok": True, "items": cfg.get("nvr_units") or []})
            return

        if path.startswith("/api/snapshot/"):
            if not self._require_perm(ctx, "live:view"):
                return
            cam_name = re.sub(r"[^a-zA-Z0-9_-]", "", urllib.parse.unquote(path[len("/api/snapshot/"):]))
            if not self._require_camera_access(ctx, cam_name):
                return
            snap_file = SNAP_DIR / f"{cam_name}.jpg"
            if not cam_name or not snap_file.is_file():
                self.send_error(HTTPStatus.NOT_FOUND, "Snapshot not ready")
                return
            data = snap_file.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.end_headers()
            self.wfile.write(data)
            return

        if path.startswith("/hls/"):
            if not self._require_perm(ctx, "live:view"):
                return
            sub = path[len("/hls"):]
            hls_seg = urllib.parse.unquote(sub.lstrip("/").split("/", 1)[0])
            if not self._require_camera_access(ctx, hls_seg):
                return
            if sub.endswith(".m3u8"):
                base_cam = hls_seg[:-4] if hls_seg.endswith("_sub") and len(hls_seg) > 4 else hls_seg
                self._audit_event(
                    ctx,
                    "LIVE_STREAM_OPEN",
                    target=base_cam,
                    detail="via=HLS",
                    dedup_sec=get_rbac_policy()["live_view_dedup_sec"],
                )
            # Reverse proxy to local MediaMTX Low-Latency HLS (:8888) so Live Video works over HTTPS/Cloudflare Tunnel
            if parsed.query:
                sub += "?" + parsed.query
            target = f"http://127.0.0.1:8888{sub}"
            req = urllib.request.Request(target, method="GET")
            if self.headers.get("Range"):
                req.add_header("Range", self.headers["Range"])
            try:
                with urllib.request.urlopen(req, timeout=25) as resp:
                    body = resp.read()
                    ctype = resp.headers.get("Content-Type", "application/octet-stream")
                    self.send_response(resp.status)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(body)
            except urllib.error.HTTPError as e:
                body = e.read()
                self.send_response(e.code)
                self.send_header("Content-Type", e.headers.get("Content-Type", "text/plain"))
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception as e:
                try:
                    self.send_error(HTTPStatus.BAD_GATEWAY, str(e))
                except (BrokenPipeError, ConnectionResetError):
                    pass
            return

        if path.startswith("/api/recordings/cloud/"):
            if not self._require_perm(ctx, "recordings:view"):
                return
            fid = urllib.parse.unquote(path[len("/api/recordings/cloud/"):]).strip().strip("/")
            entry = resolve_cloud_file_by_id(fid)
            if not entry:
                self.send_error(HTTPStatus.NOT_FOUND, "Cloud recording not found")
                return
            if not self._require_camera_access(ctx, str(entry.get("cam") or "")):
                return
            if self.command != "HEAD":
                rng = str(self.headers.get("Range") or "").strip()
                if not rng or rng.startswith("bytes=0-"):
                    self._audit_event(
                        ctx,
                        "CLOUD_PLAYBACK_OPEN",
                        target=f"{entry.get('cam', '')}/{entry.get('name', fid)}",
                        detail="cloud_video_playback",
                        dedup_sec=get_rbac_policy()["playback_dedup_sec"],
                    )
            self.serve_cloud_video(entry, head_only=(self.command == "HEAD"))
            return

        if path.startswith("/recordings/"):
            if not self._require_perm(ctx, "recordings:view"):
                return
            rel = urllib.parse.unquote(path[len("/recordings/"):])
            rec_cam = rel.lstrip("/").split("/", 1)[0]
            if not self._require_camera_access(ctx, rec_cam):
                return
            file_path = resolve_recording_file(rel)
            if not file_path:
                # Re-Check #11: Seamless Fallback ke Cloud jika file baru saja di-evict
                cloud_entry = resolve_cloud_file_by_rel(rel)
                if cloud_entry:
                    self.serve_cloud_video(cloud_entry, head_only=(self.command == "HEAD"))
                    return
                self.send_error(HTTPStatus.NOT_FOUND, "Recording not found")
                return
            rng = str(self.headers.get("Range") or "").strip()
            if not rng or rng.startswith("bytes=0-"):
                self._audit_event(
                    ctx,
                    "PLAYBACK_OPEN",
                    target=rel,
                    detail="video_playback",
                    dedup_sec=get_rbac_policy()["playback_dedup_sec"],
                )
            self.serve_video_file(file_path)
            return

        self.send_error(HTTPStatus.NOT_FOUND)

    def _proxy_whep_request(self, method: str):
        """Same-origin reverse proxy for MediaMTX WHEP (:8889) so Direct <video> WebRTC works cleanly."""
        ctx = self.get_auth_context()
        if not ctx["authenticated"]:
            self.send_json({"ok": False, "error": "Unauthorized"}, HTTPStatus.UNAUTHORIZED)
            return
        if not self._require_perm(ctx, "live:view"):
            return
        parsed = urllib.parse.urlparse(self.path)
        sub = parsed.path[len("/whep"):]
        if not sub.startswith("/"):
            sub = "/" + sub
        if method in ("POST", "OPTIONS"):
            whep_cam = urllib.parse.unquote(sub.lstrip("/").split("/", 1)[0])
            if whep_cam and not self._require_camera_access(ctx, whep_cam):
                return
            if method == "POST" and whep_cam:
                base_cam = whep_cam[:-4] if whep_cam.endswith("_sub") and len(whep_cam) > 4 else whep_cam
                self._audit_event(
                    ctx,
                    "LIVE_STREAM_OPEN",
                    target=base_cam,
                    detail="via=WebRTC_WHEP",
                    dedup_sec=get_rbac_policy()["live_view_dedup_sec"],
                )
        if parsed.query:
            sub += "?" + parsed.query
        target = f"http://127.0.0.1:8889{sub}"
        length = int(self.headers.get("Content-Length", "0") or "0")
        raw_body = self.rfile.read(length) if length > 0 else None
        req = urllib.request.Request(target, data=raw_body, method=method)
        for hdr in ("Content-Type", "If-Match", "Accept"):
            val = self.headers.get(hdr)
            if val:
                req.add_header(hdr, val)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                body = resp.read()
                self.send_response(resp.status)
                for hdr in ("Content-Type", "ETag", "Link", "Accept-Patch"):
                    for val in resp.headers.get_all(hdr) or []:
                        self.send_header(hdr, val)
                loc = resp.headers.get("Location")
                if loc:
                    if loc.startswith("/"):
                        loc = "/whep" + loc
                    self.send_header("Location", loc)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
        except urllib.error.HTTPError as e:
            body = e.read()
            self.send_response(e.code)
            self.send_header("Content-Type", e.headers.get("Content-Type", "text/plain"))
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except Exception as e:
            self.send_error(HTTPStatus.BAD_GATEWAY, str(e))

    def do_OPTIONS(self):
        if self.path.startswith("/whep/"):
            self._proxy_whep_request("OPTIONS")
            return
        self.send_error(HTTPStatus.METHOD_NOT_ALLOWED)

    def do_PATCH(self):
        if self.path.startswith("/whep/"):
            self._proxy_whep_request("PATCH")
            return
        self.send_error(HTTPStatus.NOT_FOUND)

    def do_POST(self):
        if self.path.startswith("/whep/"):
            self._proxy_whep_request("POST")
            return
        length = int(self.headers.get("Content-Length", "0") or "0")
        raw_bytes = self.rfile.read(length) if length > 0 else b""
        if raw_bytes:
            try:
                body = json.loads(raw_bytes.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                self.send_json({"ok": False, "error": "Payload JSON tidak valid"}, HTTPStatus.BAD_REQUEST)
                return
            if not isinstance(body, dict):
                self.send_json({"ok": False, "error": "Payload harus berupa JSON object"}, HTTPStatus.BAD_REQUEST)
                return
        else:
            body = {}

        cookie_flags = self._cookie_security_flags()

        if self.path == "/api/login":
            rp = get_rbac_policy()
            max_fails = rp["max_login_fails"]
            lock_sec = rp["lockout_sec"]
            eff_ip = self._effective_ratelimit_ip()
            raw_user = str(body.get("username") or "").strip()
            uname_key = _sanitize_username(raw_user) or "_anon"
            bucket_key = f"{eff_ip}:{uname_key}"
            ip_flood_key = f"ip:{eff_ip}"
            now = time.time()

            fails = [t for t in LOGIN_ATTEMPTS.get(bucket_key, []) if now - t < lock_sec]
            ip_fails = [t for t in LOGIN_ATTEMPTS.get(ip_flood_key, []) if now - t < lock_sec]
            if len(fails) >= max_fails or len(ip_fails) >= (max_fails * 4):
                LOGIN_ATTEMPTS[bucket_key] = fails
                LOGIN_ATTEMPTS[ip_flood_key] = ip_fails
                self._audit_event(
                    {"user": uname_key, "role": "anonymous", "role_label": "Anonim", "tier": 0},
                    "LOGIN_LOCKOUT",
                    target=uname_key,
                    result="DENY",
                    detail="Terlalu banyak percobaan login gagal",
                )
                self.send_json(
                    {"ok": False, "error": "Terlalu banyak percobaan gagal. Coba lagi beberapa menit."},
                    HTTPStatus.TOO_MANY_REQUESTS,
                )
                return

            pwd = str(body.get("password") or "")
            urec, err_reason = authenticate_user_credentials(raw_user, pwd)
            if urec is not None:
                LOGIN_ATTEMPTS.pop(bucket_key, None)
                is_elevate = bool(body.get("kiosk_elevate", False)) and self.is_localhost_kiosk_client()
                ttl_override = (rp["kiosk_elevation_ttl_min"] * 60) if is_elevate else None
                token, max_age = create_session(
                    username=urec["username"],
                    role=urec["role"],
                    ttl_sec=ttl_override,
                    elevated_kiosk=is_elevate,
                )
                rmeta = rp["roles"].get(urec["role"], rp["roles"]["admin_kantor"])
                self._audit_event(
                    {
                        "user": urec["username"],
                        "display_name": urec.get("display_name") or urec["username"],
                        "role": urec["role"],
                        "role_label": rmeta["label"],
                        "tier": rmeta["tier"],
                    },
                    "KIOSK_STEPUP" if is_elevate else "LOGIN_OK",
                    target=urec["username"],
                    result="ALLOW",
                    detail=f"ttl_sec={max_age}",
                )
                self.send_json(
                    {
                        "ok": True,
                        "user": urec["username"],
                        "display_name": urec.get("display_name") or urec["username"],
                        "role": urec["role"],
                        "role_label": rmeta["label"],
                        "elevated_kiosk": is_elevate,
                        "session_ttl_sec": max_age,
                    },
                    extra_headers=[
                        ("Set-Cookie", f"nvr_session={token}; Path=/; Max-Age={max_age}; {cookie_flags}"),
                        ("Set-Cookie", f"nvr_kiosk_logout=; Path=/; Max-Age=0; {cookie_flags}"),
                    ],
                )
            else:
                fails.append(now)
                ip_fails.append(now)
                LOGIN_ATTEMPTS[bucket_key] = fails
                LOGIN_ATTEMPTS[ip_flood_key] = ip_fails
                sisa = max(0, max_fails - len(fails))
                if err_reason == "disabled":
                    msg = "Akun ini sedang dinonaktifkan / dibekukan oleh Mitra atau Teknisi"
                elif err_reason == "expired":
                    msg = "Masa berlaku akun ini telah berakhir"
                else:
                    msg = f"Username atau password salah (sisa percobaan: {sisa})"
                self._audit_event(
                    {"user": uname_key, "role": "anonymous", "role_label": "Anonim", "tier": 0},
                    "LOGIN_FAIL",
                    target=uname_key,
                    result="DENY",
                    detail=f"reason={err_reason or 'invalid'} remaining={sisa}",
                )
                self.send_json({"ok": False, "error": msg}, HTTPStatus.UNAUTHORIZED)
            return

        if self.path == "/api/logout":
            prev_ctx = self.get_auth_context()
            c = self._get_cookies()
            token = c.get("nvr_session")
            if token:
                revoke_session(token.value)
            if prev_ctx.get("authenticated"):
                self._audit_event(prev_ctx, "LOGOUT", target=str(prev_ctx.get("user") or ""))
            self.send_json(
                {"ok": True},
                extra_headers=[
                    ("Set-Cookie", f"nvr_session=; Path=/; Max-Age=0; {cookie_flags}"),
                    ("Set-Cookie", f"nvr_kiosk_logout=1; Path=/; {cookie_flags}"),
                ],
            )
            return

        if self.path == "/api/kiosk/lock":
            prev_ctx = self.get_auth_context()
            c = self._get_cookies()
            token = c.get("nvr_session")
            if token:
                revoke_session(token.value)
            if prev_ctx.get("authenticated"):
                self._audit_event(prev_ctx, "KIOSK_LOCK", target="kiosk_wall", detail="Kembali ke mode monitor Kiosk")
            self.send_json(
                {"ok": True, "mode": "kiosk"},
                extra_headers=[
                    ("Set-Cookie", f"nvr_session=; Path=/; Max-Age=0; {cookie_flags}"),
                    ("Set-Cookie", f"nvr_kiosk_logout=; Path=/; Max-Age=0; {cookie_flags}"),
                ],
            )
            return

        parsed_post = urllib.parse.urlparse(self.path)
        if parsed_post.path == "/api/ai/events":
            qs = urllib.parse.parse_qs(parsed_post.query)
            if not (self._is_ai_key_valid(qs) or ("settings:manage" in self.get_auth_context().get("permissions", []))):
                self.send_json({"ok": False, "error": "Unauthorized (X-AI-Key diperlukan & fitur AI harus aktif)"}, HTTPStatus.UNAUTHORIZED)
                return
            entry = record_ai_event(body, send_alerts=True)
            self.send_json({"ok": True, "event": entry}, HTTPStatus.CREATED)
            return

        ctx = self.get_auth_context()
        if not ctx["authenticated"]:
            self.send_json({"ok": False, "error": "Unauthorized"}, HTTPStatus.UNAUTHORIZED)
            return
        if not self._check_csrf_protection():
            return

        if self.path in ("/api/change-password", "/api/me/password"):
            if ctx["is_kiosk"]:
                self.send_json({"ok": False, "error": "Silakan masuk dengan akun bernama untuk mengganti password"}, HTTPStatus.FORBIDDEN)
                return
            rp = get_rbac_policy()
            old_pwd = str(body.get("old_password", ""))
            new_pwd = str(body.get("new_password", ""))
            urec, _ = authenticate_user_credentials(str(ctx["user"]), old_pwd)
            if urec is None:
                self.send_json({"ok": False, "error": "Password lama salah"}, HTTPStatus.BAD_REQUEST)
                return
            if len(new_pwd) < rp["min_password_length"]:
                self.send_json({"ok": False, "error": f"Password baru minimal {rp['min_password_length']} karakter"}, HTTPStatus.BAD_REQUEST)
                return
            new_hash = hash_password(new_pwd)
            store = load_users_store()
            uname = urec["username"]
            store["users"][uname]["password_hash"] = new_hash
            store["users"][uname]["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            store["users"][uname]["updated_by"] = uname
            save_users_store(store)
            primary_uname = _sanitize_username(NVR_USER) or "admin"
            if uname == primary_uname:
                save_settings({"password_hash": new_hash})
            revoke_user_sessions(username=uname)
            new_tok, max_age = create_session(
                username=uname,
                role=urec["role"],
                elevated_kiosk=bool(ctx.get("elevated_kiosk", False)),
            )
            self._audit_event(ctx, "PASSWORD_CHANGE", target=uname, detail="Self-service password rotation")
            self.send_json(
                {"ok": True, "message": "Password berhasil diubah"},
                extra_headers=[("Set-Cookie", f"nvr_session={new_tok}; Path=/; Max-Age={max_age}; {cookie_flags}")],
            )
            return

        if self.path == "/api/users":
            try:
                created = upsert_user_account(ctx, body, is_create=True)
                self._audit_event(
                    ctx,
                    "USER_CREATE",
                    target=created["username"],
                    detail=f"role={created['role']} cams={','.join(created['allowed_cameras'][:5])}",
                )
                self.send_json({"ok": True, "user": created}, HTTPStatus.CREATED)
            except PermissionError as exc:
                self._audit_event(
                    ctx,
                    "PRIVILEGE_ESCALATION_BLOCKED",
                    target=str(body.get("username") or body.get("role") or ""),
                    result="DENY",
                    detail=str(exc),
                )
                self.send_json({"ok": False, "error": str(exc)}, HTTPStatus.FORBIDDEN)
            except (ValueError, KeyError) as exc:
                self.send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
            return

        if self.path == "/api/users/kasppg-rolling":
            try:
                res = rotate_or_freeze_kasppg(ctx, body)
                act_code = "KASPPG_ROLLING_FREEZE" if res.get("action") == "freeze" else "KASPPG_ROLLING_ROTATE"
                tgt_u = (
                    ",".join(res.get("frozen_accounts") or ["kasppg"])
                    if res.get("action") == "freeze"
                    else str((res.get("user") or {}).get("username") or "kasppg")
                )
                self._audit_event(
                    ctx,
                    act_code,
                    target=tgt_u,
                    detail=f"revoked_sessions={res.get('revoked_sessions', 0)} delegate={res.get('kasppg_can_manage_staff')}",
                )
                self.send_json(res, HTTPStatus.OK)
            except PermissionError as exc:
                self._audit_event(ctx, "PRIVILEGE_ESCALATION_BLOCKED", target="kasppg-rolling", result="DENY", detail=str(exc))
                self.send_json({"ok": False, "error": str(exc)}, HTTPStatus.FORBIDDEN)
            except ValueError as exc:
                self.send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
            return

        if self.path == "/api/users/role-defaults":
            if not self._require_perm(ctx, "users:manage_all"):
                return
            rkey = str(body.get("role") or "").strip().lower()
            if rkey not in FIXED_USER_ROLES or rkey in TIER1_GOVERNANCE_ROLES:
                self.send_json({"ok": False, "error": "Role target harus Tier 2 (kasppg) atau Tier 3 (staf)"}, HTTPStatus.BAD_REQUEST)
                return
            pol = get_rbac_policy()
            store = load_users_store()
            rd = dict(store.get("role_defaults") or {})
            if body.get("reset"):
                rd.pop(rkey, None)
            else:
                entry_rd = dict(rd.get(rkey) or {})
                if isinstance(body.get("permissions"), list):
                    entry_rd["permissions"] = _sanitize_permissions_list(body["permissions"], pol)
                if "allowed_cameras" in body:
                    entry_rd["allowed_cameras"] = _sanitize_allowed_cameras(body.get("allowed_cameras"))
                rd[rkey] = entry_rd
            store["role_defaults"] = rd
            save_users_store(store)
            revoke_user_sessions(role=rkey)
            self._audit_event(ctx, "ROLE_DEFAULTS_UPDATE", target=rkey, detail="reset=True" if body.get("reset") else "custom_template")
            self.send_json({"ok": True, "role": rkey, "role_defaults": rd})
            return

        if self.path == "/api/cameras/priority":
            if not self._require_perm(ctx, "cameras:manage"):
                return
            prio = body.get("priority", [])
            if not isinstance(prio, list):
                self.send_json({"ok": False, "error": "Daftar priority tidak valid"}, HTTPStatus.BAD_REQUEST)
                return
            try:
                ok, msg, saved = apply_camera_priorities([str(x) for x in prio])
                self.send_json({"ok": ok, "message": msg, "priority": saved}, HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST)
            except Exception as e:
                self.send_json({"ok": False, "error": str(e)}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return

        if self.path == "/api/cameras/swap-priority":
            if not self._require_perm(ctx, "cameras:manage"):
                return
            cam_out = str(body.get("out", "")).strip()
            cam_in = str(body.get("in", "")).strip()
            if not cam_out or not cam_in or cam_out == cam_in:
                self.send_json({"ok": False, "error": "Kamera asal dan pengganti harus berbeda"}, HTTPStatus.BAD_REQUEST)
                return
            try:
                _, cfg = mtx_request("GET", "/v3/config/paths/list")
                cur_prio = [
                    c["name"]
                    for c in cfg.get("items", [])
                    if c["name"] != "all_others" and not c["name"].endswith("_sub") and c.get("runOnInit")
                ]
                new_prio = [n for n in cur_prio if n != cam_out]
                if cam_in not in new_prio:
                    new_prio.append(cam_in)
                ok, msg, saved = apply_camera_priorities(new_prio)
                self.send_json({"ok": ok, "message": f"{cam_out} ditukar dengan {cam_in}" if ok else msg, "priority": saved}, HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST)
            except Exception as e:
                self.send_json({"ok": False, "error": str(e)}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return

        if self.path == "/api/cameras":
            if not self._require_perm(ctx, "cameras:manage"):
                return
            name = re.sub(r"[^a-zA-Z0-9_-]", "_", body.get("name", "").strip())
            source = body.get("source", "").strip()
            if not name or not source.startswith("rtsp://"):
                self.send_json({"ok": False, "error": "Nama kamera dan URL rtsp:// wajib diisi"}, HTTPStatus.BAD_REQUEST)
                return
            try:
                mtx_request(
                    "POST",
                    f"/v3/config/paths/add/{urllib.parse.quote(name)}",
                    {"runOnInit": build_ffmpeg_cmd(source), "runOnInitRestart": True},
                )
                save_camera_to_yml(name, source)
                saved_cam = _upsert_camera_in_suite_config(name, source, mac=str(body.get("mac") or ""))
                self._audit_event(ctx, "CAMERA_CREATE", target=name)
                self.send_json({"ok": True, "name": name, "mac": saved_cam.get("mac", "")})
            except urllib.error.HTTPError as e:
                self.send_json({"ok": False, "error": e.read().decode("utf-8", errors="ignore")}, HTTPStatus.BAD_REQUEST)
            except Exception as e:
                self.send_json({"ok": False, "error": str(e)}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return

        if self.path == "/api/cameras/label":
            if "cameras:manage" not in set(ctx.get("permissions") or []) and ctx.get("role") != "kasppg":
                self.send_json({"ok": False, "error": "Role Anda tidak memiliki izin mengubah nama kamera"}, HTTPStatus.FORBIDDEN)
                return
            name = re.sub(r"[^a-zA-Z0-9_-]", "", str(body.get("name", "")).strip())
            label = str(body.get("label", "")).strip()[:64]
            if not name:
                self.send_json({"ok": False, "error": "Nama path kamera wajib diisi"}, HTTPStatus.BAD_REQUEST)
                return
            cur = load_settings()
            labels = dict(cur.get("camera_labels") or {})
            if label:
                labels[name] = label
            else:
                labels.pop(name, None)
            save_settings({"camera_labels": labels})
            self.send_json({"ok": True, "name": name, "display_name": label or name})
            return

        if self.path == "/api/settings":
            if not self._require_perm(ctx, "settings:manage"):
                return
            ap = get_ai_hooks_policy()
            rp = get_rbac_policy()
            patch = {}
            if "telegram_enabled" in body:
                patch["telegram_enabled"] = bool(body.get("telegram_enabled", False))
            if "telegram_bot_token" in body:
                patch["telegram_bot_token"] = str(body.get("telegram_bot_token", "")).strip()
            if "telegram_chat_id" in body:
                patch["telegram_chat_id"] = str(body.get("telegram_chat_id", "")).strip()
            if "offline_threshold_sec" in body:
                patch["offline_threshold_sec"] = max(15, int(body.get("offline_threshold_sec", 60)))
            if "kiosk_autologin_localhost" in body:
                patch["kiosk_autologin_localhost"] = bool(body.get("kiosk_autologin_localhost"))
            if "kiosk_trusted_ips" in body:
                patch["kiosk_trusted_ips"] = sanitize_trusted_ips(body.get("kiosk_trusted_ips"))
            if "kiosk_default_role" in body:
                krole = str(body.get("kiosk_default_role") or "kiosk").strip().lower()
                if krole in rp["roles"]:
                    patch["kiosk_default_role"] = krole
            if "kasppg_can_manage_staff" in body:
                patch["kasppg_can_manage_staff"] = bool(body.get("kasppg_can_manage_staff"))
            if "wizard_protect_lan" in body:
                patch["wizard_protect_lan"] = bool(body.get("wizard_protect_lan"))
            if "clean_card_autohide" in body:
                patch["clean_card_autohide"] = bool(body.get("clean_card_autohide"))
            if "reconcile_enabled" in body:
                patch["reconcile_enabled"] = bool(body.get("reconcile_enabled", True))
            if "ai_hooks_enabled" in body:
                patch["ai_hooks_enabled"] = bool(body.get("ai_hooks_enabled", False))
            if "ai_api_key" in body:
                patch["ai_api_key"] = str(body.get("ai_api_key", "")).strip()[:128]
            if "ai_webhook_url" in body:
                try:
                    patch["ai_webhook_url"] = _validate_webhook_url(body.get("ai_webhook_url", ""))
                except ValueError as exc:
                    self.send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
                    return
            if "ai_schedule_start" in body:
                patch["ai_schedule_start"] = _sanitize_hhmm(body.get("ai_schedule_start"), ap["schedule_start"])
            if "ai_schedule_end" in body:
                patch["ai_schedule_end"] = _sanitize_hhmm(body.get("ai_schedule_end"), ap["schedule_end"])
            if "ai_interval_min" in body:
                try:
                    iv = int(body.get("ai_interval_min", ap["interval_min"]))
                except (TypeError, ValueError):
                    iv = ap["interval_min"]
                patch["ai_interval_min"] = max(ap["min_interval_min"], min(ap["max_interval_min"], iv))
            if "ai_telegram_alerts" in body:
                patch["ai_telegram_alerts"] = bool(body.get("ai_telegram_alerts", False))
            if isinstance(body.get("camera_labels"), dict):
                patch["camera_labels"] = {
                    re.sub(r"[^a-zA-Z0-9_-]", "", str(k).strip()): str(v).strip()[:64]
                    for k, v in body["camera_labels"].items()
                    if str(k).strip()
                }
            if isinstance(body.get("camera_zones"), dict):
                patch["camera_zones"] = {
                    re.sub(r"[^a-zA-Z0-9_-]", "", str(k).strip()): str(v).strip()[:64]
                    for k, v in body["camera_zones"].items()
                    if str(k).strip()
                }
            updated = save_settings(patch)
            if "kasppg_can_manage_staff" in patch:
                self._audit_event(
                    ctx,
                    "KASPPG_DELEGATION_TOGGLE",
                    target="kasppg",
                    detail=f"kasppg_can_manage_staff={patch['kasppg_can_manage_staff']}",
                )
            if patch:
                self._audit_event(
                    ctx,
                    "SETTINGS_UPDATE",
                    target="settings",
                    detail="fields=" + ",".join(sorted(patch.keys())),
                )
            updated.pop("password_hash", None)
            self.send_json({"ok": True, "settings": updated})
            return

        if self.path == "/api/ai/test-webhook":
            if not self._require_perm(ctx, "settings:manage"):
                return
            s = load_settings()
            url = str(body.get("ai_webhook_url") or s.get("ai_webhook_url") or "").strip()
            key = str(body.get("ai_api_key") if "ai_api_key" in body else s.get("ai_api_key") or "").strip()
            ident = get_kitchen_identity()
            test_payload = {
                "event": "test_ping",
                "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "sppg_id": ident["sppg_id"],
                "kitchen_name": ident["kitchen_name"],
                "cameras": get_ai_cameras_catalog(),
            }
            ok, code, msg = dispatch_ai_webhook(url, test_payload, api_key=key)
            self.send_json(
                {"ok": ok, "status_code": code, "message": msg},
                HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST,
            )
            return

        if self.path == "/api/ai/events/clear":
            if not self._require_perm(ctx, "settings:manage"):
                return
            clear_ai_events()
            self.send_json({"ok": True})
            return

        if self.path == "/api/cameras/reconcile":
            if not self._require_perm(ctx, "cameras:manage"):
                return
            res = reconcile_camera_ips_by_mac(force=True)
            res["recent_log"] = load_reconcile_events(limit=15)
            self.send_json(res)
            return

        if self.path == "/api/network/nvr-units":
            if not self._require_perm(ctx, "cameras:manage"):
                return
            uname = re.sub(r"[^a-zA-Z0-9_-]", "_", str(body.get("name") or "").strip())
            uip = str(body.get("ip") or "").strip()
            umac = str(body.get("mac") or "").strip()
            uports = body.get("ports") if isinstance(body.get("ports"), list) else None
            if not uname or not uip:
                self.send_json({"ok": False, "error": "Nama unit NVR dan IP wajib diisi"}, HTTPStatus.BAD_REQUEST)
                return
            entry = _upsert_nvr_unit_in_suite_config(uname, uip, mac=umac, ports=uports)
            self._audit_event(ctx, "NVR_UNIT_UPSERT", target=uname, detail=f"ip={uip} mac={entry.get('mac','')}")
            self.send_json({"ok": True, "unit": entry})
            return

        if self.path.startswith("/api/ptz/"):
            if not self._require_perm(ctx, "ptz:control"):
                return
            name = urllib.parse.unquote(self.path[len("/api/ptz/"):]).strip()
            if not self._require_camera_access(ctx, name):
                return
            action = str(body.get("action", "")).strip().lower()
            self._audit_event(ctx, "PTZ_CONTROL", target=name, detail=f"action={action}")
            try:
                _, cfg = mtx_request("GET", f"/v3/config/paths/get/{urllib.parse.quote(name)}")
                src = cfg.get("source", "")
                if not src or src == "publisher":
                    cmd_src = cfg.get("runOnInit") or cfg.get("runOnDemand") or ""
                    m = re.search(r"rtsp://\S+", cmd_src)
                    src = m.group(0) if m else ""
                m_ip = re.search(r"rtsp://(?:([^:@/]+)(?::([^@/]*))?@)?([^:/]+)", src)
                if not m_ip:
                    self.send_json({"ok": False, "error": "IP kamera tidak ditemukan"}, HTTPStatus.BAD_REQUEST)
                    return
                cam_user = m_ip.group(1) or "admin"
                cam_pass = m_ip.group(2) or ""
                ip = m_ip.group(3)
                ok, msg = send_onvif_ptz(ip, action, username=cam_user, password=cam_pass)
                # Untuk klik singkat (step), otomatis stop setelah 0.45 detik jika tidak tahan tombol
                if ok and action in ("left", "right", "up", "down") and body.get("step", True):
                    threading.Timer(0.45, send_onvif_ptz, args=(ip, "stop"), kwargs={"username": cam_user, "password": cam_pass}).start()
                self.send_json({"ok": ok, "message": msg}, HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST)
            except Exception as e:
                self.send_json({"ok": False, "error": str(e)}, HTTPStatus.BAD_REQUEST)
            return

        if self.path == "/api/settings/test-telegram":
            if not self._require_perm(ctx, "settings:manage"):
                return
            tok = str(body.get("telegram_bot_token", "")).strip() or None
            cid = str(body.get("telegram_chat_id", "")).strip() or None
            ok, msg = send_telegram("[NVR SPPG] Tes notifikasi Telegram berhasil!", token=tok, chat_id=cid)
            self.send_json({"ok": ok, "message": msg}, HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST)
            return

        self.send_error(HTTPStatus.NOT_FOUND)

    def do_PUT(self):
        ctx = self.get_auth_context()
        if not ctx["authenticated"]:
            self.send_json({"ok": False, "error": "Unauthorized"}, HTTPStatus.UNAUTHORIZED)
            return
        if not self._check_csrf_protection():
            return

        length = int(self.headers.get("Content-Length", "0") or "0")
        if length > 0:
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                self.send_json({"ok": False, "error": "Payload JSON tidak valid"}, HTTPStatus.BAD_REQUEST)
                return
        else:
            body = {}

        if self.path.startswith("/api/users/"):
            target_u = urllib.parse.unquote(self.path[len("/api/users/"):]).strip()
            try:
                updated = upsert_user_account(ctx, body, target_username=target_u, is_create=False)
                self._audit_event(
                    ctx,
                    "USER_UPDATE",
                    target=updated["username"],
                    detail=f"role={updated['role']} enabled={updated['enabled']}",
                )
                self.send_json({"ok": True, "user": updated})
            except PermissionError as exc:
                self._audit_event(
                    ctx,
                    "PRIVILEGE_ESCALATION_BLOCKED",
                    target=_sanitize_username(target_u),
                    result="DENY",
                    detail=str(exc),
                )
                self.send_json({"ok": False, "error": str(exc)}, HTTPStatus.FORBIDDEN)
            except KeyError as exc:
                self.send_json({"ok": False, "error": str(exc)}, HTTPStatus.NOT_FOUND)
            except ValueError as exc:
                self.send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
            return

        if self.path.startswith("/api/cameras/"):
            if not self._require_perm(ctx, "cameras:manage"):
                return
            old_name = urllib.parse.unquote(self.path[len("/api/cameras/"):]).strip()
            new_name = re.sub(r"[^a-zA-Z0-9_-]", "_", body.get("name", old_name).strip())
            source = body.get("source", "").strip()
            if not new_name or not source.startswith("rtsp://"):
                self.send_json({"ok": False, "error": "Nama kamera dan URL rtsp:// wajib diisi"}, HTTPStatus.BAD_REQUEST)
                return
            try:
                # Hapus path lama lalu tambahkan baru agar proses ffmpeg restart dengan URL baru
                try:
                    mtx_request("DELETE", f"/v3/config/paths/delete/{urllib.parse.quote(old_name)}")
                except Exception:
                    pass
                mtx_request(
                    "POST",
                    f"/v3/config/paths/add/{urllib.parse.quote(new_name)}",
                    {"runOnInit": build_ffmpeg_cmd(source), "runOnInitRestart": True},
                )
                if old_name != new_name:
                    remove_camera_from_yml(old_name)
                save_camera_to_yml(new_name, source)
                self._audit_event(ctx, "CAMERA_UPDATE", target=new_name, detail=f"from={old_name}")
                self.send_json({"ok": True, "name": new_name})
            except Exception as e:
                self.send_json({"ok": False, "error": str(e)}, HTTPStatus.BAD_REQUEST)
            return

        self.send_error(HTTPStatus.NOT_FOUND)

    def do_DELETE(self):
        if self.path.startswith("/whep/"):
            self._proxy_whep_request("DELETE")
            return
        ctx = self.get_auth_context()
        if not ctx["authenticated"]:
            self.send_json({"ok": False, "error": "Unauthorized"}, HTTPStatus.UNAUTHORIZED)
            return
        if not self._check_csrf_protection():
            return

        if self.path.startswith("/api/users/"):
            target_u = urllib.parse.unquote(self.path[len("/api/users/"):]).strip()
            try:
                delete_user_account(ctx, target_u)
                clean_del = _sanitize_username(target_u)
                self._audit_event(ctx, "USER_DELETE", target=clean_del)
                self.send_json({"ok": True, "deleted": clean_del})
            except PermissionError as exc:
                self._audit_event(ctx, "PRIVILEGE_ESCALATION_BLOCKED", target=_sanitize_username(target_u), result="DENY", detail=str(exc))
                self.send_json({"ok": False, "error": str(exc)}, HTTPStatus.FORBIDDEN)
            except KeyError as exc:
                self.send_json({"ok": False, "error": str(exc)}, HTTPStatus.NOT_FOUND)
            except ValueError as exc:
                self.send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
            return

        if self.path.startswith("/api/cameras/"):
            if not self._require_perm(ctx, "cameras:manage"):
                return
            name = urllib.parse.unquote(self.path[len("/api/cameras/"):]).strip()
            try:
                mtx_request("DELETE", f"/v3/config/paths/delete/{urllib.parse.quote(name)}")
                remove_camera_from_yml(name)
                self._audit_event(ctx, "CAMERA_DELETE", target=name)
                self.send_json({"ok": True})
            except Exception as e:
                self.send_json({"ok": False, "error": str(e)}, HTTPStatus.BAD_REQUEST)
            return

        if self.path.startswith("/api/recordings/"):
            if not self._require_perm(ctx, "recordings:delete"):
                return
            rel = urllib.parse.unquote(self.path[len("/api/recordings/"):]).strip()
            rec_cam = rel.lstrip("/").split("/", 1)[0]
            if not self._require_camera_access(ctx, rec_cam):
                return
            file_path = resolve_recording_file(rel)
            if not file_path:
                self.send_json({"ok": False, "error": "File tidak ditemukan"}, HTTPStatus.NOT_FOUND)
                return
            try:
                file_path.unlink()
                self._audit_event(ctx, "RECORDING_DELETE", target=rel)
                self.send_json({"ok": True})
            except OSError as e:
                self.send_json({"ok": False, "error": str(e)}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return

        self.send_error(HTTPStatus.NOT_FOUND)

    def serve_cloud_video(self, entry: dict, head_only: bool = False):
        """Slice 3: Bounded HTTP 206 Range Proxy ke Google Drive API (Re-Check #4, #7, #15, #16, #20)."""
        global _CLOUD_ACTIVE_STREAMS
        cfg = get_cloud_archive_policy()
        total_size = int(entry.get("size") or 0)
        fid = str(entry.get("id") or "").strip()
        if not fid or total_size <= 0:
            self.send_error(HTTPStatus.NOT_FOUND, "Cloud metadata incomplete")
            return

        rng_hdr = self.headers.get("Range")
        has_range = bool(rng_hdr and str(rng_hdr).strip().lower().startswith("bytes="))
        if has_range:
            bounds = compute_bounded_byte_range(rng_hdr, total_size, cfg["max_range_chunk_bytes"])
            if bounds is None:
                self.send_error(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                return
            start, end = bounds
            chunk_len = (end - start) + 1
        else:
            start, end = 0, total_size - 1
            chunk_len = total_size

        if head_only:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Cache-Control", "private, no-transform")
            self.send_header("Content-Length", str(total_size))
            self.end_headers()
            return

        with _CLOUD_ACTIVE_STREAMS_LOCK:
            if _CLOUD_ACTIVE_STREAMS >= cfg["max_concurrent_cloud_streams"]:
                self.send_error(HTTPStatus.SERVICE_UNAVAILABLE, "Cloud playback stream limit reached")
                return
            _CLOUD_ACTIVE_STREAMS += 1

        try:
            token = get_rclone_drive_access_token(cfg["rclone_remote"])
            if not token:
                self.send_error(HTTPStatus.BAD_GATEWAY, "Google Drive OAuth token unavailable")
                return
            drive_url = f"https://www.googleapis.com/drive/v3/files/{urllib.parse.quote(fid)}?alt=media"
            def _open_drive(tok: str):
                hdrs = {"Authorization": f"Bearer {tok}"}
                if has_range:
                    hdrs["Range"] = f"bytes={start}-{end}"
                req = urllib.request.Request(drive_url, headers=hdrs, method="GET")
                return urllib.request.urlopen(req, timeout=15)

            try:
                upstream_ctx = _open_drive(token)
            except urllib.error.HTTPError as he:
                if he.code == 401 and shutil.which("rclone"):
                    subprocess.run([shutil.which("rclone"), "about", f"{cfg['rclone_remote']}:"], capture_output=True, timeout=15)
                    token2 = get_rclone_drive_access_token(cfg["rclone_remote"])
                    if not token2:
                        raise
                    upstream_ctx = _open_drive(token2)
                else:
                    raise

            with upstream_ctx as upstream:
                if has_range:
                    self.send_response(HTTPStatus.PARTIAL_CONTENT)
                    self.send_header("Content-Type", "video/mp4")
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Cache-Control", "private, no-transform")
                    self.send_header("Content-Range", f"bytes {start}-{end}/{total_size}")
                    self.send_header("Content-Length", str(chunk_len))
                else:
                    safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", str(entry.get("name") or f"{fid}.mp4"))
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "video/mp4")
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Cache-Control", "private, no-transform")
                    self.send_header("Content-Disposition", f'attachment; filename="{safe_name}"')
                    self.send_header("Content-Length", str(total_size))
                self.end_headers()
                remaining = chunk_len
                while remaining > 0:
                    buf = upstream.read(min(65_536, remaining))
                    if not buf:
                        break
                    self.wfile.write(buf)
                    remaining -= len(buf)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:
            try:
                self.send_error(HTTPStatus.BAD_GATEWAY, f"Cloud stream error: {exc}")
            except Exception:
                pass
        finally:
            with _CLOUD_ACTIVE_STREAMS_LOCK:
                _CLOUD_ACTIVE_STREAMS = max(0, _CLOUD_ACTIVE_STREAMS - 1)

    def serve_video_file(self, file_path: Path):
        file_size = file_path.stat().st_size
        range_header = self.headers.get("Range")
        start, end = 0, file_size - 1
        status = HTTPStatus.OK

        if range_header and range_header.startswith("bytes="):
            parts = range_header.replace("bytes=", "").split("-")
            if parts[0]:
                start = int(parts[0])
            if len(parts) > 1 and parts[1]:
                end = int(parts[1])
            end = min(end, file_size - 1)
            status = HTTPStatus.PARTIAL_CONTENT

        length = end - start + 1
        self.send_response(status)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if status == HTTPStatus.PARTIAL_CONTENT:
            self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
        self.end_headers()

        with file_path.open("rb") as f:
            f.seek(start)
            remaining = length
            while remaining > 0:
                chunk = f.read(min(65536, remaining))
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except BrokenPipeError:
                    break
                remaining -= len(chunk)


if __name__ == "__main__":
    load_sessions()
    get_system_health()
    threading.Thread(target=disk_cleanup_worker, daemon=True).start()
    threading.Thread(target=camera_watchdog_worker, daemon=True).start()
    threading.Thread(target=snapshot_scheduler_worker, daemon=True).start()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), NVRHandler)
    print(f"Web NVR berjalan di http://0.0.0.0:{PORT} (Auto-Cleanup >= {MAX_DISK_PERCENT}%)", flush=True)
    server.serve_forever()
