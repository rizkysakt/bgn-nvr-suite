"""Automated Pre-Sales Free Audit Engine for SPPG BGN CCTV Readiness (/audit).

100% read-only from technician laptop: detects LAN/Wi-Fi, scans cameras & dedicated NVRs,
probes RTSP/ONVIF streams, computes Kepka BGN 63573/2026 readiness score, and exports
a clean 2-page A4 PDF audit report.
"""
from __future__ import annotations

import datetime
import html
import json
import re
import shutil
import socket
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

SUITE_DIR = Path(__file__).resolve().parent.parent
POLICY_PATH = SUITE_DIR / "policy_state.json"


def load_audit_policy() -> dict[str, Any]:
    default = {
        "juknis_min_cameras": 10,
        "wifi_24ghz_warn_cameras": 14,
        "tcp_timeout_sec": 0.35,
        "ffprobe_timeout_sec": 3.5,
        "tcp_max_workers": 64,
        "ffprobe_max_workers": 6,
        "nvr_ports": {"34567": "Xihancam / XMEye NVR", "8000": "Hikvision NVR", "37777": "Dahua NVR"},
    }
    try:
        if POLICY_PATH.exists():
            data = json.loads(POLICY_PATH.read_text(encoding="utf-8"))
            ap = data.get("audit_preset", {})
            if isinstance(ap, dict):
                default.update(ap)
    except Exception:
        pass
    return default


def detect_local_network() -> dict[str, str]:
    info = {
        "subnet": "192.168.1.0/24",
        "prefix": "192.168.1",
        "gateway": "192.168.1.1",
        "local_ip": "",
        "interface": "",
        "ssid": "-",
        "band": "-",
    }
    try:
        route = subprocess.check_output(["ip", "route"], text=True, timeout=3)
        m = re.search(r"default via (\d+\.\d+\.\d+\.\d+)\s+dev\s+(\S+)(?:.*src\s+(\d+\.\d+\.\d+\.\d+))?", route)
        if m:
            gw, iface, src = m.group(1), m.group(2), m.group(3) or ""
            prefix = ".".join(gw.split(".")[:3])
            info.update({"gateway": gw, "interface": iface, "local_ip": src, "prefix": prefix, "subnet": f"{prefix}.0/24"})
    except Exception:
        pass
    # Instant Wi-Fi SSID & Band detection via `iw dev` (<5ms, no slow wifi rescan)
    try:
        iw_out = subprocess.check_output(["iw", "dev"], text=True, timeout=2)
        m_ssid = re.search(r"^\s*ssid\s+(.+)$", iw_out, re.M)
        if m_ssid and m_ssid.group(1).strip():
            info["ssid"] = m_ssid.group(1).strip()
        m_ch = re.search(r"^\s*channel\s+(\d+)\s+\((\d+)\s*MHz\)", iw_out, re.M)
        if m_ch:
            ch, mhz = m_ch.group(1), int(m_ch.group(2))
            band_lbl = "5 GHz" if mhz >= 5000 else ("2.4 GHz" if mhz >= 2400 else f"{mhz} MHz")
            info["band"] = f"{band_lbl} (Ch {ch})"
    except Exception:
        pass
    # Fallback via active NetworkManager connection (instant, no scan)
    if info["ssid"] == "-":
        try:
            nm = subprocess.check_output(["nmcli", "-t", "-f", "NAME,TYPE,DEVICE", "connection", "show", "--active"], text=True, timeout=2)
            for ln in nm.splitlines():
                parts = ln.split(":")
                if len(parts) >= 2 and "wireless" in parts[1]:
                    info["ssid"] = parts[0]
                    break
        except Exception:
            pass
    return info


def _get_arp_mac_map() -> dict[str, str]:
    """Read local ARP table (ip -> lowercase MAC) for physical device deduplication."""
    macs: dict[str, str] = {}
    try:
        out = subprocess.check_output(["ip", "neigh"], text=True, timeout=2)
        for ln in out.splitlines():
            m = re.match(r"^(\d+\.\d+\.\d+\.\d+)\s+.*lladdr\s+([0-9a-fA-F:]{17})", ln)
            if m:
                macs[m.group(1)] = m.group(2).lower()
    except Exception:
        pass
    return macs


def _probe_rtsp_candidates(ip: str, ports: list[int], timeout_sec: float) -> tuple[str, str, str]:
    is_v380_port = 8899 in ports
    candidates = [
        (f"rtsp://{ip}:554/live/ch00_0", "V380 Pro"),
        (f"rtsp://admin:admin@{ip}:554/live/ch00_0", "V380 Pro"),
        (f"rtsp://admin:@{ip}:554/h264/ch1/main/av_stream", "V380 / ONVIF" if is_v380_port else "Xihancam / ONVIF"),
        (f"rtsp://admin:admin@{ip}:554/h264/ch1/main/av_stream", "V380 / ONVIF" if is_v380_port else "Xihancam / ONVIF"),
        (f"rtsp://admin:admin@{ip}:554/Streaming/Channels/101", "Hikvision / ONVIF"),
        (f"rtsp://admin:admin@{ip}:554/cam/realmonitor?channel=1&subtype=0", "Dahua / ONVIF"),
    ]
    for url, brand in candidates:
        try:
            r = subprocess.run(
                [
                    "ffprobe", "-v", "error", "-rtsp_transport", "tcp",
                    "-select_streams", "v:0",
                    "-show_entries", "stream=codec_name,width,height",
                    "-of", "csv=p=0", url,
                ],
                capture_output=True, text=True, timeout=timeout_sec,
            )
            out = (r.stdout or "").strip().splitlines()
            if out and ("h264" in out[0] or "hevc" in out[0]):
                return url, brand, out[0].strip()
        except Exception:
            pass
    return "", "", ""


def compute_readiness_score(
    supported_count: int,
    needs_config_count: int,
    locked_manual_count: int,
    nvr_count: int,
    policy: dict[str, Any] | None = None,
) -> dict[str, Any]:
    pol = policy or load_audit_policy()
    min_cams = max(1, int(pol.get("juknis_min_cameras", 10)))
    warn_24 = int(pol.get("wifi_24ghz_warn_cameras", 14))

    effective = supported_count + int(needs_config_count * 0.5)
    raw_score = min(100, int(round((effective / min_cams) * 100)))
    if locked_manual_count > 0 and supported_count < min_cams:
        raw_score = max(10, raw_score - min(15, locked_manual_count * 2))

    if supported_count >= min_cams:
        verdict = "SIAP INTEGRASI LANGSUNG"
        verdict_level = "ok"
    elif supported_count + needs_config_count >= min_cams:
        verdict = "SIAP DENGAN KONFIGURASI RTSP/ONVIF"
        verdict_level = "warn"
    else:
        verdict = "PERLU PENAMBAHAN / PENGGANTIAN KAMERA"
        verdict_level = "danger"

    recs: list[str] = []
    shortfall = max(0, min_cams - (supported_count + needs_config_count))
    if shortfall > 0:
        recs.append(f"Tambahkan atau ganti minimal {shortfall} unit kamera berkemampuan RTSP/ONVIF (min. 720p/3MP) untuk memenuhi target {min_cams} titik Juknis BGN.")
    if needs_config_count > 0:
        recs.append(f"Aktifkan RTSP/ONVIF & verifikasi kredensial pada {needs_config_count} unit kamera yang port-nya sudah terbuka.")
    if locked_manual_count > 0:
        recs.append(f"Tercatat {locked_manual_count} unit kamera fisik terkunci (non-RTSP/V360 lama) yang tidak dapat ditarik ke SIPGN BGN; disarankan penggantian bertahap.")
    if nvr_count > 0:
        recs.append("Terdeteksi NVR Dedicated di jaringan — gunakan skema Split-Storage (HDD NVR tetap utama, Gateway VM menyatukan tampilan >8 kamera + koneksi SIPGN).")
    if supported_count + needs_config_count >= warn_24:
        recs.append(f"Jumlah kamera aktif tinggi (≥{warn_24} unit) — WAJIB hubungkan PC Gateway via Kabel LAN atau Wi-Fi 5 GHz + aktifkan mode sourceOnDemand agar Wi-Fi 2.4 GHz tidak jenuh.")
    if not recs:
        recs.append("Infrastruktur kamera siap langsung diintegrasikan ke Server SIPGN BGN menggunakan PC eksisting dapur (tanpa perlu belanja Mini PC / NVR baru).")

    return {
        "score": raw_score,
        "verdict": verdict,
        "verdict_level": verdict_level,
        "juknis_min_cameras": min_cams,
        "shortfall_cameras": shortfall,
        "recommendations": recs,
    }


def run_automated_audit(
    kitchen_name: str = "Calon Dapur SPPG",
    location: str = "Kalimantan Utara",
    locked_manual_count: int = 0,
) -> dict[str, Any]:
    pol = load_audit_policy()
    net = detect_local_network()
    prefix = net["prefix"]
    tcp_timeout = float(pol.get("tcp_timeout_sec", 0.35))
    ff_timeout = float(pol.get("ffprobe_timeout_sec", 3.5))
    nvr_ports = {int(k): str(v) for k, v in (pol.get("nvr_ports") or {}).items()}
    scan_ports = sorted(set([554, 8899, 8080] + list(nvr_ports.keys())))

    def _tcp_probe(ip: str):
        hits = []
        for port in scan_ports:
            s = socket.socket()
            s.settimeout(tcp_timeout)
            try:
                if s.connect_ex((ip, port)) == 0:
                    hits.append(port)
            except Exception:
                pass
            finally:
                s.close()
        return (ip, hits) if hits else None

    with ThreadPoolExecutor(max_workers=int(pol.get("tcp_max_workers", 64))) as ex:
        raw_hits = [
            r for r in ex.map(_tcp_probe, [f"{prefix}.{i}" for i in range(1, 255)])
            if r and r[0] != net.get("local_ip")
        ]

    arp_macs = _get_arp_mac_map()
    seen_macs: set[str] = set()
    devices: list[dict[str, Any]] = []
    cam_candidates: list[tuple[str, list[int]]] = []
    for ip, ports in raw_hits:
        mac = arp_macs.get(ip, "")
        if mac and mac in seen_macs:
            continue
        if mac:
            seen_macs.add(mac)
        matched_nvr = [nvr_ports[p] for p in ports if p in nvr_ports]
        if matched_nvr and 8080 not in ports and 8899 not in ports:
            devices.append({
                "ip": ip,
                "mac": mac,
                "ports": ports,
                "category": "NVR_DEDICATED",
                "brand": matched_nvr[0],
                "resolution": "-",
                "rtsp_url": "",
                "note": "Unit NVR Dedicated (HDD internal siap jadi Tier-1 Storage)",
            })
        elif 554 in ports or 8899 in ports:
            cam_candidates.append((ip, ports))

    def _inspect_cam(item: tuple[str, list[int]]) -> dict[str, Any]:
        ip, ports = item
        url, brand, res = _probe_rtsp_candidates(ip, ports, ff_timeout)
        if url:
            return {
                "ip": ip,
                "mac": arp_macs.get(ip, ""),
                "ports": ports,
                "category": "SUPPORT_SIPGN",
                "brand": brand,
                "resolution": res,
                "rtsp_url": url,
                "note": "Siap langsung dihubungkan ke Server SIPGN BGN",
            }
        return {
            "ip": ip,
            "mac": arp_macs.get(ip, ""),
            "ports": ports,
            "category": "NEEDS_CONFIG",
            "brand": "V380 / ONVIF" if 8899 in ports else "IP Camera (RTSP/ONVIF Terbuka)",
            "resolution": "-",
            "rtsp_url": "",
            "note": "Port terbuka — perlu verifikasi password / aktifkan RTSP di aplikasi",
        }

    if cam_candidates:
        with ThreadPoolExecutor(max_workers=int(pol.get("ffprobe_max_workers", 6))) as ex:
            devices.extend(list(ex.map(_inspect_cam, cam_candidates)))

    supported = sum(1 for d in devices if d["category"] == "SUPPORT_SIPGN")
    needs_cfg = sum(1 for d in devices if d["category"] == "NEEDS_CONFIG")
    nvrs = sum(1 for d in devices if d["category"] == "NVR_DEDICATED")
    locked = max(0, int(locked_manual_count or 0))
    scoring = compute_readiness_score(supported, needs_cfg, locked, nvrs, pol)

    return {
        "ok": True,
        "timestamp": datetime.datetime.now().strftime("%d %b %Y %H:%M WITA"),
        "kitchen_name": (kitchen_name or "Calon Dapur SPPG").strip(),
        "location": (location or "Kalimantan Utara").strip(),
        "network": net,
        "summary": {
            "supported_count": supported,
            "needs_config_count": needs_cfg,
            "locked_manual_count": locked,
            "nvr_count": nvrs,
            "total_detected": len(devices),
        },
        "scoring": scoring,
        "devices": devices,
    }


def render_audit_report_html(audit: dict[str, Any]) -> str:
    k_name = html.escape(str(audit.get("kitchen_name") or "Calon Dapur SPPG"))
    loc = html.escape(str(audit.get("location") or "Kalimantan Utara"))
    ts = html.escape(str(audit.get("timestamp") or ""))
    net = audit.get("network") or {}
    sm = audit.get("summary") or {}
    sc = audit.get("scoring") or {}
    devs = audit.get("devices") or []

    score_color = "#15803d" if sc.get("verdict_level") == "ok" else ("#b45309" if sc.get("verdict_level") == "warn" else "#b91c1c")
    dev_rows = []
    for i, d in enumerate(devs, 1):
        cat = d.get("category", "")
        badge = (
            '<span style="color:#15803d;font-weight:700;">✅ SUPPORT SIPGN</span>' if cat == "SUPPORT_SIPGN"
            else ('<span style="color:#1d4ed8;font-weight:700;">📼 NVR DEDICATED</span>' if cat == "NVR_DEDICATED"
                  else '<span style="color:#b45309;font-weight:700;">⚠️ PERLU KONFIG</span>')
        )
        dev_rows.append(
            f"<tr><td>{i}</td><td><code>{html.escape(str(d.get('ip','')))}</code></td>"
            f"<td>{badge}</td><td>{html.escape(str(d.get('brand','')))}</td>"
            f"<td>{html.escape(str(d.get('resolution','-')))}</td>"
            f"<td>{html.escape(str(d.get('note','')))}</td></tr>"
        )
    if not dev_rows:
        dev_rows.append('<tr><td colspan="6" style="text-align:center;color:#64748b;">Tidak ada perangkat RTSP/ONVIF aktif terdeteksi pada subnet saat audit.</td></tr>')

    recs_html = "".join(f"<li>{html.escape(str(r))}</li>" for r in (sc.get("recommendations") or []))

    return f"""<!DOCTYPE html>
<html lang="id">
<head>
<meta charset="utf-8">
<title>Laporan Audit Kesiapan CCTV SIPGN BGN — {k_name}</title>
<style>
  @page {{ size: A4; margin: 16mm 15mm; }}
  body {{ font-family: 'Segoe UI', Arial, sans-serif; color: #1e293b; font-size: 9.5pt; line-height: 1.48; margin: 0; }}
  .page {{ page-break-after: always; }}
  .page:last-child {{ page-break-after: auto; }}
  .header {{ display: flex; justify-content: space-between; align-items: flex-start; border-bottom: 2.5px solid #0f172a; padding-bottom: 10px; margin-bottom: 14px; }}
  .title {{ font-size: 14pt; font-weight: 800; color: #0f172a; }}
  .sub {{ font-size: 8.8pt; color: #475569; margin-top: 3px; }}
  .tag {{ background: #eff6ff; color: #1d4ed8; border: 1px solid #bfdbfe; font-size: 8pt; font-weight: 700; padding: 3px 9px; border-radius: 4px; }}
  .kpi-grid {{ display: grid; grid-template-columns: repeat(4, 1fr); gap: 8px; margin: 12px 0; }}
  .kpi {{ border: 1px solid #cbd5e1; border-radius: 6px; padding: 9px 10px; background: #f8fafc; }}
  .kpi .v {{ font-size: 15pt; font-weight: 800; color: #0f172a; }}
  .kpi .l {{ font-size: 7.8pt; color: #475569; }}
  h2 {{ font-size: 11pt; color: #0f172a; border-left: 4px solid #2563eb; padding-left: 8px; margin: 14px 0 8px; }}
  table {{ width: 100%; border-collapse: collapse; margin: 8px 0 12px; font-size: 8.5pt; }}
  th, td {{ border: 1px solid #cbd5e1; padding: 5px 7px; text-align: left; }}
  th {{ background: #f1f5f9; font-weight: 700; }}
  .box {{ background: #f8fafc; border: 1px solid #cbd5e1; border-radius: 6px; padding: 10px 12px; margin: 10px 0; }}
  .cta {{ background: #0f172a; color: #fff; border-radius: 8px; padding: 12px 14px; margin-top: 14px; }}
</style>
</head>
<body>
<div class="page">
  <div class="header">
    <div>
      <div class="title">LAPORAN AUDIT KESIAPAN INFRASTRUKTUR CCTV SIPGN</div>
      <div class="sub">Evaluasi Teknis Non-Invasif · Acuan Standar Kepka BGN No. 63573/2026</div>
    </div>
    <span class="tag">TECHNICAL AUDIT</span>
  </div>

  <table>
    <tr><th style="width:28%;">Nama Dapur / Calon Klien</th><td><b>{k_name}</b> ({loc})</td></tr>
    <tr><th>Waktu Audit</th><td>{ts}</td></tr>
    <tr><th>Jaringan Terdeteksi</th><td>SSID: <code>{html.escape(str(net.get('ssid','-')))}</code> ({html.escape(str(net.get('band','-')))}), Subnet: <code>{html.escape(str(net.get('subnet','-')))}</code>, Gateway: <code>{html.escape(str(net.get('gateway','-')))}</code></td></tr>
    <tr><th>Status Kesiapan BGN</th><td><b style="color:{score_color};">{html.escape(str(sc.get('verdict','-')))} (Skor: {sc.get('score',0)}/100)</b></td></tr>
  </table>

  <div class="kpi-grid">
    <div class="kpi"><div class="v" style="color:#15803d;">{sm.get('supported_count',0)}</div><div class="l">Kamera Support SIPGN</div></div>
    <div class="kpi"><div class="v" style="color:#b45309;">{sm.get('needs_config_count',0)}</div><div class="l">Perlu Konfig RTSP</div></div>
    <div class="kpi"><div class="v" style="color:#b91c1c;">{sm.get('locked_manual_count',0)}</div><div class="l">Terkunci / Non-RTSP</div></div>
    <div class="kpi"><div class="v" style="color:#1d4ed8;">{sm.get('nvr_count',0)}</div><div class="l">NVR Dedicated</div></div>
  </div>

  <h2>1. Hasil Pemindaian Perangkat CCTV &amp; NVR di Jaringan</h2>
  <table>
    <tr><th style="width:5%;">No</th><th style="width:15%;">IP Lokal</th><th style="width:20%;">Status Audit</th><th style="width:18%;">Merek / Tipe</th><th style="width:14%;">Resolusi</th><th>Catatan Teknis</th></tr>
    {''.join(dev_rows)}
  </table>
</div>

<div class="page">
  <h2>2. Rekomendasi Teknis &amp; Langkah Integrasi ke Server SIPGN BGN</h2>
  <div class="box">
    <ul style="margin:4px 0; padding-left:18px;">{recs_html}</ul>
  </div>

  <h2>3. Solusi Efisien Tanpa Pembelian Hardware Berlebihan (CCTV MBG 2.0)</h2>
  <div class="box">
    Berdasarkan kebijakan <b>CCTV MBG 2.0</b> BGN, dapur dapat mengoptimalkan PC/laptop dan CCTV eksisting yang sudah mendukung RTSP/ONVIF tanpa wajib langsung membeli Mini PC atau NVR baru. Seluruh sistem kami dilengkapi:
    <ul style="margin:6px 0 0; padding-left:18px;">
      <li><b>Integrasi Penuh ke Portal SIPGN BGN</b> (VPN Tailscale + ONVIF Edge Agent <code>APPROVED</code>).</li>
      <li><b>Dasbor Web NVR Layar Penuh (Lokal &amp; Akses HP/Laptop Owner dari Rumah)</b> tanpa batas 8 kamera.</li>
      <li><b>Auto-Start Pasca Mati Lampu</b> + optimasi bandwidth Wi-Fi agar seluruh kamera tetap stabil 24 jam.</li>
      <li><b>Laporan Konfigurasi &amp; Berita Acara Serah Terima (BAST 5 Halaman)</b> siap audit KPPG/BGN.</li>
    </ul>
  </div>

  <div class="cta">
    <div style="font-size:10.5pt; font-weight:800;">Koordinasi Teknis &amp; Implementasi Integrasi SIPGN BGN</div>
    <div style="font-size:8.8pt; color:#cbd5e1; margin-top:4px;">
      <b>Rizky Putera</b> — Konsultan &amp; Integrator Infrastruktur CCTV/NVR SIPGN (Kalimantan Utara)<br>
      WhatsApp: <b>0800-0000-0000</b> · Portofolio: 7+ Unit SPPG Aktif &amp; Terverifikasi Server BGN.
    </div>
  </div>
</div>
</body>
</html>"""


def export_audit_pdf(audit: dict[str, Any]) -> bytes:
    html_str = render_audit_report_html(audit)
    chrome = shutil.which("google-chrome") or shutil.which("chromium") or shutil.which("chromium-browser")
    if not chrome:
        raise RuntimeError("Browser headless (google-chrome/chromium) tidak ditemukan untuk cetak PDF.")
    with tempfile.TemporaryDirectory() as td:
        hpath = Path(td) / "audit.html"
        ppath = Path(td) / "audit.pdf"
        hpath.write_text(html_str, encoding="utf-8")
        subprocess.run(
            [chrome, "--headless", "--disable-gpu", "--no-sandbox", f"--print-to-pdf={ppath}", "--no-pdf-header-footer", str(hpath)],
            check=True, capture_output=True, timeout=30,
        )
        return ppath.read_bytes()
