"""BGN NVR Suite — 1-Click Installer & Diagnostics Web Wizard (Ubuntu & Windows)."""
import asyncio
import getpass
import hashlib
import io
import json
import os
import platform
import re
import select
import shlex
import shutil
import socket
import sqlite3
import subprocess
import tempfile
import time
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any

import psutil
from fastapi import Body, FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.templating import Jinja2Templates

from wizard.ai_readiness import audit_cameras_batch, get_ai_readiness_policy
from wizard.network_resilience import (
    apply_mikrotik_dhcp_reservations,
    build_dhcp_reservation_entries,
    detect_gateway_router,
    format_dhcp_reservation_csv,
)
from wizard.db import (
    DEFAULT_DB_PATH,
    export_inventory_index,
    get_kitchen_full,
    init_db,
    list_kitchens,
    load_policy,
    seed_Demo Site B_if_empty,
    update_handover_proof,
    update_payment_status,
    upsert_kitchen,
)
from wizard.doc_engine import (
    generate_kitchen_documents,
    render_handover_html,
    render_invoice_html,
)
from wizard.onvif_discover import discover_all_cameras
from wizard.pricing_engine import (
    calculate_invoice_pricing,
    get_professional_pricing_config,
)
from wizard.storage_manager import (
    build_storage_action_plan,
    enroll_overflow_directory,
    scan_storage_pool,
)

BASE_DIR = Path(__file__).resolve().parent.parent
TEMPLATES = Jinja2Templates(directory=str(Path(__file__).resolve().parent / "templates"))

app = FastAPI(title="BGN NVR Suite — 1-Click Installer")

# Opt-in SSO guard (`wizard_protect_lan` in nvr-web/settings.json). Default OFF for backward compatibility.
_WIZARD_SSO_ALLOWED_ROLES = frozenset({"teknisi", "mitra"})


def _wizard_load_json_dict(path: Path) -> dict[str, Any]:
    try:
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


def _wizard_sso_protection_enabled() -> bool:
    nvr_dir = BASE_DIR / "nvr-web"
    st = _wizard_load_json_dict(nvr_dir / "settings.json")
    return bool(st.get("wizard_protect_lan", False))


def _wizard_sso_session_valid(token: str | None) -> bool:
    tok = str(token or "").strip()
    if not tok:
        return False
    nvr_dir = BASE_DIR / "nvr-web"
    sessions = _wizard_load_json_dict(nvr_dir / "sessions.json")
    entry = sessions.get(tok)
    now = time.time()
    if isinstance(entry, (int, float)):
        if float(entry) <= now:
            return False
        sess_user, sess_role = "admin", "teknisi"
    elif isinstance(entry, dict):
        try:
            exp = float(entry.get("exp", 0))
        except (TypeError, ValueError):
            return False
        if exp <= now:
            return False
        sess_user = str(entry.get("user") or "admin").strip().lower()
        sess_role = str(entry.get("role") or "teknisi").strip().lower()
    else:
        return False
    if sess_role == "admin":
        sess_role = "teknisi"
    if sess_role not in _WIZARD_SSO_ALLOWED_ROLES:
        return False
    # Authoritative check against users.json when present (disabled/expired/role changed).
    users_file = nvr_dir / "users.json"
    if users_file.is_file():
        store = _wizard_load_json_dict(users_file)
        users = store.get("users") if isinstance(store.get("users"), dict) else {}
        rec = users.get(sess_user)
        if not isinstance(rec, dict):
            return False
        if not bool(rec.get("enabled", True)):
            return False
        rec_role = str(rec.get("role") or "").strip().lower()
        if rec_role == "admin":
            rec_role = "teknisi"
        if rec_role not in _WIZARD_SSO_ALLOWED_ROLES or rec_role != sess_role:
            return False
        valid_until = str(rec.get("valid_until") or "").strip()[:10]
        if valid_until and valid_until < datetime.now().strftime("%Y-%m-%d"):
            return False
    return True


def _wizard_sso_unauthorized(request: Request) -> Response:
    if request.url.path.startswith("/api/"):
        return JSONResponse(
            {
                "ok": False,
                "error": "SSO login NVR diperlukan: gunakan akun role Teknisi atau Mitra yang aktif di NVR Web (:8080)",
            },
            status_code=401,
        )
    return HTMLResponse(
        """<!doctype html>
<html lang="id"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>401 — SSO NVR Diperlukan</title>
<style>body{font-family:system-ui,-apple-system,sans-serif;background:#0b1020;color:#e6edf7;display:flex;min-height:100vh;align-items:center;justify-content:center;margin:0;padding:20px}
.card{max-width:540px;background:#121a2d;border:1px solid #2a3854;border-radius:14px;padding:24px;line-height:1.6;box-shadow:0 18px 48px rgba(0,0,0,.35)}
h1{font-size:1.2rem;margin:0 0 10px}p{color:#9fb0cc;font-size:.92rem;margin:8px 0}
a.btn{display:inline-block;margin-top:14px;padding:9px 14px;border-radius:9px;background:#2563eb;color:#fff;text-decoration:none;font-weight:700}
code{background:#0b1020;padding:1px 5px;border-radius:5px}</style></head>
<body><div class="card"><h1>🔐 401 — SSO NVR Diperlukan</h1>
<p>Proteksi Akses Setup Wizard (<code>wizard_protect_lan</code>) sedang aktif di perangkat ini. Halaman &amp; API Setup Wizard hanya dapat dibuka memakai sesi login NVR Web dengan role <b>Teknisi</b> atau <b>Mitra</b> yang masih aktif.</p>
<p>Masuk terlebih dahulu di NVR Web (<code>:8080</code>), lalu muat ulang halaman ini. Probe kesiapan <code>/api/diagnostics</code> tetap dapat diakses publik untuk installer.</p>
<a class="btn" id="nvr-link" href="http://localhost:8080/">Buka NVR Web (:8080)</a></div>
<script>(function(){try{var l=document.getElementById('nvr-link');if(l){l.href=location.protocol+'//'+location.hostname+':8080/';}}catch(e){}})();</script>
</body></html>""",
        status_code=401,
    )


@app.middleware("http")
async def wizard_sso_guard(request: Request, call_next):
    """Enforce opt-in SSO (teknisi/mitra session cookie) while keeping /api/diagnostics public."""
    if request.url.path == "/api/diagnostics" and request.method in ("GET", "HEAD", "OPTIONS"):
        return await call_next(request)
    if _wizard_sso_protection_enabled():
        if not _wizard_sso_session_valid(request.cookies.get("nvr_session")):
            return _wizard_sso_unauthorized(request)
    return await call_next(request)


def _check_port(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.2)
        return s.connect_ex(("127.0.0.1", port)) == 0


def _detect_local_ip() -> str:
    """Detect active LAN IPv4 address without sending external traffic."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            ip = s.getsockname()[0]
            if len(ip.split(".")) == 4 and not ip.startswith("127."):
                return ip
    except OSError:
        pass
    return ""


def _detect_local_subnet() -> str:
    """Detect active IPv4 /24 subnet prefix (e.g., 192.168.100) without sending external traffic."""
    ip = _detect_local_ip()
    if ip:
        return ".".join(ip.split(".")[:3])
    return "192.168.1"


def _disk_gb(path_str: str) -> tuple[float, float]:
    """Return (total_gb, free_gb) for path or its nearest existing parent, or (0.0, 0.0)."""
    if not path_str:
        return 0.0, 0.0
    p = Path(path_str)
    while not p.exists() and p.parent != p:
        p = p.parent
    try:
        u = psutil.disk_usage(str(p))
        return round(u.total / (1024**3), 1), round(u.free / (1024**3), 1)
    except OSError:
        return 0.0, 0.0


def collect_live_kitchen_telemetry(
    record_dir: str = "/mnt/data/rekaman_cctv",
    overflow_dirs: list[str] | None = None,
) -> dict[str, Any]:
    """Safely auto-collect local OS, CPU/RAM, LAN/gateway, Tailscale VPN, ONVIF Agent & disk telemetry."""
    tel: dict[str, Any] = {}
    try:
        hn = socket.gethostname().strip()
        if hn:
            tel["hostname"] = hn
    except OSError:
        pass

    os_pretty = f"{platform.system()} {platform.release()}"
    if platform.system() == "Linux":
        try:
            os_rel = Path("/etc/os-release").read_text(encoding="utf-8", errors="ignore")
            m = re.search(r'^PRETTY_NAME="?([^"\n]+)"?', os_rel, re.MULTILINE)
            if m:
                os_pretty = m.group(1).strip()
        except OSError:
            pass
    tel["os_name"] = os_pretty

    try:
        usr = os.environ.get("SUDO_USER") or os.environ.get("USER") or getpass.getuser()
        if usr:
            tel["os_user"] = usr
    except Exception:
        pass

    try:
        mem = psutil.virtual_memory()
        tel["ram_total_gb"] = round(mem.total / (1024**3), 2)
    except Exception:
        pass

    cpu_model = ""
    if platform.system() == "Linux":
        try:
            cpuinfo = Path("/proc/cpuinfo").read_text(encoding="utf-8", errors="ignore")
            m = re.search(r"^model name\s*:\s*(.+)$", cpuinfo, re.MULTILINE)
            if m:
                cpu_model = re.sub(r"\s+", " ", m.group(1)).strip()
        except OSError:
            pass
    cores = psutil.cpu_count(logical=True) or 1
    tel["cpu_info"] = f"{cpu_model} ({cores} vCPU)" if cpu_model else f"{platform.machine()} ({cores} vCPU)"

    local_ip = _detect_local_ip()
    if local_ip:
        tel["local_ip"] = local_ip
        tel["subnet_cidr"] = ".".join(local_ip.split(".")[:3]) + ".0/24"

    if platform.system() == "Linux":
        try:
            r = subprocess.run(["ip", "route", "show", "default"], capture_output=True, text=True, timeout=2)
            m_gw = re.search(r"default\s+via\s+(\d+\.\d+\.\d+\.\d+)\s+dev\s+(\S+)", r.stdout or "")
            if m_gw:
                gw_ip, iface = m_gw.group(1), m_gw.group(2)
                tel["gateway_ip"] = gw_ip
                tel["wifi_iface"] = iface
                try:
                    arp_txt = Path("/proc/net/arp").read_text(encoding="utf-8", errors="ignore")
                    for line in arp_txt.splitlines()[1:]:
                        parts = line.split()
                        if len(parts) >= 4 and parts[0] == gw_ip and parts[3] != "00:00:00:00:00:00":
                            tel["gateway_mac"] = parts[3].lower()
                            break
                except OSError:
                    pass
        except Exception:
            pass

    ts_bin = shutil.which("tailscale")
    if ts_bin:
        try:
            r = subprocess.run([ts_bin, "status", "--json"], capture_output=True, text=True, timeout=2)
            if r.returncode == 0 and r.stdout.strip():
                ts_data = json.loads(r.stdout)
                self_node = ts_data.get("Self") or {}
                ts_ips = [ip for ip in (self_node.get("TailscaleIPs") or []) if ":" not in str(ip)]
                if ts_ips:
                    tel["vpn_ip"] = str(ts_ips[0])
                if self_node.get("HostName"):
                    tel["vpn_node"] = str(self_node["HostName"])
        except Exception:
            pass

    agent_dev = Path("/var/lib/onvif-agent/device.json")
    try:
        if agent_dev.is_file():
            ad = json.loads(agent_dev.read_text(encoding="utf-8", errors="ignore"))
            if ad.get("device_id") or ad.get("id"):
                tel["agent_device_id"] = str(ad.get("device_id") or ad.get("id"))
            if ad.get("status"):
                tel["agent_status"] = str(ad["status"]).upper()
            if ad.get("version"):
                tel["agent_version"] = str(ad["version"])
    except (OSError, ValueError):
        pass

    root_tot, root_free = _disk_gb("/")
    if root_tot > 0:
        tel["root_total_gb"] = root_tot
        tel["root_free_gb"] = root_free

    t1_tot, t1_free = _disk_gb(record_dir)
    if t1_tot > 0:
        tel["tier1_total_gb"] = t1_tot
        tel["tier1_free_gb"] = t1_free

    for ov in (overflow_dirs or []):
        ov_p = Path(ov)
        if ov_p.exists():
            t2_tot, t2_free = _disk_gb(str(ov_p))
            if t2_tot > 0:
                tel["tier2_path"] = str(ov_p)
                tel["tier2_total_gb"] = t2_tot
                tel["tier2_free_gb"] = t2_free
                break

    return tel


def _merge_telemetry_for_upsert(
    sppg_id: str,
    payload: dict[str, Any],
    record_dir: str,
    overflow_dirs: list[str] | None = None,
    db_path: Path | None = None,
) -> dict[str, Any]:
    """Populate missing or local-host live telemetry fields without clobbering remote kitchen records."""
    existing = get_kitchen_full(sppg_id, db_path=db_path)
    active_cfg = _load_active_nvr_config()
    is_local_kitchen = existing is None or str(active_cfg.get("sppg_id", "")).strip().upper() == sppg_id.strip().upper()
    if not is_local_kitchen:
        return payload
    tel = collect_live_kitchen_telemetry(record_dir=record_dir, overflow_dirs=overflow_dirs)
    merged = dict(payload)
    for k, v in tel.items():
        if k in merged and merged[k] not in (None, "", 0, 0.0):
            continue
        if v not in (None, "", 0, 0.0):
            merged[k] = v
    return merged


def bootstrap_kitchen_db(
    db_path: Path | None = None,
    config_path: Path | None = None,
) -> dict[str, Any]:
    """Initialize SQLite cleanly on startup without leaking sample kitchen records to new deployments."""
    resolved_db = init_db(db_path)
    if os.environ.get("BGN_SEED_SAMPLE", "").strip() == "1":
        seeded = seed_Demo Site B_if_empty(resolved_db)
        return {"db_path": str(resolved_db), "seeded_sample": bool(seeded), "synced_from_config": False}

    if list_kitchens(resolved_db):
        return {"db_path": str(resolved_db), "seeded_sample": False, "synced_from_config": False}

    cfg_file = config_path or (BASE_DIR / "nvr_config.json")
    if cfg_file.is_file():
        try:
            cfg = json.loads(cfg_file.read_text(encoding="utf-8"))
            sppg_id = str(cfg.get("sppg_id") or "").strip().upper()
            if sppg_id:
                rec_dir = str(cfg.get("record_dir") or "/mnt/data/rekaman_cctv")
                ov_dirs = [str(x) for x in (cfg.get("overflow_dirs") or []) if str(x).strip()]
                base_payload: dict[str, Any] = {
                    "sppg_id": sppg_id,
                    "kitchen_name": str(cfg.get("kitchen_name") or f"SPPG {sppg_id}").strip(),
                    "ka_sppg": str(cfg.get("ka_sppg") or "").strip(),
                    "ka_sppg_email": str(cfg.get("email") or "").strip(),
                    "owner_name": str(cfg.get("owner_name") or "").strip(),
                    "tier1_path": rec_dir,
                    "cameras": cfg.get("cameras") or None,
                }
                tel = collect_live_kitchen_telemetry(record_dir=rec_dir, overflow_dirs=ov_dirs)
                for k, v in tel.items():
                    if k not in base_payload and v not in (None, "", 0, 0.0):
                        base_payload[k] = v
                upsert_kitchen(base_payload, db_path=resolved_db)
                return {"db_path": str(resolved_db), "seeded_sample": False, "synced_from_config": True}
        except Exception:
            pass
    return {"db_path": str(resolved_db), "seeded_sample": False, "synced_from_config": False}


def get_system_diagnostics() -> dict[str, Any]:
    """Collect OS, CPU, RAM, Disk partitions, and key NVR/BGN ports."""
    mem = psutil.virtual_memory()
    disks = []
    for part in psutil.disk_partitions(all=False):
        if part.fstype in ("squashfs", "tmpfs", "devtmpfs", "overlay"):
            continue
        try:
            usage = psutil.disk_usage(part.mountpoint)
            disks.append({
                "device": part.device,
                "mountpoint": part.mountpoint,
                "fstype": part.fstype,
                "total_gb": round(usage.total / (1024**3), 1),
                "free_gb": round(usage.free / (1024**3), 1),
                "percent": usage.percent,
            })
        except PermissionError:
            continue

    ports = {p: _check_port(p) for p in (22, 8080, 8554, 8888, 8889, 9997)}
    return {
        "os": f"{platform.system()} {platform.release()}",
        "arch": platform.machine(),
        "cpu_cores": psutil.cpu_count(logical=True),
        "ram_total_gb": round(mem.total / (1024**3), 2),
        "ram_free_gb": round(mem.available / (1024**3), 2),
        "ram_percent": mem.percent,
        "disks": disks,
        "ports": ports,
        "detected_subnet": _detect_local_subnet(),
        "tailscale_installed": shutil.which("tailscale") is not None,
        "ffmpeg_installed": shutil.which("ffmpeg") is not None,
    }


def _should_use_native_rtsp(cam: dict[str, Any], policy: dict[str, Any]) -> bool:
    """Use zero-ffmpeg native MediaMTX Go RTSP for standard brands (Hikvision/Dahua/Ezviz/Tapo/ONVIF).

    V380/V360 cameras emit non-standard AAC audio tracks that trigger MediaMTX timeouts unless filtered
    through `ffmpeg -allowed_media_types video`, so V380/unknown brands always keep the battle-tested FFmpeg relay.
    """
    st = policy.get("streaming") or {}
    if not st.get("native_rtsp_for_standard_brands", True):
        return False
    if cam.get("force_ffmpeg"):
        return False
    brand = str(cam.get("brand") or "").strip().lower()
    url = str(cam.get("main_url") or "").strip().lower()
    if not brand or "v380" in brand or "v360" in brand or "/live/ch00_" in url:
        return False
    allowed = [str(b).strip().lower() for b in (st.get("standard_native_brands") or []) if str(b).strip()]
    return any(tok in brand for tok in allowed)


def generate_mediamtx_yml(
    cameras: list[dict[str, Any]],
    record_dir: str,
    record_profile: str = "sub",
    policy_path: Path | None = None,
) -> str:
    """Generate Hybrid dual-stream MediaMTX YAML (Smart Native RTSP for standard brands, anti-V380 FFmpeg for V380)."""
    policy = load_policy(policy_path)
    nd = policy["nvr_defaults"]
    max_prio = int(nd["max_priority_cameras"])
    seg_dur = str(nd["record_segment_duration"])
    del_after = str(nd["record_delete_after"])
    close_after = str(nd["ondemand_close_after"])

    lines = [
        "logLevel: warn",
        "logDestinations: [stdout]",
        "api: yes",
        "apiAddress: 127.0.0.1:9997",
        "rtsp: yes",
        "rtspAddress: :8554",
        "hls: yes",
        "hlsAddress: :8888",
        "webrtc: yes",
        "webrtcAddress: :8889",
        "",
        "pathDefaults:",
        "  record: yes",
        f"  recordPath: {record_dir}/%path/%Y-%m-%d_%H-%M-%S",
        "  recordFormat: fmp4",
        "  recordPartDuration: 1s",
        f"  recordSegmentDuration: {seg_dur}",
        f"  recordDeleteAfter: {del_after}",
        "",
        "paths:",
    ]
    prio_assigned = 0
    for cam in cameras:
        name = cam["name"]
        main_url = cam["main_url"]
        sub_url = cam.get("sub_url")
        main_url = re.sub(r"rtsp://([^/:@]+)@", r"rtsp://\1:@", main_url)
        sub_url = re.sub(r"rtsp://([^/:@]+)@", r"rtsp://\1:@", sub_url) if sub_url else ""
        rec_url = sub_url if (record_profile == "sub" and sub_url) else main_url
        use_native = _should_use_native_rtsp(cam, policy)

        want_prio = bool(cam.get("priority", prio_assigned < max_prio))
        is_prio = want_prio and prio_assigned < max_prio
        if is_prio:
            prio_assigned += 1

        if use_native:
            if is_prio:
                lines.extend([
                    f"  {name}:",
                    f"    source: {rec_url}",
                    "    rtspTransport: tcp",
                    "    sourceOnDemand: no",
                    "    record: yes",
                ])
            else:
                lines.extend([
                    f"  {name}:",
                    f"    source: {rec_url}",
                    "    rtspTransport: tcp",
                    "    sourceOnDemand: yes",
                    f"    sourceOnDemandCloseAfter: {close_after}",
                    "    record: yes",
                ])
        else:
            primary_cmd = (
                f"ffmpeg -nostdin -hide_banner -nostats -loglevel fatal -allowed_media_types video "
                f"-rtsp_transport tcp -timeout 10000000 -i {rec_url} "
                f"-c:v copy -c:a aac -b:a 32k -f rtsp rtsp://127.0.0.1:$RTSP_PORT/$MTX_PATH"
            )
            if is_prio:
                lines.extend([
                    f"  {name}:",
                    f"    runOnInit: {primary_cmd}",
                    "    runOnInitRestart: yes",
                    "    record: yes",
                ])
            else:
                lines.extend([
                    f"  {name}:",
                    f"    runOnDemand: {primary_cmd}",
                    "    runOnDemandRestart: yes",
                    f"    runOnDemandCloseAfter: {close_after}",
                    "    record: yes",
                ])

        if use_native and sub_url:
            lines.extend([
                f"  {name}_sub:",
                "    record: no",
                f"    source: {sub_url}",
                "    rtspTransport: tcp",
                "    sourceOnDemand: yes",
                f"    sourceOnDemandCloseAfter: {close_after}",
            ])
        else:
            sub_cmd = (
                f"ffmpeg -nostdin -hide_banner -nostats -loglevel fatal -allowed_media_types video "
                f"-rtsp_transport tcp -timeout 10000000 -i {sub_url} "
                f"-c:v copy -c:a aac -b:a 32k -f rtsp rtsp://127.0.0.1:$RTSP_PORT/$MTX_PATH"
                if sub_url
                else (
                    f"ffmpeg -nostdin -hide_banner -nostats -loglevel fatal -allowed_media_types video "
                    f"-rtsp_transport tcp -timeout 10000000 -i {main_url} "
                    f"-vf scale=640:-2 -r 10 -c:v libx264 -preset ultrafast -b:v 350k -maxrate 450k -bufsize 900k -an "
                    f"-f rtsp rtsp://127.0.0.1:$RTSP_PORT/$MTX_PATH"
                )
            )
            lines.extend([
                f"  {name}_sub:",
                "    record: no",
                f"    runOnDemand: {sub_cmd}",
                "    runOnDemandRestart: yes",
                f"    runOnDemandCloseAfter: {close_after}",
            ])
    return "\n".join(lines) + "\n"


def _resolve_active_sppg_id(sppg_id: str | None = None) -> str:
    if sppg_id and sppg_id.strip():
        return sppg_id.strip().upper()
    cfg_path = BASE_DIR / "nvr_config.json"
    if cfg_path.exists():
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            if cfg.get("sppg_id"):
                return str(cfg["sppg_id"]).strip().upper()
        except Exception:
            pass
    kitchens = list_kitchens()
    if kitchens:
        return kitchens[-1]["sppg_id"]
    return ""


def _load_active_nvr_config() -> dict[str, Any]:
    cfg_path = BASE_DIR / "nvr_config.json"
    if cfg_path.exists():
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {}


@app.get("/", response_class=HTMLResponse)
async def home(request: Request) -> HTMLResponse:
    policy = load_policy()
    active_cfg = _load_active_nvr_config()
    kitchens = list_kitchens()
    active_cam_cnt = len(active_cfg.get("cameras") or [])
    if not active_cam_cnt and kitchens:
        active_cam_cnt = int(kitchens[-1].get("camera_count") or 0)
    return TEMPLATES.TemplateResponse(
        request,
        "index.html",
        {
            "diag": get_system_diagnostics(),
            "kitchens": kitchens,
            "storage": scan_storage_pool(),
            "active_cfg": active_cfg,
            "active_camera_count": active_cam_cnt or 12,
            "default_price": int(policy["pricing"]["paket_borongan_idr"]),
            "pricing_cfg": get_professional_pricing_config(),
            "bgn_zones": get_ai_readiness_policy().get("bgn_zones", []),
        },
    )


@app.get("/api/ai/zones")
async def api_ai_zones() -> JSONResponse:
    """Return official 10 mandatory BGN kitchen zones & AI readiness thresholds from policy_state.json."""
    pol = get_ai_readiness_policy()
    return JSONResponse({"ok": True, **pol})


@app.post("/api/ai/audit-cameras")
async def api_ai_audit_cameras(payload: dict[str, Any] = Body(...)) -> JSONResponse:
    """Opt-in AI-Readiness pre-flight check (HD res, FPS, keyframe latency, brightness & blur) — zero GPU."""
    cameras = payload.get("cameras")
    if not isinstance(cameras, list):
        raise HTTPException(status_code=400, detail="cameras harus berupa daftar kamera JSON")
    res = await asyncio.to_thread(audit_cameras_batch, cameras)
    return JSONResponse(res)


@app.get("/api/pricing/calculate")
async def api_pricing_calculate(
    mode: str = Query(default="indonesia_pro"),
    camera_count: int = Query(default=12, ge=0, le=128),
    region_code: str = Query(default=""),
    manual_subtotal_idr: int | None = Query(default=None),
    discount_type: str = Query(default="idr"),
    discount_value: float = Query(default=0.0, ge=0.0),
    discount_label: str = Query(default=""),
    termin1: bool = Query(default=False),
    show_benchmark_note: bool = Query(default=False),
) -> JSONResponse:
    """Compute transparent Indonesian professional or manual invoice pricing with discount guardrails."""
    result = calculate_invoice_pricing(
        mode=mode,
        camera_count=camera_count,
        region_code=region_code,
        manual_subtotal_idr=manual_subtotal_idr,
        discount_type=discount_type,
        discount_value=discount_value,
        discount_label=discount_label,
        termin1=termin1,
        show_benchmark_note=show_benchmark_note,
    )
    return JSONResponse({"ok": True, **result})


@app.get("/handover", response_class=HTMLResponse)
async def handover_report(sppg_id: str | None = Query(default=None)) -> HTMLResponse:
    target_id = _resolve_active_sppg_id(sppg_id)
    kitchen = get_kitchen_full(target_id)
    if not kitchen:
        raise HTTPException(status_code=404, detail=f"Data dapur '{target_id}' tidak ditemukan")
    return HTMLResponse(render_handover_html(kitchen))


@app.get("/invoice", response_class=HTMLResponse)
async def invoice_report(sppg_id: str | None = Query(default=None)) -> HTMLResponse:
    target_id = _resolve_active_sppg_id(sppg_id)
    kitchen = get_kitchen_full(target_id)
    if not kitchen:
        raise HTTPException(status_code=404, detail=f"Data dapur '{target_id}' tidak ditemukan")
    return HTMLResponse(render_invoice_html(kitchen))


@app.get("/audit", response_class=HTMLResponse)
async def audit_page() -> HTMLResponse:
    p = Path(__file__).resolve().parent / "templates" / "audit.html"
    return HTMLResponse(p.read_text(encoding="utf-8"))


@app.post("/api/audit/run")
async def api_audit_run(payload: dict) -> JSONResponse:
    from wizard.audit_engine import run_automated_audit
    kitchen_name = str(payload.get("kitchen_name", "Calon Dapur SPPG")).strip() or "Calon Dapur SPPG"
    location = str(payload.get("location", "Kalimantan Utara")).strip() or "Kalimantan Utara"
    locked_cnt = max(0, int(payload.get("locked_manual_count", 0) or 0))
    res = await asyncio.to_thread(run_automated_audit, kitchen_name, location, locked_cnt)
    return JSONResponse(res)


@app.post("/api/audit/export-pdf")
async def api_audit_export_pdf(payload: dict) -> Response:
    from wizard.audit_engine import export_audit_pdf
    pdf_bytes = await asyncio.to_thread(export_audit_pdf, payload)
    safe_name = re.sub(r"[^a-zA-Z0-9_-]+", "_", str(payload.get("kitchen_name", "SPPG"))).strip("_") or "SPPG"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="Laporan_Audit_Kesiapan_SIPGN_{safe_name}.pdf"'},
    )


@app.get("/api/kitchens")
async def api_list_kitchens() -> JSONResponse:
    kitchens = list_kitchens()
    return JSONResponse({"count": len(kitchens), "kitchens": kitchens})


@app.get("/api/kitchens/{sppg_id}")
async def api_get_kitchen(sppg_id: str) -> JSONResponse:
    kitchen = get_kitchen_full(sppg_id)
    if not kitchen:
        raise HTTPException(status_code=404, detail=f"Dapur '{sppg_id}' tidak ditemukan")
    return JSONResponse(kitchen)


@app.post("/api/kitchens")
async def api_upsert_kitchen(payload: dict[str, Any] = Body(...)) -> JSONResponse:
    if not payload.get("sppg_id"):
        raise HTTPException(status_code=400, detail="sppg_id wajib diisi")
    kitchen = upsert_kitchen(payload)
    export_inventory_index()
    return JSONResponse({"ok": True, "kitchen": kitchen})


@app.patch("/api/kitchens/{sppg_id}/payment")
async def api_update_payment(sppg_id: str, payload: dict[str, Any] = Body(...)) -> JSONResponse:
    status = str(payload.get("payment_status") or "").strip()
    if not status:
        raise HTTPException(status_code=400, detail="payment_status wajib diisi")
    if not update_payment_status(sppg_id, status):
        raise HTTPException(status_code=404, detail=f"Dapur '{sppg_id}' tidak ditemukan")
    result = await asyncio.to_thread(generate_kitchen_documents, sppg_id)
    return JSONResponse({"ok": True, "payment_status": status, "docs": result})


@app.get("/api/diagnostics")
async def api_diagnostics() -> JSONResponse:
    return JSONResponse(get_system_diagnostics())


@app.get("/api/storage/scan")
async def api_storage_scan(
    camera_count: int = Query(default=12, ge=1, le=64),
    priority_count: int = Query(default=8, ge=0, le=32),
    stream_profile: str = Query(default="main"),
) -> JSONResponse:
    """Smart scan of mounted, unmounted, unformatted, and unallocated storage pools."""
    data = await asyncio.to_thread(
        scan_storage_pool,
        camera_count=camera_count,
        priority_count=priority_count,
        stream_profile=stream_profile,
    )
    return JSONResponse(data)


@app.post("/api/storage/plan")
async def api_storage_plan(payload: dict[str, Any] = Body(...)) -> JSONResponse:
    """Generate dry-run safety plan before mounting/formatting/enrolling any storage pool."""
    action = str(payload.get("action") or "").strip()
    target = str(payload.get("target") or "").strip()
    mountpoint = str(payload.get("mountpoint") or "").strip()
    fstype = str(payload.get("fstype") or "ext4").strip()
    label = str(payload.get("label") or "bgn-overflow").strip()
    start_bytes = payload.get("start_bytes")
    end_bytes = payload.get("end_bytes")
    plan = build_storage_action_plan(
        action=action,
        target=target,
        mountpoint=mountpoint,
        fstype=fstype,
        label=label,
        start_bytes=start_bytes,
        end_bytes=end_bytes,
    )
    return JSONResponse(plan, status_code=200 if plan.get("ok") else 400)


@app.post("/api/storage/enroll")
async def api_storage_enroll(payload: dict[str, Any] = Body(...)) -> JSONResponse:
    """Non-destructively enroll an already-mounted directory as Tier 2+ Overflow pool."""
    directory = str(payload.get("directory") or "").strip()
    if not directory:
        raise HTTPException(status_code=400, detail="directory wajib diisi")
    res = await asyncio.to_thread(enroll_overflow_directory, directory)
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("error", "Gagal mendaftarkan pool"))
    return JSONResponse(res)


@app.post("/api/storage/provision")
async def api_storage_provision(payload: dict[str, Any] = Body(...)) -> JSONResponse:
    """Execute a strictly confirmed storage plan (rejects protected OS/EFI/Swap devices)."""
    action = str(payload.get("action") or "").strip()
    target = str(payload.get("target") or "").strip()
    confirm = bool(payload.get("confirm", False))
    confirm_target = str(payload.get("confirm_target") or "").strip()

    if not confirm or confirm_target != target:
        raise HTTPException(
            status_code=400,
            detail="Konfirmasi eksplisit wajib dikirim (confirm=true & confirm_target cocok dengan target).",
        )

    # Guardrail: verify target is NOT a protected system partition
    scan = await asyncio.to_thread(scan_storage_pool)
    for prot in scan.get("protected", []):
        if prot.get("device") == target or (prot.get("mountpoint") and prot.get("mountpoint") == target):
            raise HTTPException(status_code=403, detail=f"DITOLAK: {target} adalah partisi sistem/OS yang dilindungi!")

    if action == "enroll_dir":
        res = await asyncio.to_thread(enroll_overflow_directory, target)
        return JSONResponse(res, status_code=200 if res.get("ok") else 400)

    plan = build_storage_action_plan(
        action=action,
        target=target,
        mountpoint=str(payload.get("mountpoint") or ""),
        fstype=str(payload.get("fstype") or "ext4"),
        label=str(payload.get("label") or "bgn-overflow"),
        start_bytes=payload.get("start_bytes"),
        end_bytes=payload.get("end_bytes"),
    )
    if not plan.get("ok"):
        raise HTTPException(status_code=400, detail=plan.get("error") or plan.get("summary"))

    script = "set -e\n" + "\n".join(plan["commands"])
    res = await asyncio.to_thread(
        subprocess.run,
        ["bash", "-c", script],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if res.returncode != 0:
        return JSONResponse({"ok": False, "plan": plan, "output": (res.stdout + res.stderr)[-1200:]}, status_code=500)

    enrolled = None
    if plan.get("overflow_dir") and Path(plan["overflow_dir"]).exists():
        enrolled = enroll_overflow_directory(plan["overflow_dir"])
    return JSONResponse({"ok": True, "plan": plan, "enrolled": enrolled, "output": (res.stdout + res.stderr)[-800:]})


@app.post("/api/discover")
async def api_discover(
    subnet: str = Form("192.168.1"),
    cam_user: str = Form("admin"),
    cam_pass: str = Form(""),
) -> JSONResponse:
    cameras = await asyncio.to_thread(
        discover_all_cameras,
        subnet_prefix=subnet.strip(),
        user=cam_user.strip(),
        password=cam_pass,
    )
    return JSONResponse({"count": len(cameras), "cameras": cameras})


@app.get("/api/network/router")
async def api_network_router() -> JSONResponse:
    """Optional Layer-2 router detection + copy-ready DHCP reservation table."""
    router = await asyncio.to_thread(detect_gateway_router)
    cfg = _load_active_nvr_config()
    entries = build_dhcp_reservation_entries(
        cameras=cfg.get("cameras") or [],
        local_ip=router.get("local_ip", ""),
        local_mac=router.get("local_mac", ""),
        sppg_id=str(cfg.get("sppg_id") or ""),
    )
    router["reservation_entries"] = entries
    router["reservation_csv"] = format_dhcp_reservation_csv(entries)
    return JSONResponse(router)


@app.post("/api/network/dhcp-reserve")
async def api_network_dhcp_reserve(payload: dict[str, Any] = Body(...)) -> JSONResponse:
    """Optional Layer-2 DHCP Reservation: MikroTik REST 1-click or universal copy-ready CSV."""
    cfg = _load_active_nvr_config()
    cameras = payload.get("cameras")
    if not isinstance(cameras, list):
        cameras = cfg.get("cameras") or []
    router_info = await asyncio.to_thread(detect_gateway_router)
    entries = build_dhcp_reservation_entries(
        cameras=cameras,
        local_ip=router_info.get("local_ip", ""),
        local_mac=router_info.get("local_mac", ""),
        sppg_id=str(payload.get("sppg_id") or cfg.get("sppg_id") or ""),
    )
    mode = str(payload.get("mode") or "preview").strip().lower()
    if mode != "mikrotik":
        return JSONResponse({
            "ok": True,
            "mode": "preview",
            "router": router_info,
            "entries": entries,
            "csv": format_dhcp_reservation_csv(entries),
        })

    router_ip = str(payload.get("router_ip") or router_info.get("gateway_ip") or "").strip()
    username = str(payload.get("username") or "admin").strip()
    password = str(payload.get("password") or "")
    use_https = bool(payload.get("use_https", False))
    res = await asyncio.to_thread(
        apply_mikrotik_dhcp_reservations,
        router_ip=router_ip,
        username=username,
        password=password,
        entries=entries,
        use_https=use_https,
    )
    return JSONResponse(res, status_code=200 if res.get("ok") else 400)


def build_kiosk_247_script(
    system_name: str | None = None,
    target_user: str | None = None,
    nvr_url: str = "http://127.0.0.1:8080",
    policy_path: Path | None = None,
) -> dict[str, Any]:
    """Build cross-platform Kiosk 24/7 Anti-Lock, Anti-Sleep, journald cap & fullscreen autostart script."""
    sys_name = system_name or platform.system()
    policy = load_policy(policy_path)
    jmax = int(policy.get("nvr_defaults", {}).get("journald_max_mb", 200))
    enable_gdm = bool(policy.get("kiosk", {}).get("enable_gdm_autologin", True))
    user = (target_user or os.getenv("SUDO_USER") or os.getenv("USER") or "").strip()

    if sys_name == "Linux":
        q_url = shlex.quote(nvr_url)
        lines = [
            "set -e",
            "# 1. Mask systemd sleep/suspend/hibernate targets",
            "sudo systemctl mask sleep.target suspend.target hibernate.target hybrid-sleep.target",
            "",
            f"# 2. Cap systemd-journald disk usage to {jmax}M (prevents SSD exhaustion)",
            "sudo mkdir -p /etc/systemd/journald.conf.d",
            f"printf '[Journal]\\nSystemMaxUse={jmax}M\\nRuntimeMaxUse=64M\\n' | sudo tee /etc/systemd/journald.conf.d/size-limit.conf >/dev/null",
            "sudo systemctl restart systemd-journald || true",
            "",
            "# 3. Disable GNOME screen blanking, auto-lock, dimming & AC sleep",
            "if command -v gsettings >/dev/null 2>&1; then",
            "  gsettings set org.gnome.desktop.session idle-delay 0 || true",
            "  gsettings set org.gnome.desktop.screensaver lock-enabled false || true",
            "  gsettings set org.gnome.desktop.screensaver idle-activation-enabled false || true",
            "  gsettings set org.gnome.settings-daemon.plugins.power idle-dim false || true",
            "  gsettings set org.gnome.settings-daemon.plugins.power sleep-inactive-ac-type 'nothing' || true",
            "fi",
            "if command -v xset >/dev/null 2>&1 && [ -n \"${DISPLAY:-}\" ]; then",
            "  xset s off -dpms s noblank || true",
            "fi",
            "",
            "# 4. Create desktop autostart entry launching Web NVR fullscreen",
            "mkdir -p \"$HOME/.config/autostart\"",
            "BROWSER_BIN=$(command -v google-chrome || command -v chromium || command -v chromium-browser || command -v firefox || echo xdg-open)",
            "if echo \"$BROWSER_BIN\" | grep -qE 'chrome|chromium'; then",
            f"  EXEC_LINE=\"$BROWSER_BIN --start-fullscreen --noerrdialogs --disable-infobars --disable-session-crashed-bubble {q_url}\"",
            "else",
            f"  EXEC_LINE=\"$BROWSER_BIN {q_url}\"",
            "fi",
            "cat > \"$HOME/.config/autostart/bgn-nvr-kiosk.desktop\" <<EOF",
            "[Desktop Entry]",
            "Type=Application",
            "Name=BGN NVR Kiosk Dashboard",
            "Exec=$EXEC_LINE",
            "X-GNOME-Autostart-enabled=true",
            "EOF",
        ]
        if enable_gdm and user and user != "root":
            q_user = shlex.quote(user)
            lines.extend([
                "",
                "# 5. Enable GDM3 Auto-Login with timestamped backup (safe non-root user)",
                "if [ -f /etc/gdm3/custom.conf ]; then",
                "  sudo cp /etc/gdm3/custom.conf \"/etc/gdm3/custom.conf.bak.$(date +%Y%m%d_%H%M%S)\"",
                f"  sudo python3 -c \"import pathlib, re; p=pathlib.Path('/etc/gdm3/custom.conf'); t=p.read_text(); t=re.sub(r'(?m)^#?\\s*AutomaticLoginEnable\\s*=.*$', 'AutomaticLoginEnable=true', t); t=re.sub(r'(?m)^#?\\s*AutomaticLogin\\s*=.*$', 'AutomaticLogin=' + {q_user!r}, t); (t := t + '\\n[daemon]\\nAutomaticLoginEnable=true\\nAutomaticLogin=' + {q_user!r} + '\\n') if 'AutomaticLoginEnable=true' not in t else None; p.write_text(t)\"",
                "fi",
            ])
        lines.append("echo 'KIOSK_247_APPLIED_LINUX'")
        return {"ok": True, "os": "Linux", "shell": "bash", "script": "\n".join(lines)}

    if sys_name == "Windows":
        ps_lines = [
            "$ErrorActionPreference = 'Continue'",
            "powercfg /change monitor-timeout-ac 0",
            "powercfg /change standby-timeout-ac 0",
            "powercfg /change hibernate-timeout-ac 0",
            "powercfg /change disk-timeout-ac 0",
            "reg add 'HKCU\\Control Panel\\Desktop' /v ScreenSaveActive /t REG_SZ /d 0 /f | Out-Null",
            "reg add 'HKCU\\Control Panel\\Desktop' /v ScreenSaverIsSecure /t REG_SZ /d 0 /f | Out-Null",
            "$Startup = Join-Path $env:APPDATA 'Microsoft\\Windows\\Start Menu\\Programs\\Startup\\BGN-NVR-Kiosk.cmd'",
            f"$Cmd = '@echo off' + [Environment]::NewLine + 'start \"\" msedge --start-fullscreen {nvr_url}'",
            "Set-Content -Path $Startup -Value $Cmd -Encoding ASCII",
            "Write-Output 'KIOSK_247_APPLIED_WINDOWS'",
        ]
        return {"ok": True, "os": "Windows", "shell": "powershell", "script": "\n".join(ps_lines)}

    return {"ok": False, "os": sys_name, "shell": "", "script": ""}


@app.post("/api/troubleshoot/{action}")
async def api_troubleshoot(action: str) -> JSONResponse:
    is_linux = platform.system() == "Linux"
    is_windows = platform.system() == "Windows"
    if action == "fix_cdrom" and is_linux:
        cmd = "sudo sed -i '/cdrom/s/^/# /' /etc/apt/sources.list /etc/apt/sources.list.d/*.list /etc/apt/sources.list.d/*.sources 2>/dev/null || true; sudo apt-get update"
        res = await asyncio.to_thread(subprocess.run, ["bash", "-c", cmd], capture_output=True, text=True, timeout=60)
        return JSONResponse({"ok": res.returncode == 0, "output": res.stdout[-500:] + res.stderr[-500:]})
    if action == "anti_sleep":
        if is_linux:
            cmd = "sudo systemctl mask sleep.target suspend.target hibernate.target hybrid-sleep.target"
            res = await asyncio.to_thread(subprocess.run, ["bash", "-c", cmd], capture_output=True, text=True, timeout=30)
            return JSONResponse({"ok": res.returncode == 0, "output": res.stdout + res.stderr})
        if is_windows:
            cmd = "powercfg /change monitor-timeout-ac 0 && powercfg /change standby-timeout-ac 0 && powercfg /change hibernate-timeout-ac 0"
            res = await asyncio.to_thread(subprocess.run, ["cmd", "/c", cmd], capture_output=True, text=True, timeout=30)
            return JSONResponse({"ok": res.returncode == 0, "output": (res.stdout + res.stderr) or "Windows Anti-Sleep aktif."})
    if action == "kiosk_247":
        plan = build_kiosk_247_script()
        if not plan["ok"]:
            return JSONResponse({"ok": False, "output": f"Kiosk 24/7 belum didukung di {platform.system()}."})
        if plan["shell"] == "bash":
            res = await asyncio.to_thread(subprocess.run, ["bash", "-c", plan["script"]], capture_output=True, text=True, timeout=60)
        else:
            res = await asyncio.to_thread(
                subprocess.run,
                ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", plan["script"]],
                capture_output=True,
                text=True,
                timeout=60,
            )
        return JSONResponse({"ok": res.returncode == 0, "output": (res.stdout + res.stderr)[-1200:]})
    if action == "ping_bgn":
        flag = "-n" if is_windows else "-c"
        res = await asyncio.to_thread(subprocess.run, ["ping", flag, "3", "argus-core-sipgn.bgn.go.id"], capture_output=True, text=True, timeout=15)
        return JSONResponse({"ok": res.returncode == 0, "output": res.stdout + res.stderr})
    return JSONResponse({"ok": False, "output": f"Aksi '{action}' tidak didukung di {platform.system()}."})


def _try_reload_active_mediamtx() -> bool:
    """Safely restart active mediamtx.service on Linux without blocking for a password."""
    if platform.system() != "Linux" or not shutil.which("systemctl"):
        return False
    try:
        chk = subprocess.run(["systemctl", "is-active", "--quiet", "mediamtx.service"], timeout=3)
        if chk.returncode != 0:
            return False
        cmd = ["systemctl", "restart", "mediamtx.service"]
        if hasattr(os, "geteuid") and os.geteuid() != 0:
            cmd = ["sudo", "-n"] + cmd
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        return res.returncode == 0
    except Exception:
        return False


@app.post("/api/apply-config")
async def api_apply_config(
    sppg_id: str = Form(...),
    kitchen_name: str = Form(...),
    email: str = Form(...),
    ka_sppg: str = Form(""),
    owner_name: str = Form("Demo Owner"),
    invoice_total_idr: int | None = Form(None),
    record_dir: str = Form("/mnt/data/rekaman_cctv"),
    cameras_json: str = Form("[]"),
) -> JSONResponse:
    policy = load_policy()
    cameras = json.loads(cameras_json)
    cfg = _load_active_nvr_config()
    cfg.update({
        "sppg_id": sppg_id.strip().upper(),
        "kitchen_name": kitchen_name.strip(),
        "email": email.strip(),
        "ka_sppg": ka_sppg.strip(),
        "owner_name": owner_name.strip(),
        "record_dir": record_dir.strip(),
        "cameras": cameras,
    })
    cfg_path = BASE_DIR / "nvr_config.json"
    cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")

    yml_text = generate_mediamtx_yml(cameras, cfg["record_dir"])
    yml_path = BASE_DIR / "mediamtx.generated.yml"
    yml_path.write_text(yml_text, encoding="utf-8")

    try:
        os.makedirs(cfg["record_dir"], exist_ok=True)
    except OSError:
        pass

    mediamtx_reloaded = await asyncio.to_thread(_try_reload_active_mediamtx)

    price = int(invoice_total_idr) if invoice_total_idr is not None else int(policy["pricing"]["paket_borongan_idr"])
    ov_dirs = [str(x) for x in (cfg.get("overflow_dirs") or []) if str(x).strip()]
    upsert_payload = _merge_telemetry_for_upsert(
        cfg["sppg_id"],
        {
            "sppg_id": cfg["sppg_id"],
            "kitchen_name": cfg["kitchen_name"],
            "ka_sppg": cfg["ka_sppg"],
            "ka_sppg_email": cfg["email"],
            "owner_name": cfg["owner_name"],
            "tier1_path": cfg["record_dir"],
            "invoice_subtotal_idr": price,
            "invoice_total_idr": price,
            "cameras": cameras if cameras else None,
        },
        record_dir=cfg["record_dir"],
        overflow_dirs=ov_dirs,
    )
    upsert_kitchen(upsert_payload)
    export_inventory_index()
    return JSONResponse({
        "ok": True,
        "config_file": str(cfg_path),
        "mediamtx_file": str(yml_path),
        "camera_count": len(cameras),
        "overflow_dirs_preserved": len(ov_dirs),
        "mediamtx_reloaded": mediamtx_reloaded,
    })


@app.post("/api/save-identity")
async def api_save_identity(
    sppg_id: str = Form(...),
    kitchen_name: str = Form(...),
    email: str = Form(""),
    ka_sppg: str = Form(""),
    owner_name: str = Form(""),
    invoice_total_idr: int | None = Form(None),
    record_dir: str = Form("/mnt/data/rekaman_cctv"),
) -> JSONResponse:
    """Save Step 2 kitchen identity immediately to nvr_config.json & SQLite without requiring Step 3."""
    policy = load_policy()
    clean_sppg = sppg_id.strip().upper()
    if not clean_sppg:
        raise HTTPException(status_code=400, detail="ID SPPG wajib diisi")

    cur_cfg = _load_active_nvr_config()
    cur_cfg.update({
        "sppg_id": clean_sppg,
        "kitchen_name": kitchen_name.strip() or f"SPPG {clean_sppg}",
        "email": email.strip(),
        "ka_sppg": ka_sppg.strip(),
        "owner_name": owner_name.strip(),
        "record_dir": record_dir.strip() or "/mnt/data/rekaman_cctv",
    })
    cfg_path = BASE_DIR / "nvr_config.json"
    cfg_path.write_text(json.dumps(cur_cfg, indent=2), encoding="utf-8")

    price = int(invoice_total_idr) if invoice_total_idr is not None else int(policy["pricing"]["paket_borongan_idr"])
    ov_dirs = [str(x) for x in (cur_cfg.get("overflow_dirs") or []) if str(x).strip()]
    upsert_payload = _merge_telemetry_for_upsert(
        cur_cfg["sppg_id"],
        {
            "sppg_id": cur_cfg["sppg_id"],
            "kitchen_name": cur_cfg["kitchen_name"],
            "ka_sppg": cur_cfg["ka_sppg"],
            "ka_sppg_email": cur_cfg["email"],
            "owner_name": cur_cfg["owner_name"],
            "tier1_path": cur_cfg["record_dir"],
            "invoice_subtotal_idr": price,
            "invoice_total_idr": price,
        },
        record_dir=cur_cfg["record_dir"],
        overflow_dirs=ov_dirs,
    )
    upsert_kitchen(upsert_payload)
    export_inventory_index()
    return JSONResponse({"ok": True, "sppg_id": cur_cfg["sppg_id"], "kitchen_name": cur_cfg["kitchen_name"]})


def extract_agent_token(raw_input: str) -> str:
    """Accept raw token, full SIPGN install URL, or full pasted wget/curl command and extract the token safely."""
    text = (raw_input or "").strip()
    if not text:
        return ""
    m = re.search(r"/api/v1/install/([A-Za-z0-9._-]+)", text)
    if m:
        return m.group(1)
    if re.match(r"^[A-Za-z0-9._-]+$", text):
        return text
    raise ValueError("Format token/perintah agen BGN tidak dikenali. Paste perintah lengkap dari portal SIPGN atau token alfanumerik.")


def build_bgn_install_plan(sppg_id: str, email: str, agent_token: str = "") -> dict[str, Any]:
    """Validate inputs strictly and construct shell-safe BGN VPN & ONVIF Agent install steps."""
    clean_sppg = re.sub(r"[^A-Za-z0-9_-]", "", sppg_id.strip().upper())
    clean_email = email.strip()
    clean_tok = extract_agent_token(agent_token)
    if not clean_sppg or len(clean_sppg) < 3:
        raise ValueError("ID SPPG tidak valid (minimal 3 karakter alfanumerik).")
    if clean_email and not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", clean_email):
        raise ValueError("Format email Kepala SPPG tidak valid.")
    if not clean_email and not clean_tok:
        raise ValueError("Email Kepala SPPG wajib diisi untuk instalasi VPN BGN.")

    uid = os.getuid() if hasattr(os, "getuid") else 0
    vpn_script = f"/tmp/bgn-vpn-{uid}.sh"
    agent_script = f"/tmp/install-{clean_sppg}-{uid}.sh"
    steps = [
        f"curl -fsSL https://vpn-cctv.bgn.go.id/setup-linux -o {shlex.quote(vpn_script)}",
        f"sudo bash {shlex.quote(vpn_script)}",
    ]
    agent_cmd = ""
    if clean_tok:
        agent_url = f"https://cctv-sipgn.bgn.go.id/api/v1/install/{clean_tok}"
        agent_cmd = f"wget -nv -O {shlex.quote(agent_script)} {shlex.quote(agent_url)} && sudo bash {shlex.quote(agent_script)}"
    return {
        "sppg_id": clean_sppg,
        "email": clean_email,
        "agent_token": clean_tok,
        "vpn_download_cmd": steps[0],
        "vpn_exec_cmd": steps[1],
        "agent_cmd": agent_cmd,
    }


def run_command_in_pty(cmd: list[str], responses: list[str], timeout: int = 180) -> tuple[int, str]:
    """Run an interactive Linux command inside a real PTY so `/dev/tty` prompts receive automated answers."""
    import pty

    pid, master_fd = pty.fork()
    if pid == 0:
        os.execvp(cmd[0], cmd)

    output_chunks: list[str] = []
    resp_idx = 0
    deadline = time.monotonic() + timeout
    last_data_ts = time.monotonic()
    try:
        while time.monotonic() < deadline:
            rlist, _, _ = select.select([master_fd], [], [], 0.3)
            if rlist:
                try:
                    data = os.read(master_fd, 4096)
                except OSError:
                    break
                if not data:
                    break
                text = data.decode("utf-8", errors="replace")
                output_chunks.append(text)
                last_data_ts = time.monotonic()
                lower = text.lower()
                if resp_idx < len(responses) and any(
                    tok in lower for tok in ("sppg", "id", "email", "masukkan", "enter", ":")
                ):
                    os.write(master_fd, (responses[resp_idx] + "\n").encode("utf-8"))
                    resp_idx += 1
            else:
                wpid, status = os.waitpid(pid, os.WNOHANG)
                if wpid == pid:
                    rc = os.waitstatus_to_exitcode(status)
                    return rc, "".join(output_chunks)
                # If prompt didn't match keywords and process has been idle waiting for input > 2s
                if resp_idx < len(responses) and (time.monotonic() - last_data_ts) >= 2.0:
                    os.write(master_fd, (responses[resp_idx] + "\n").encode("utf-8"))
                    resp_idx += 1
                    last_data_ts = time.monotonic()
        _, status = os.waitpid(pid, 0)
        return os.waitstatus_to_exitcode(status), "".join(output_chunks)
    finally:
        try:
            os.close(master_fd)
        except OSError:
            pass


def _is_tailscale_vpn_active() -> str:
    """Return active Tailscale IPv4 if VPN BGN is already connected, else empty string."""
    ts_bin = shutil.which("tailscale")
    if not ts_bin:
        return ""
    try:
        r = subprocess.run([ts_bin, "ip", "-4"], capture_output=True, text=True, timeout=3)
        lines = (r.stdout or "").strip().splitlines()
        if r.returncode == 0 and lines and re.match(r"^\d+\.\d+\.\d+\.\d+$", lines[0].strip()):
            return lines[0].strip()
    except Exception:
        pass
    return ""


def _execute_bgn_install_linux(plan: dict[str, Any]) -> tuple[bool, str]:
    combined: list[str] = []
    active_vpn_ip = _is_tailscale_vpn_active()
    if active_vpn_ip:
        combined.append(f"[VPN BGN] Sudah aktif ({active_vpn_ip}), melewati instalasi ulang VPN.")
    else:
        dl = subprocess.run(["bash", "-c", plan["vpn_download_cmd"]], capture_output=True, text=True, timeout=60)
        if dl.returncode != 0:
            return False, f"Gagal mengunduh installer VPN BGN:\n{(dl.stdout + dl.stderr)[-1000:]}"

        rc, pty_out = run_command_in_pty(
            ["bash", "-c", plan["vpn_exec_cmd"]],
            responses=[plan["sppg_id"], plan["email"]],
            timeout=180,
        )
        combined.append(f"[VPN BGN PTY rc={rc}]\n{pty_out[-1200:]}")
        if rc != 0:
            return False, "\n".join(combined)

    if plan.get("agent_cmd"):
        ag = subprocess.run(["bash", "-c", plan["agent_cmd"]], capture_output=True, text=True, timeout=180)
        combined.append(f"\n[Agen SIPGN rc={ag.returncode}]\n{(ag.stdout + ag.stderr)[-1000:]}")
        if ag.returncode != 0:
            return False, "\n".join(combined)
    return True, "\n".join(combined)


@app.post("/api/install-bgn")
async def api_install_bgn(
    sppg_id: str = Form(...),
    email: str = Form(...),
    agent_token: str = Form(""),
) -> JSONResponse:
    """Install BGN VPN (Tailscale via safe PTY) and optionally BGN ONVIF Agent."""
    try:
        plan = build_bgn_install_plan(sppg_id, email, agent_token)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if platform.system() != "Linux":
        return JSONResponse({
            "ok": False,
            "output": (
                "Auto-install script VPN/Agen BGN resmi menggunakan Linux/Ubuntu. "
                f"Di Windows, jalankan Tailscale GUI lalu hubungkan ke login server BGN dengan hostname {plan['sppg_id'].lower()}."
            ),
        })

    ok, out = await asyncio.to_thread(_execute_bgn_install_linux, plan)
    if ok:
        cur_cfg = _load_active_nvr_config()
        rec_dir = str(cur_cfg.get("record_dir") or "/mnt/data/rekaman_cctv")
        ov_dirs = [str(x) for x in (cur_cfg.get("overflow_dirs") or []) if str(x).strip()]
        refreshed = _merge_telemetry_for_upsert(
            plan["sppg_id"],
            {"sppg_id": plan["sppg_id"], "ka_sppg_email": plan["email"]},
            record_dir=rec_dir,
            overflow_dirs=ov_dirs,
        )
        upsert_kitchen(refreshed)
    return JSONResponse({"ok": ok, "output": out[-2000:]})


def build_systemd_units(base_dir: Path, yml_path: Path, user: str) -> dict[str, str]:
    """Generate power-loss resilient systemd units (StartLimitIntervalSec=0 so services never give up)."""
    mediamtx_unit = f"""[Unit]
Description=MediaMTX NVR Server (BGN NVR Suite)
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=0
StartLimitBurst=0

[Service]
Type=simple
User={user}
ExecStart={base_dir}/bin/mediamtx/mediamtx {yml_path}
StandardOutput=null
StandardError=null
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
"""
    nvr_web_unit = f"""[Unit]
Description=BGN NVR Web Dashboard
After=network-online.target mediamtx.service
Wants=network-online.target
StartLimitIntervalSec=0
StartLimitBurst=0

[Service]
Type=simple
User={user}
WorkingDirectory={base_dir}/nvr-web
Environment=NVR_CONFIG={base_dir}/nvr_config.json
Environment=NVR_POLICY={base_dir}/policy_state.json
Environment=MEDIAMTX_YML={yml_path}
ExecStart={base_dir}/.venv/bin/python3 {base_dir}/nvr-web/server.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
"""
    return {"mediamtx.service": mediamtx_unit, "nvr-web.service": nvr_web_unit}


def build_windows_service_commands(base_dir: Path, yml_path: Path, nssm_exe: str | None = None) -> list[str]:
    """Generate Windows NSSM (preferred) or Task Scheduler auto-start registration commands."""
    mtx_exe = str(base_dir / "bin" / "mediamtx" / "mediamtx.exe")
    py_exe = str(base_dir / ".venv" / "Scripts" / "python.exe")
    srv_py = str(base_dir / "nvr-web" / "server.py")
    if nssm_exe:
        return [
            f'"{nssm_exe}" install BGNMediaMTX "{mtx_exe}" "{yml_path}"',
            f'"{nssm_exe}" set BGNMediaMTX AppRestartDelay 5000',
            f'"{nssm_exe}" start BGNMediaMTX',
            f'"{nssm_exe}" install BGNNVRWeb "{py_exe}" "{srv_py}"',
            f'"{nssm_exe}" set BGNNVRWeb AppDirectory "{base_dir / "nvr-web"}"',
            f'"{nssm_exe}" set BGNNVRWeb AppRestartDelay 5000',
            f'"{nssm_exe}" start BGNNVRWeb',
        ]
    return [
        f'schtasks /Create /F /TN "BGNMediaMTX" /SC ONLOGON /RL HIGHEST /TR "\\"{mtx_exe}\\" \\"{yml_path}\\""',
        f'schtasks /Create /F /TN "BGNNVRWeb" /SC ONLOGON /RL HIGHEST /TR "\\"{py_exe}\\" \\"{srv_py}\\""',
    ]


@app.post("/api/install-services")
async def api_install_services() -> JSONResponse:
    """Register mediamtx and nvr-web as auto-start system services (Linux systemd & Windows NSSM/Task Scheduler)."""
    yml_path = BASE_DIR / "mediamtx.generated.yml"
    if not yml_path.exists():
        return JSONResponse({"ok": False, "output": "Generate konfigurasi NVR terlebih dahulu."})

    if platform.system() == "Windows":
        local_nssm = BASE_DIR / "bin" / "nssm" / "nssm.exe"
        nssm = str(local_nssm) if local_nssm.exists() else shutil.which("nssm")
        cmds = build_windows_service_commands(BASE_DIR, yml_path, nssm_exe=nssm)
        logs = []
        ok_all = True
        for c in cmds:
            res = await asyncio.to_thread(subprocess.run, ["cmd", "/c", c], capture_output=True, text=True, timeout=60)
            logs.append(f"> {c}\n{res.stdout}{res.stderr}")
            if res.returncode != 0:
                ok_all = False
        return JSONResponse({"ok": ok_all, "output": "\n".join(logs)[-1500:]})

    if platform.system() != "Linux":
        return JSONResponse({"ok": False, "output": f"Auto-start service tidak didukung di {platform.system()}."})

    user = os.getenv("SUDO_USER") or os.getenv("USER", "root")
    units = build_systemd_units(BASE_DIR, yml_path, user)
    q_base = shlex.quote(str(BASE_DIR))
    script = f"""
set -e
mkdir -p {q_base}/bin/mediamtx
if [ ! -x {q_base}/bin/mediamtx/mediamtx ]; then
  URL=$(curl -fsSL https://api.github.com/repos/bluenviron/mediamtx/releases/latest | grep -o 'https://[^"]*linux_amd64.tar.gz' | head -n 1)
  curl -fsSL "$URL" -o /tmp/mtx.tar.gz && tar -xzf /tmp/mtx.tar.gz -C {q_base}/bin/mediamtx mediamtx && rm -f /tmp/mtx.tar.gz
fi
sudo tee /etc/systemd/system/mediamtx.service >/dev/null <<'UNIT_MTX'
{units["mediamtx.service"]}UNIT_MTX
sudo tee /etc/systemd/system/nvr-web.service >/dev/null <<'UNIT_WEB'
{units["nvr-web.service"]}UNIT_WEB
sudo systemctl daemon-reload
sudo systemctl enable --now mediamtx.service nvr-web.service
systemctl is-active mediamtx.service nvr-web.service
"""
    res = await asyncio.to_thread(subprocess.run, ["bash", "-c", script], capture_output=True, text=True, timeout=120)
    return JSONResponse({"ok": res.returncode == 0, "output": (res.stdout + res.stderr)[-1200:]})


def build_backup_zip_bytes(base_dir: Path | None = None, db_path: Path | None = None) -> tuple[str, bytes]:
    """Create a consistent 1-click .zip configuration & inventory backup bundle (WAL-safe SQLite copy)."""
    root = base_dir or BASE_DIR
    db_file = db_path or DEFAULT_DB_PATH
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = f"bgn-nvr-backup-{ts}.zip"

    buf = io.BytesIO()
    manifest_files: list[dict[str, Any]] = []
    candidates = [
        ("policy_state.json", root / "policy_state.json"),
        ("nvr_config.json", root / "nvr_config.json"),
        ("mediamtx.generated.yml", root / "mediamtx.generated.yml"),
        ("nvr-web/settings.json", root / "nvr-web" / "settings.json"),
        ("reports/INDEX_INVENTARIS_DAPUR.csv", root / "reports" / "INDEX_INVENTARIS_DAPUR.csv"),
        ("reports/INDEX_INVENTARIS_DAPUR.md", root / "reports" / "INDEX_INVENTARIS_DAPUR.md"),
    ]
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for arcname, fp in candidates:
            if fp.is_file():
                raw = fp.read_bytes()
                zf.writestr(arcname, raw)
                manifest_files.append({
                    "path": arcname,
                    "bytes": len(raw),
                    "sha256": hashlib.sha256(raw).hexdigest(),
                })
        # Consistent SQLite online backup (safe under WAL mode)
        if db_file.is_file():
            with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tf:
                tmp_db = Path(tf.name)
            try:
                src_conn = sqlite3.connect(str(db_file))
                dst_conn = sqlite3.connect(str(tmp_db))
                try:
                    src_conn.backup(dst_conn)
                finally:
                    dst_conn.close()
                    src_conn.close()
                raw_db = tmp_db.read_bytes()
                zf.writestr("data/bgn_suite.db", raw_db)
                manifest_files.append({
                    "path": "data/bgn_suite.db",
                    "bytes": len(raw_db),
                    "sha256": hashlib.sha256(raw_db).hexdigest(),
                })
            finally:
                tmp_db.unlink(missing_ok=True)
        manifest = {
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "hostname": socket.gethostname(),
            "os": f"{platform.system()} {platform.release()}",
            "files": manifest_files,
        }
        zf.writestr("MANIFEST.json", json.dumps(manifest, indent=2))
    return filename, buf.getvalue()


@app.get("/api/backup/export")
async def api_backup_export() -> Response:
    """Download 1-click .zip Configuration & SQLite Inventory Backup Bundle."""
    fname, payload = await asyncio.to_thread(build_backup_zip_bytes)
    return Response(
        content=payload,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


@app.post("/api/kitchens/{sppg_id}/proof")
async def api_upload_handover_proof(sppg_id: str, file: UploadFile = File(...)) -> JSONResponse:
    """Attach optional handover photo proof (computes SHA-256 + timestamp & regenerates Handover PDF)."""
    kitchen = get_kitchen_full(sppg_id)
    if not kitchen:
        raise HTTPException(status_code=404, detail=f"Dapur '{sppg_id}' tidak ditemukan")

    orig_name = file.filename or "bukti.jpg"
    ext = Path(orig_name).suffix.lower()
    if ext not in (".jpg", ".jpeg", ".png", ".webp"):
        raise HTTPException(status_code=400, detail="Format foto harus .jpg, .jpeg, .png, atau .webp")

    raw = await file.read()
    if not raw or len(raw) > 8 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="Ukuran file kosong atau melebihi batas 8 MB")

    out_dir = BASE_DIR / "reports" / kitchen["folder_name"]
    out_dir.mkdir(parents=True, exist_ok=True)
    photo_path = out_dir / f"bukti_serah_terima{ext}"
    photo_path.write_bytes(raw)

    sha_hex = hashlib.sha256(raw).hexdigest()
    ts_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    update_handover_proof(kitchen["sppg_id"], str(photo_path), sha_hex, ts_str)
    docs = await asyncio.to_thread(generate_kitchen_documents, kitchen["sppg_id"])
    return JSONResponse({
        "ok": True,
        "sppg_id": kitchen["sppg_id"],
        "photo_path": str(photo_path),
        "sha256": sha_hex,
        "timestamp": ts_str,
        "docs": docs,
    })


@app.post("/api/generate-docs")
async def api_generate_docs(
    sppg_id: str | None = Form(default=None),
    status_mode: str = Form(default=""),
    field_notes: str = Form(default=""),
    invoice_scheme: str = Form(default=""),
    custom_invoice_idr: int | None = Form(default=None),
    pricing_mode: str = Form(default=""),
    pricing_camera_count: int | None = Form(default=None),
    region_code: str = Form(default=""),
    discount_type: str = Form(default="idr"),
    discount_value: float = Form(default=0.0),
    discount_label: str = Form(default=""),
    show_benchmark_note: bool = Form(default=False),
) -> JSONResponse:
    """Generate per-kitchen folder with publication-grade HTML + direct A4 PDFs and update inventory index."""
    target_id = _resolve_active_sppg_id(sppg_id)
    kitchen = get_kitchen_full(target_id)
    if not kitchen:
        raise HTTPException(status_code=404, detail=f"Dapur dengan SPPG ID '{target_id}' tidak ditemukan di database.")

    policy = load_policy()
    patch: dict[str, Any] = {"sppg_id": kitchen["sppg_id"]}
    dirty = False

    mode = status_mode.strip().lower()
    if mode == "partial":
        cam_cnt = kitchen.get("camera_count") or len(kitchen.get("cameras") or [])
        patch["status_variant"] = "warn"
        patch["status_badge"] = f"TAHAP 1 — {cam_cnt} KAMERA ONLINE SIPGN (PARSIAL / BERTAHAP)"
        dirty = True
    elif mode == "complete":
        cam_cnt = kitchen.get("camera_count") or len(kitchen.get("cameras") or [])
        patch["status_variant"] = "ok"
        patch["status_badge"] = f"100% — TERINTEGRASI PENUH SIPGN BGN ({cam_cnt}/{cam_cnt} ONLINE)"
        dirty = True

    notes = field_notes.strip()
    if notes:
        logs = list(kitchen.get("troubleshooting_logs") or [])
        logs = [l for l in logs if l.get("component") != "Catatan Temuan Lapangan"]
        logs.append({
            "component": "Catatan Temuan Lapangan",
            "finding": notes,
            "solution": "Tercatat pada Berita Acara Serah Terima sebagai acuan tindak lanjut operasional / Tahap 2.",
        })
        patch["troubleshooting_logs"] = logs
        dirty = True

    scheme = invoice_scheme.strip().lower()
    p_mode = pricing_mode.strip().lower()
    pricing_calc: dict[str, Any] | None = None
    has_pricing_override = bool(p_mode or scheme or (discount_value and discount_value > 0) or show_benchmark_note)

    if has_pricing_override:
        eff_mode = p_mode or ("manual" if scheme == "custom" else "borongan")
        is_termin1 = scheme == "termin1"
        cam_cnt_calc = (
            int(pricing_camera_count)
            if pricing_camera_count is not None and pricing_camera_count >= 0
            else int(kitchen.get("camera_count") or len(kitchen.get("cameras") or []))
        )
        manual_sub = (
            int(custom_invoice_idr)
            if custom_invoice_idr is not None and custom_invoice_idr >= 0
            else int(kitchen.get("invoice_subtotal_idr") or policy["pricing"]["paket_borongan_idr"])
        )
        pricing_calc = calculate_invoice_pricing(
            mode=eff_mode,
            camera_count=cam_cnt_calc,
            region_code=region_code,
            manual_subtotal_idr=manual_sub,
            discount_type=discount_type,
            discount_value=discount_value,
            discount_label=discount_label,
            termin1=is_termin1,
            show_benchmark_note=show_benchmark_note,
        )
        patch["invoice_subtotal_idr"] = pricing_calc["payable_subtotal_idr"]
        patch["invoice_discount_idr"] = pricing_calc["payable_discount_idr"]
        patch["invoice_discount_label"] = pricing_calc["discount_label"]
        patch["invoice_total_idr"] = pricing_calc["payable_total_idr"]
        patch["invoice_benchmark_note"] = pricing_calc["benchmark_note"]

        bullets = list(kitchen.get("invoice_bullets") or [])
        bullets = [b for b in bullets if not str(b).startswith("Catatan Termin:")]
        if is_termin1:
            net_tot = pricing_calc["net_total_idr"]
            t1 = pricing_calc["payable_total_idr"]
            t2 = pricing_calc["termin2_idr"]
            patch["invoice_package_title"] = "Termin 1 (75%) — Instalasi Gateway NVR, VPN/Agen BGN & Integrasi Kamera Tahap 1"
            disc_info = ""
            if pricing_calc["discount_idr"] > 0:
                sub_s = f"Rp {pricing_calc['subtotal_idr']:,}".replace(",", ".")
                disc_s = f"Rp {pricing_calc['discount_idr']:,}".replace(",", ".")
                disc_info = f" (Subtotal {sub_s} dikurangi diskon {disc_s})"
            term_note = (
                f"Catatan Termin: Nilai bersih paket Rp {net_tot:,}".replace(",", ".")
                + disc_info
                + f" — Termin 1 (75%) Rp {t1:,}".replace(",", ".")
                + f"; Pelunasan Termin 2 (25%) Rp {t2:,}".replace(",", ".")
                + " setelah sisa unit kamera terpasang."
            )
            bullets.append(term_note)
        else:
            patch["invoice_package_title"] = policy["pricing"]["default_package_title"]
        patch["invoice_bullets"] = bullets
        dirty = True

    if dirty:
        upsert_kitchen(patch)

    try:
        result = await asyncio.to_thread(generate_kitchen_documents, target_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if pricing_calc is not None:
        result["pricing"] = pricing_calc
    return JSONResponse(result)


@app.get("/api/docs/{sppg_id}/{doc_type}")
async def api_download_doc(sppg_id: str, doc_type: str) -> FileResponse:
    """Download generated A4 PDF ('handover' or 'invoice') for a specific kitchen."""
    if doc_type not in ("handover", "invoice"):
        raise HTTPException(status_code=400, detail="doc_type harus 'handover' atau 'invoice'")
    kitchen = get_kitchen_full(sppg_id)
    if not kitchen:
        raise HTTPException(status_code=404, detail=f"Dapur '{sppg_id}' tidak ditemukan")
    doc = kitchen["documents"].get(doc_type)
    if not doc or not doc.get("pdf_path") or not Path(doc["pdf_path"]).is_file():
        result = await asyncio.to_thread(generate_kitchen_documents, kitchen["sppg_id"])
        pdf_str = result[doc_type].get("pdf")
        if not pdf_str or not Path(pdf_str).is_file():
            raise HTTPException(status_code=500, detail="Gagal merender PDF")
        pdf_path = Path(pdf_str)
    else:
        pdf_path = Path(doc["pdf_path"])
    return FileResponse(str(pdf_path), media_type="application/pdf", filename=pdf_path.name)


bootstrap_kitchen_db()


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8090)
