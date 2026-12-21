"""Parallel Universal ONVIF & Multi-Brand RTSP Camera Discovery with ARP MAC Address Lookup."""
from __future__ import annotations

import concurrent.futures
import platform
import re
import shutil
import socket
import subprocess
from typing import Any

from wizard.db import load_policy

# Common multi-brand RTSP URI path pairs: (brand, main_path, sub_path)
MULTI_BRAND_RTSP_PROFILES: list[tuple[str, str, str | None]] = [
    ("V380 / V380 Pro", "/live/ch00_0", "/live/ch00_1"),
    ("Hikvision / HiLook", "/Streaming/Channels/101", "/Streaming/Channels/102"),
    ("Dahua / IMOU", "/cam/realmonitor?channel=1&subtype=0", "/cam/realmonitor?channel=1&subtype=1"),
    ("Ezviz", "/h264/ch1/main/av_stream", "/h264/ch1/sub/av_stream"),
    ("Tapo / TP-Link", "/stream1", "/stream2"),
    ("Generic RTSP", "/live/main", "/live/sub"),
]


def _probe_tcp(ip: str, port: int, timeout: float = 0.35) -> bool:
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return True
    except OSError:
        return False


def get_arp_mac_table() -> dict[str, str]:
    """Read OS ARP / neighbor table to map IPv4 -> MAC address (Linux & Windows)."""
    mac_map: dict[str, str] = {}
    try:
        if platform.system() == "Windows":
            res = subprocess.run(["arp", "-a"], capture_output=True, text=True, timeout=5)
            for line in res.stdout.splitlines():
                m = re.search(r"(\d{1,3}(?:\.\d{1,3}){3})\s+([0-9a-fA-F]{2}(?:-[0-9a-fA-F]{2}){5})", line)
                if m:
                    mac_map[m.group(1)] = m.group(2).replace("-", ":").lower()
        else:
            if shutil.which("ip"):
                res = subprocess.run(["ip", "neigh", "show"], capture_output=True, text=True, timeout=5)
                for line in res.stdout.splitlines():
                    m = re.search(r"^(\d{1,3}(?:\.\d{1,3}){3})\s+.*lladdr\s+([0-9a-fA-F:]{17})", line)
                    if m:
                        mac_map[m.group(1)] = m.group(2).lower()
            elif shutil.which("arp"):
                res = subprocess.run(["arp", "-n"], capture_output=True, text=True, timeout=5)
                for line in res.stdout.splitlines():
                    m = re.search(r"(\d{1,3}(?:\.\d{1,3}){3})\s+\S+\s+([0-9a-fA-F:]{17})", line)
                    if m:
                        mac_map[m.group(1)] = m.group(2).lower()
    except Exception:
        pass
    return mac_map


def parse_arp_output(text: str) -> dict[str, str]:
    """Parse Linux `ip neigh` / `arp -n` or Windows `arp -a` output for testing & utility."""
    mac_map: dict[str, str] = {}
    for line in text.splitlines():
        m_win = re.search(r"(\d{1,3}(?:\.\d{1,3}){3})\s+([0-9a-fA-F]{2}(?:-[0-9a-fA-F]{2}){5})", line)
        if m_win:
            mac_map[m_win.group(1)] = m_win.group(2).replace("-", ":").lower()
            continue
        m_nix = re.search(r"(\d{1,3}(?:\.\d{1,3}){3})\s+.*?([0-9a-fA-F]{2}(?::[0-9a-fA-F]{2}){5})", line)
        if m_nix:
            mac_map[m_nix.group(1)] = m_nix.group(2).lower()
    return mac_map


def scan_subnet_ports(
    subnet_prefix: str = "192.168.1",
    start: int = 1,
    end: int = 254,
    timeout: float | None = None,
    max_workers: int | None = None,
) -> list[dict[str, Any]]:
    """Fast parallel TCP scan for RTSP (554) and ONVIF (8899 / 80 / 8000)."""
    disc = load_policy().get("discovery", {})
    t_out = float(timeout if timeout is not None else disc.get("tcp_probe_timeout_sec", 0.35))
    workers = int(max_workers if max_workers is not None else disc.get("tcp_max_workers", 64))
    results: list[dict[str, Any]] = []

    def check_ip(host_num: int) -> dict[str, Any] | None:
        ip = f"{subnet_prefix}.{host_num}"
        rtsp = _probe_tcp(ip, 554, timeout=t_out)
        onvif_8899 = _probe_tcp(ip, 8899, timeout=t_out)
        if not rtsp and not onvif_8899:
            return None
        onvif_port = 8899 if onvif_8899 else (80 if _probe_tcp(ip, 80, timeout=t_out) else (8000 if _probe_tcp(ip, 8000, timeout=t_out) else None))
        return {
            "ip": ip,
            "rtsp_port": 554 if rtsp else None,
            "onvif_port": onvif_port,
        }

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        for item in pool.map(check_ip, range(start, end + 1)):
            if item:
                results.append(item)
    return sorted(results, key=lambda x: tuple(int(p) for p in x["ip"].split(".")))


def ws_discover_ips(timeout: int | None = None) -> list[str]:
    """Discover ONVIF cameras via WS-Discovery multicast."""
    disc = load_policy().get("discovery", {})
    t_out = int(timeout if timeout is not None else disc.get("ws_discovery_timeout_sec", 3))
    ips: list[str] = []
    try:
        from wsdiscovery import Scope
        from wsdiscovery.discovery import ThreadedWSDiscovery as WSDiscovery

        wsd = WSDiscovery()
        wsd.start()
        try:
            services = wsd.searchServices(scopes=[Scope("onvif://www.onvif.org/Profile")], timeout=t_out)
            for svc in services:
                for xaddr in svc.getXAddrs():
                    m = re.search(r"(\d{1,3}(?:\.\d{1,3}){3})", str(xaddr))
                    if m and m.group(1) not in ips:
                        ips.append(m.group(1))
        finally:
            wsd.stop()
    except Exception:
        pass
    return ips


def _attach_rtsp_auth(uri: str | None, user: str, password: str) -> str | None:
    if not uri or not user or "@" in uri:
        return uri
    auth = f"{user}:{password}@" if password else f"{user}@"
    return uri.replace("rtsp://", f"rtsp://{auth}", 1)


def extract_onvif_streams(
    ip: str,
    user: str = "admin",
    password: str = "",
    port: int = 8899,
    timeout: int = 4,
) -> dict[str, str | None]:
    """Extract main & sub RTSP URIs plus brand/model via ONVIF Media Service with strict timeout."""
    main_uri: str | None = None
    sub_uri: str | None = None
    brand: str | None = None
    try:
        from onvif import ONVIFCamera
        from zeep.transports import Transport

        transport = Transport(timeout=timeout, operation_timeout=timeout)
        cam = ONVIFCamera(ip, port, user, password, transport=transport)
        try:
            info = cam.devicemgmt.GetDeviceInformation()
            brand = " ".join(filter(None, [getattr(info, "Manufacturer", ""), getattr(info, "Model", "")])).strip() or None
        except Exception:
            pass

        media = cam.create_media_service()
        profiles = media.GetProfiles()
        if not profiles:
            return {"main": None, "sub": None, "brand": brand}

        main_token = profiles[0].token
        sub_token = None
        for p in profiles:
            name = (getattr(p, "Name", "") or "").lower()
            if any(k in name for k in ("sub", "secondary", "low", "minor", "ch00_1", "102")):
                sub_token = p.token
                break
        if not sub_token and len(profiles) > 1:
            sub_token = profiles[1].token

        setup = {"Stream": "RTP-Unicast", "Transport": {"Protocol": "RTSP"}}
        main_uri = _attach_rtsp_auth(media.GetStreamUri({"StreamSetup": setup, "ProfileToken": main_token}).Uri, user, password)
        if sub_token:
            sub_uri = _attach_rtsp_auth(media.GetStreamUri({"StreamSetup": setup, "ProfileToken": sub_token}).Uri, user, password)
    except Exception:
        pass
    return {"main": main_uri, "sub": sub_uri, "brand": brand}


def probe_rtsp_multibrand_fallback(
    ip: str,
    user: str = "",
    password: str = "",
    rtsp_port: int = 554,
    timeout: int = 3,
) -> dict[str, str | None]:
    """Probe common multi-brand RTSP URLs via ffprobe when ONVIF auth/service is unavailable."""
    ffprobe = shutil.which("ffprobe")
    auth = f"{user}:{password}@" if (user and password) else (f"{user}@" if user else "")
    if ffprobe:
        for brand, main_p, sub_p in MULTI_BRAND_RTSP_PROFILES:
            candidate = f"rtsp://{auth}{ip}:{rtsp_port}{main_p}"
            cmd = [
                ffprobe, "-v", "error", "-rtsp_transport", "tcp",
                "-allowed_media_types", "video",
                "-select_streams", "v:0", "-show_entries", "stream=codec_name",
                "-of", "default=nw=1:nk=1", candidate,
            ]
            try:
                res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
                if res.returncode == 0 and res.stdout.strip():
                    sub_url = f"rtsp://{auth}{ip}:{rtsp_port}{sub_p}" if sub_p else None
                    return {"main": candidate, "sub": sub_url, "brand": brand}
            except Exception:
                continue
    # Default fallback compatible with V380 without credentials
    return {
        "main": f"rtsp://{ip}:{rtsp_port}/live/ch00_0",
        "sub": f"rtsp://{ip}:{rtsp_port}/live/ch00_1",
        "brand": "Generic / V380 (Fallback)",
    }


def discover_all_cameras(
    subnet_prefix: str = "192.168.1",
    user: str = "admin",
    password: str = "",
    probe_fallback: bool = True,
) -> list[dict[str, Any]]:
    """Combine WS-Discovery + parallel TCP scan + ARP MAC lookup + parallel ONVIF/RTSP probe."""
    policy = load_policy()
    disc = policy.get("discovery", {})
    max_prio = int(policy.get("nvr_defaults", {}).get("max_priority_cameras", 8))
    onvif_workers = int(disc.get("onvif_max_workers", 8))
    onvif_timeout = int(disc.get("onvif_probe_timeout_sec", 4))

    scanned = {c["ip"]: c for c in scan_subnet_ports(subnet_prefix)}
    for ip in ws_discover_ips():
        if ip not in scanned:
            scanned[ip] = {"ip": ip, "rtsp_port": 554, "onvif_port": 8899}

    mac_table = get_arp_mac_table()
    sorted_ips = sorted(scanned.keys(), key=lambda s: tuple(int(p) for p in s.split(".")))

    def inspect_one(ip: str) -> dict[str, Any]:
        info = scanned[ip]
        onvif_port = info.get("onvif_port") or 8899
        rtsp_port = info.get("rtsp_port") or 554
        streams = extract_onvif_streams(ip, user=user, password=password, port=onvif_port, timeout=onvif_timeout)
        if not streams["main"] and probe_fallback:
            streams = probe_rtsp_multibrand_fallback(ip, user=user, password=password, rtsp_port=rtsp_port, timeout=3)
        main_url = streams["main"] or f"rtsp://{ip}:{rtsp_port}/live/ch00_0"
        return {
            "ip": ip,
            "mac": mac_table.get(ip, "-"),
            "brand": streams.get("brand") or "ONVIF Camera",
            "main_url": main_url,
            "sub_url": streams.get("sub"),
            "rtsp_port": rtsp_port,
            "onvif_port": onvif_port,
        }

    inspected: list[dict[str, Any]] = []
    if sorted_ips:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(onvif_workers, len(sorted_ips))) as pool:
            inspected = list(pool.map(inspect_one, sorted_ips))

    cameras: list[dict[str, Any]] = []
    for idx, item in enumerate(inspected, start=1):
        cam_name = f"cam_{idx:02d}"
        cameras.append({
            "name": cam_name,
            "cam_path": cam_name,
            "display_name": f"Dapur {idx}",
            "ip": item["ip"],
            "mac": item["mac"],
            "brand": item["brand"],
            "priority": idx <= max_prio,
            "record_mode": "24/7" if idx <= max_prio else "On-Demand",
            "main_url": item["main_url"],
            "sub_url": item["sub_url"],
            "onvif_port": item["onvif_port"],
        })
    return cameras
