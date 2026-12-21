"""Power-Outage Network Resilience Helper (Stdlib-Only, Zero Magic Numbers).

Provides:
1. Non-intrusive gateway router auto-detection (OUI MAC + HTTP Server/Title banner).
2. Optional 1-click MikroTik RouterOS v7+ REST API DHCP Static Lease automation
   (credentials used strictly in-memory, never saved to disk).
3. Universal copy-ready / CSV DHCP Reservation table for non-API routers
   (TP-Link SOHO, Huawei/ZTE ISP ONTs) alongside Layer-3 NVR Self-Healing MAC->IP.
"""
from __future__ import annotations

import base64
import csv
import io
import json
import platform
import re
import ssl
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

from wizard.db import load_policy

_ROUTER_OUI_HINTS: dict[str, tuple[str, bool, str]] = {
    # prefix -> (Vendor Label, supports_auto_api, api_type)
    "00:0c:42": ("MikroTik RouterOS", True, "mikrotik_rest"),
    "4c:5e:0c": ("MikroTik RouterOS", True, "mikrotik_rest"),
    "64:d1:54": ("MikroTik RouterOS", True, "mikrotik_rest"),
    "74:4d:28": ("MikroTik RouterOS", True, "mikrotik_rest"),
    "b8:69:f4": ("MikroTik RouterOS", True, "mikrotik_rest"),
    "c4:ad:34": ("MikroTik RouterOS", True, "mikrotik_rest"),
    "cc:2d:e0": ("MikroTik RouterOS", True, "mikrotik_rest"),
    "d4:01:c3": ("MikroTik RouterOS", True, "mikrotik_rest"),
    "dc:2c:6e": ("MikroTik RouterOS", True, "mikrotik_rest"),
    "e4:8d:8c": ("MikroTik RouterOS", True, "mikrotik_rest"),
    "48:a9:8a": ("MikroTik RouterOS", True, "mikrotik_rest"),
    "50:c7:bf": ("TP-Link", False, "none"),
    "c0:25:e9": ("TP-Link", False, "none"),
    "d8:0d:17": ("TP-Link", False, "none"),
    "e8:de:27": ("TP-Link", False, "none"),
    "f4:f2:6d": ("TP-Link", False, "none"),
    "b0:be:76": ("TP-Link", False, "none"),
    "00:e0:fc": ("Huawei ONT", False, "none"),
    "48:46:fb": ("Huawei ONT", False, "none"),
    "70:72:3c": ("Huawei ONT", False, "none"),
    "88:65:9f": ("ONT ISP / Huawei-ZTE", False, "none"),
    "54:22:f8": ("ZTE ONT", False, "none"),
    "64:13:6c": ("ZTE ONT", False, "none"),
    "98:f4:28": ("ZTE ONT", False, "none"),
    "c8:3a:35": ("Tenda", False, "none"),
    "80:2a:a8": ("Ubiquiti", False, "none"),
    "fc:ec:da": ("Ubiquiti", False, "none"),
    "58:69:6c": ("Ruijie / Reyee", False, "none"),
}


def get_network_resilience_policy(policy_path: Path | None = None) -> dict[str, Any]:
    pol = load_policy(policy_path).get("network_resilience", {})
    return {
        "vm_autostart_delay_sec": max(5, int(pol.get("vm_autostart_delay_sec", 25))),
        "vm_autostart_retries": max(1, int(pol.get("vm_autostart_retries", 3))),
        "vm_autostart_retry_delay_sec": max(5, int(pol.get("vm_autostart_retry_delay_sec", 20))),
        "reconcile_enabled": bool(pol.get("reconcile_enabled", True)),
        "reconcile_offline_sec": max(15, int(pol.get("reconcile_offline_sec", 45))),
        "reconcile_cooldown_sec": max(30, int(pol.get("reconcile_cooldown_sec", 180))),
        "reconcile_probe_timeout_sec": max(0.15, float(pol.get("reconcile_probe_timeout_sec", 0.35))),
        "reconcile_max_workers": max(8, min(128, int(pol.get("reconcile_max_workers", 48)))),
        "reconcile_max_log": max(20, int(pol.get("reconcile_max_log", 100))),
        "router_probe_timeout_sec": max(1, min(10, int(pol.get("router_probe_timeout_sec", 3)))),
    }


def normalize_mac(raw: str | None) -> str:
    """Normalize MAC to lowercase colon format (`aa:bb:cc:dd:ee:ff`); reject invalid/broadcast/multicast."""
    txt = str(raw or "").strip().lower().replace("-", ":")
    if not re.match(r"^[0-9a-f]{2}(:[0-9a-f]{2}){5}$", txt):
        return ""
    if txt in ("00:00:00:00:00:00", "ff:ff:ff:ff:ff:ff"):
        return ""
    first_octet = int(txt[:2], 16)
    if first_octet & 1:
        return ""
    return txt


def identify_router_vendor(mac: str = "", http_title: str = "", server_hdr: str = "") -> dict[str, Any]:
    """Identify gateway router brand and whether it supports official automated DHCP API."""
    blob = f"{http_title} {server_hdr}".lower()
    if "mikrotik" in blob or "routeros" in blob:
        return {
            "vendor": "MikroTik RouterOS",
            "supports_auto_api": True,
            "api_type": "mikrotik_rest",
            "note": "Router MikroTik terdeteksi — mendukung 1-klik Auto DHCP Reservation via REST API (/rest/ip/dhcp-server/lease).",
        }
    if "openwrt" in blob or "luci" in blob:
        return {
            "vendor": "OpenWrt",
            "supports_auto_api": False,
            "api_type": "none",
            "note": "OpenWrt terdeteksi — gunakan tabel DHCP Reservation siap-salin atau andalkan Self-Healing MAC→IP NVR.",
        }
    if "tp-link" in blob or "tplink" in blob or "tl-wr" in blob or "archer" in blob:
        return {
            "vendor": "TP-Link (SOHO)",
            "supports_auto_api": False,
            "api_type": "none",
            "note": "Router TP-Link rumahan tidak menyediakan API resmi — Self-Healing MAC→IP NVR otomatis menangani perubahan IP kamera tanpa perlu login router.",
        }
    if "huawei" in blob or "hg8245" in blob or "eg8141" in blob or "echolife" in blob:
        return {
            "vendor": "Huawei ONT (ISP)",
            "supports_auto_api": False,
            "api_type": "none",
            "note": "ONT ISP Huawei tidak menyediakan API lokal (dan rawan reset TR-069) — Self-Healing MAC→IP NVR otomatis menjadi pengganti utama.",
        }
    if "zte" in blob or "f609" in blob or "f670" in blob or "f660" in blob:
        return {
            "vendor": "ZTE ONT (ISP)",
            "supports_auto_api": False,
            "api_type": "none",
            "note": "ONT ISP ZTE tidak menyediakan API lokal — Self-Healing MAC→IP NVR otomatis menjaga koneksi kamera tetap pulih pasca-mati-lampu.",
        }
    if "ruijie" in blob or "reyee" in blob:
        return {
            "vendor": "Ruijie / Reyee",
            "supports_auto_api": False,
            "api_type": "none",
            "note": "Router Ruijie/Reyee — gunakan tabel DHCP Reservation opsional atau andalkan Self-Healing MAC→IP NVR.",
        }

    norm = normalize_mac(mac)
    if norm:
        prefix = norm[:8]
        if prefix in _ROUTER_OUI_HINTS:
            vendor, can_api, api_t = _ROUTER_OUI_HINTS[prefix]
            note = (
                f"{vendor} terdeteksi dari OUI MAC — mendukung 1-klik Auto DHCP Reservation via MikroTik REST API."
                if can_api
                else f"{vendor} terdeteksi — tidak memiliki API DHCP resmi; Self-Healing MAC→IP NVR otomatis menjaga koneksi kamera."
            )
            return {"vendor": vendor, "supports_auto_api": can_api, "api_type": api_t, "note": note}

    return {
        "vendor": "Router / ONT Umum (Non-API)",
        "supports_auto_api": False,
        "api_type": "none",
        "note": "Router tidak membuka API DHCP standar — Self-Healing MAC→IP di NVR Suite otomatis memulihkan IP kamera setelah mati lampu.",
    }


def _read_local_gateway_and_host() -> dict[str, str]:
    gw_ip = ""
    gw_mac = ""
    local_ip = ""
    local_mac = ""
    iface = ""

    if platform.system() == "Linux":
        try:
            r = subprocess.run(["ip", "-4", "route", "show", "default"], capture_output=True, text=True, timeout=3)
            m_gw = re.search(r"default\s+via\s+(\d+\.\d+\.\d+\.\d+)\s+dev\s+(\S+)", r.stdout)
            if m_gw:
                gw_ip = m_gw.group(1)
                iface = m_gw.group(2)
            m_src = re.search(r"src\s+(\d+\.\d+\.\d+\.\d+)", r.stdout)
            if m_src:
                local_ip = m_src.group(1)
        except Exception:
            pass
        if iface:
            if not local_ip:
                try:
                    ra = subprocess.run(["ip", "-4", "addr", "show", "dev", iface], capture_output=True, text=True, timeout=3)
                    m_ip = re.search(r"inet\s+(\d+\.\d+\.\d+\.\d+)/", ra.stdout)
                    if m_ip:
                        local_ip = m_ip.group(1)
                except Exception:
                    pass
            try:
                mac_file = Path(f"/sys/class/net/{iface}/address")
                if mac_file.is_file():
                    local_mac = normalize_mac(mac_file.read_text(encoding="utf-8").strip())
            except Exception:
                pass
        if gw_ip:
            try:
                rn = subprocess.run(["ip", "neigh", "show", gw_ip], capture_output=True, text=True, timeout=3)
                m_mac = re.search(r"lladdr\s+([0-9a-fA-F:]{17})", rn.stdout)
                if m_mac:
                    gw_mac = normalize_mac(m_mac.group(1))
            except Exception:
                pass
    return {
        "gateway_ip": gw_ip,
        "gateway_mac": gw_mac,
        "local_ip": local_ip,
        "local_mac": local_mac,
        "iface": iface,
    }


def _probe_router_http_banner(gateway_ip: str, timeout_sec: int = 3) -> tuple[str, str]:
    """Read only HTTP <title> and Server header of gateway admin page (strictly non-intrusive)."""
    if not gateway_ip:
        return "", ""
    req = urllib.request.Request(
        f"http://{gateway_ip}/",
        headers={"User-Agent": "BGN-NVR-Suite-Probe/1.0"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            server_hdr = str(resp.headers.get("Server") or "")
            raw = resp.read(8192).decode("utf-8", errors="ignore")
            m = re.search(r"<title[^>]*>(.*?)</title>", raw, re.I | re.S)
            title = re.sub(r"\s+", " ", m.group(1)).strip()[:120] if m else ""
            return title, server_hdr
    except urllib.error.HTTPError as e:
        server_hdr = str(e.headers.get("Server") or "") if e.headers else ""
        return f"HTTP {e.code}", server_hdr
    except Exception:
        return "", ""


def detect_gateway_router(timeout_sec: int | None = None, policy_path: Path | None = None) -> dict[str, Any]:
    """Detect local default gateway router and determine whether Auto-DHCP API is available."""
    pol = get_network_resilience_policy(policy_path)
    t_sec = timeout_sec if timeout_sec is not None else pol["router_probe_timeout_sec"]
    net = _read_local_gateway_and_host()
    title, server_hdr = _probe_router_http_banner(net["gateway_ip"], timeout_sec=t_sec)
    info = identify_router_vendor(net["gateway_mac"], title, server_hdr)
    return {
        "ok": True,
        "gateway_ip": net["gateway_ip"],
        "gateway_mac": net["gateway_mac"],
        "local_ip": net["local_ip"],
        "local_mac": net["local_mac"],
        "iface": net["iface"],
        "http_title": title,
        "server_header": server_hdr,
        "recommended_sipgn_rtsp_host": "127.0.0.1",
        "self_healing_enabled": pol["reconcile_enabled"],
        **info,
    }


def build_dhcp_reservation_entries(
    cameras: list[dict[str, Any]],
    local_ip: str = "",
    local_mac: str = "",
    sppg_id: str = "",
) -> list[dict[str, str]]:
    """Build clean MAC->IP reservation rows for cameras (and optionally the local NVR gateway)."""
    entries: list[dict[str, str]] = []
    seen_macs: set[str] = set()

    norm_local = normalize_mac(local_mac)
    if norm_local and local_ip:
        seen_macs.add(norm_local)
        lbl = f"BGN-NVR-{sppg_id.upper()}" if sppg_id else "BGN-NVR-Gateway"
        entries.append({"label": lbl, "mac": norm_local, "ip": local_ip.strip(), "kind": "gateway"})

    for idx, cam in enumerate(cameras or [], 1):
        if not isinstance(cam, dict):
            continue
        mac = normalize_mac(cam.get("mac"))
        ip = str(cam.get("ip") or "").strip()
        if not ip:
            m_ip = re.search(r"rtsp://(?:[^@/]+@)?(\d+\.\d+\.\d+\.\d+)", str(cam.get("main_url") or ""))
            ip = m_ip.group(1) if m_ip else ""
        if not mac or not ip or mac in seen_macs:
            continue
        seen_macs.add(mac)
        name = str(cam.get("display_name") or cam.get("name") or f"cam_{idx:02d}").strip()
        entries.append({"label": f"CCTV-{name}", "mac": mac, "ip": ip, "kind": "camera"})
    return entries


def format_dhcp_reservation_csv(entries: list[dict[str, str]]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["label", "mac_address", "reserved_ip", "type"])
    for e in entries:
        w.writerow([e.get("label", ""), e.get("mac", ""), e.get("ip", ""), e.get("kind", "")])
    return buf.getvalue()


def apply_mikrotik_dhcp_reservations(
    router_ip: str,
    username: str,
    password: str,
    entries: list[dict[str, str]],
    use_https: bool = False,
    timeout_sec: int = 6,
    http_opener: Callable[[urllib.request.Request, int], tuple[int, bytes]] | None = None,
) -> dict[str, Any]:
    """Push DHCP Static Leases to MikroTik RouterOS v7+ REST API (/rest/ip/dhcp-server/lease).

    Credentials are strictly in-memory for this call and never logged or stored.
    """
    clean_ip = str(router_ip or "").strip()
    if not re.match(r"^\d+\.\d+\.\d+\.\d+(?::\d+)?$", clean_ip):
        return {"ok": False, "error": "IP router MikroTik tidak valid.", "applied": [], "errors": []}
    if not username.strip():
        return {"ok": False, "error": "Username MikroTik wajib diisi.", "applied": [], "errors": []}
    if not entries:
        return {"ok": False, "error": "Tidak ada perangkat dengan MAC Address valid untuk di-reserve.", "applied": [], "errors": []}

    scheme = "https" if use_https else "http"
    base_url = f"{scheme}://{clean_ip}/rest/ip/dhcp-server/lease"
    auth_token = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
    ctx = ssl._create_unverified_context() if use_https else None

    def _call(method: str, url: str, payload: dict | None = None) -> tuple[int, Any]:
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {
            "Authorization": f"Basic {auth_token}",
            "Accept": "application/json",
        }
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        if http_opener is not None:
            status, raw = http_opener(req, timeout_sec)
        else:
            with urllib.request.urlopen(req, timeout=timeout_sec, context=ctx) as resp:
                status = resp.status
                raw = resp.read()
        parsed = json.loads(raw.decode("utf-8")) if raw else {}
        return status, parsed

    try:
        st, leases = _call("GET", base_url)
        if st < 200 or st >= 300 or not isinstance(leases, list):
            return {"ok": False, "error": f"Gagal membaca lease DHCP MikroTik (HTTP {st}).", "applied": [], "errors": []}
    except urllib.error.HTTPError as e:
        return {"ok": False, "error": f"Autentikasi/API MikroTik ditolak (HTTP {e.code}). Pastikan RouterOS v7+ & www/www-ssl aktif.", "applied": [], "errors": []}
    except Exception as exc:
        return {"ok": False, "error": f"Tidak dapat menghubungi MikroTik REST API: {exc}", "applied": [], "errors": []}

    by_mac: dict[str, dict[str, Any]] = {}
    for ls in leases:
        if isinstance(ls, dict):
            m = normalize_mac(ls.get("mac-address"))
            if m:
                by_mac[m] = ls

    applied: list[dict[str, str]] = []
    errors: list[str] = []
    for item in entries:
        mac = normalize_mac(item.get("mac"))
        ip = str(item.get("ip") or "").strip()
        label = str(item.get("label") or "BGN-Device").strip()[:64]
        if not mac or not ip:
            continue
        mac_upper = mac.upper()
        try:
            existing = by_mac.get(mac)
            if existing and existing.get(".id"):
                lid = str(existing[".id"])
                is_dyn = str(existing.get("dynamic", "")).lower() == "true" or existing.get("dynamic") is True
                if is_dyn:
                    _call("POST", f"{base_url}/make-static", {".id": lid})
                _call("PATCH", f"{base_url}/{urllib.parse.quote(lid, safe='*')}", {"address": ip, "comment": label})
                applied.append({"label": label, "mac": mac, "ip": ip, "action": "converted_static" if is_dyn else "updated_static"})
            else:
                _call("PUT", base_url, {"mac-address": mac_upper, "address": ip, "comment": label})
                applied.append({"label": label, "mac": mac, "ip": ip, "action": "created_static"})
        except Exception as exc:
            errors.append(f"{label} ({mac} -> {ip}): {exc}")

    return {
        "ok": len(applied) > 0 and len(errors) == 0,
        "router_ip": clean_ip,
        "applied_count": len(applied),
        "applied": applied,
        "errors": errors,
    }
