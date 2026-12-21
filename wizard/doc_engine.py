"""Publication-grade HTML & A4 PDF Document Engine for BGN NVR Suite.

Generates:
1. Laporan Konfigurasi Teknis & Serah Terima Sistem (5-6 pages A4, zero clipping, repeating headers).
2. Invoice Profesional 1 Halaman A4 (standard 1-Paket format with Terbilang & Bank Transfer info).
"""
from __future__ import annotations

import base64
import hashlib
import mimetypes
import os
import platform
import re
import shutil
import subprocess
import textwrap
from datetime import datetime
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader, select_autoescape

from wizard.db import (
    BASE_DIR,
    export_inventory_index,
    get_kitchen_full,
    load_policy,
    record_document,
)

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
_JINJA = Environment(
    loader=FileSystemLoader(str(TEMPLATES_DIR)),
    autoescape=select_autoescape(["html", "xml"]),
)

_BULAN_ID = [
    "",
    "Januari",
    "Februari",
    "Maret",
    "April",
    "Mei",
    "Juni",
    "Juli",
    "Agustus",
    "September",
    "Oktober",
    "November",
    "Desember",
]

_ANGKA_ID = [
    "",
    "Satu",
    "Dua",
    "Tiga",
    "Empat",
    "Lima",
    "Enam",
    "Tujuh",
    "Delapan",
    "Sembilan",
    "Sepuluh",
    "Sebelas",
]


def format_idr(amount: int | float) -> str:
    """Format integer amount as Indonesian Rupiah (e.g., 'Rp 2.000.000')."""
    val = int(round(amount))
    sign = "- " if val < 0 else ""
    return f"{sign}Rp {abs(val):,}".replace(",", ".")


def format_date_id(iso_date: str) -> str:
    """Convert YYYY-MM-DD to Indonesian long date (e.g., '15 Desember 2026')."""
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})$", (iso_date or "").strip())
    if not m:
        now = datetime.now()
        return f"{now.day} {_BULAN_ID[now.month]} {now.year}"
    y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    month_name = _BULAN_ID[mo] if 1 <= mo <= 12 else str(mo)
    return f"{d} {month_name} {y}"


def _terbilang_core(n: int) -> str:
    if n < 0:
        return "Minus " + _terbilang_core(-n)
    if n < 12:
        return _ANGKA_ID[n]
    if n < 20:
        return f"{_terbilang_core(n - 10)} Belas"
    if n < 100:
        puluh, sisa = divmod(n, 10)
        return f"{_terbilang_core(puluh)} Puluh" + (f" {_terbilang_core(sisa)}" if sisa else "")
    if n < 200:
        sisa = n - 100
        return "Seratus" + (f" {_terbilang_core(sisa)}" if sisa else "")
    if n < 1000:
        ratus, sisa = divmod(n, 100)
        return f"{_terbilang_core(ratus)} Ratus" + (f" {_terbilang_core(sisa)}" if sisa else "")
    if n < 2000:
        sisa = n - 1000
        return "Seribu" + (f" {_terbilang_core(sisa)}" if sisa else "")
    if n < 1_000_000:
        ribu, sisa = divmod(n, 1000)
        return f"{_terbilang_core(ribu)} Ribu" + (f" {_terbilang_core(sisa)}" if sisa else "")
    if n < 1_000_000_000:
        juta, sisa = divmod(n, 1_000_000)
        return f"{_terbilang_core(juta)} Juta" + (f" {_terbilang_core(sisa)}" if sisa else "")
    if n < 1_000_000_000_000:
        miliar, sisa = divmod(n, 1_000_000_000)
        return f"{_terbilang_core(miliar)} Miliar" + (f" {_terbilang_core(sisa)}" if sisa else "")
    triliun, sisa = divmod(n, 1_000_000_000_000)
    return f"{_terbilang_core(triliun)} Triliun" + (f" {_terbilang_core(sisa)}" if sisa else "")


def terbilang_rupiah(amount: int) -> str:
    """Convert Rupiah integer to Indonesian spelled words ending with 'Rupiah'."""
    n = int(round(amount))
    if n == 0:
        return "Nol Rupiah"
    return f"{_terbilang_core(n).strip()} Rupiah"


def _wrap_tree_line(prefix: str, cont_prefix: str, text: str, max_chars: int) -> list[str]:
    """Wrap a tree diagram line strictly within max_chars so PDF <pre> never clips."""
    avail = max(20, max_chars - len(prefix))
    if len(text) <= avail:
        return [prefix + text]
    wrapped = textwrap.wrap(text, width=avail, break_long_words=True, break_on_hyphens=False)
    out = [prefix + wrapped[0]]
    cont_avail = max(20, max_chars - len(cont_prefix))
    for seg in wrapped[1:]:
        for sub in textwrap.wrap(seg, width=cont_avail, break_long_words=True, break_on_hyphens=False):
            out.append(cont_prefix + sub)
    return out


def _summarize_ip_range(cameras: list[dict[str, Any]]) -> str:
    ips = [c["ip"] for c in cameras if c.get("ip")]
    if not ips:
        return "Belum ada kamera terdaftar"
    if len(ips) == 1:
        return ips[0]
    try:
        sorted_ips = sorted(ips, key=lambda s: tuple(int(p) for p in s.split(".")))
    except ValueError:
        sorted_ips = sorted(ips)
    return f"{sorted_ips[0]} s/d {sorted_ips[-1]}"


def build_topology_tree(kitchen: dict[str, Any], max_line_chars: int = 84) -> str:
    """Build vertical A4-safe ASCII network topology tree (guaranteed <= max_line_chars per line)."""
    router_name = kitchen.get("router_name") or "Router Utama Lokasi"
    gw_ip = kitchen.get("gateway_ip") or "192.168.1.1"
    gw_mac = kitchen.get("gateway_mac") or "-"
    ssid = kitchen.get("wifi_ssid") or "LAN/Wi-Fi Lokal"
    band = kitchen.get("wifi_band") or ""
    subnet = kitchen.get("subnet_cidr") or "192.168.1.0/24"
    local_ip = kitchen.get("local_ip") or "127.0.0.1"
    hostname = kitchen.get("hostname") or kitchen.get("sppg_id", "").lower()
    iface = kitchen.get("wifi_iface") or "eth0/wlan0"
    vpn_ip = kitchen.get("vpn_ip") or "-"
    vpn_node = kitchen.get("vpn_node") or kitchen.get("sppg_id", "").lower()
    vpn_srv = kitchen.get("vpn_server") or "https://vpn-cctv.bgn.go.id"
    agent_ver = kitchen.get("agent_version") or "2.8.0"
    agent_st = kitchen.get("agent_status") or "APPROVED"
    sppg_id = kitchen.get("sppg_id") or "-"
    cams = kitchen.get("cameras") or []
    cam_range = _summarize_ip_range(cams)
    tier1 = kitchen.get("tier1_path") or "/mnt/data/rekaman_cctv"
    online_cnt = int(kitchen.get("agent_online_count") or len(cams))

    lines: list[str] = [
        "[ Internet / ISP ]",
        "       |",
        "       v",
    ]
    lines.extend(_wrap_tree_line("[ ", "  ", f"{router_name} ] (GW: {gw_ip} | MAC: {gw_mac})", max_line_chars))
    ssid_meta = f"{band}, {subnet}" if band else subnet
    lines.extend(_wrap_tree_line("  |-- ", "  |   ", f'Jaringan CCTV: SSID "{ssid}" ({ssid_meta})', max_line_chars))
    lines.extend(_wrap_tree_line("  |     |-- ", "  |     |   ", f"Kamera IP ({len(cams)} unit) : {cam_range}", max_line_chars))
    lines.extend(_wrap_tree_line("  |     |   ", "  |     |   ", "Protokol aktif   : RTSP (TCP 554) & ONVIF (TCP 8899)", max_line_chars))
    lines.extend(_wrap_tree_line("  |     +-- ", "  |         ", f"Gateway & NVR    : {local_ip} ({hostname} / {iface})", max_line_chars))
    lines.append("  |")
    lines.extend(_wrap_tree_line("  +-- ", "      ", f"Layanan & Jalur Keluar dari Gateway ({local_ip}):", max_line_chars))
    lines.extend(_wrap_tree_line("        |--> ", "        |    ", "MediaMTX v1.22.1 : RTSP :8554 | HLS :8888 | WebRTC :8889", max_line_chars))
    tier2 = kitchen.get("tier2_path") or ""
    storage_line = f"Storage Tier 1+2 : {tier1} + {tier2}" if tier2 else f"Penyimpanan NVR  : {tier1} (fmp4, Auto-Cleanup)"
    lines.extend(_wrap_tree_line("        |--> ", "        |    ", storage_line, max_line_chars))
    lines.extend(_wrap_tree_line("        |--> ", "        |    ", f"Web Dashboard    : http://{local_ip}:8080 (Login Admin)", max_line_chars))
    lines.extend(_wrap_tree_line("        |--> ", "        |    ", f"VPN BGN Tailscale: {vpn_ip} ({vpn_node}) -> {vpn_srv}", max_line_chars))
    lines.extend(
        _wrap_tree_line(
            "        +--> ",
            "             ",
            f"Agen SIPGN BGN   : onvif-agent v{agent_ver} ({sppg_id}, {agent_st}, {online_cnt}/{len(cams)} ON)",
            max_line_chars,
        )
    )
    if kitchen.get("tunnel_url") and kitchen["tunnel_url"].startswith("http"):
        lines.extend(_wrap_tree_line("        +--> ", "             ", f"Tunnel HTTPS     : {kitchen['tunnel_url']}", max_line_chars))

    return "\n".join(lines)


def compute_storage_estimates(kitchen: dict[str, Any], policy: dict[str, Any]) -> dict[str, Any]:
    """Compute empirical storage retention metrics dynamically from policy_state.json."""
    sm = policy["storage_model"]
    cams = kitchen.get("cameras") or []
    total_cams = max(1, len(cams))
    prio_cams = sum(1 for c in cams if c.get("record_mode") == "24/7")
    ondemand_cams = max(0, len(cams) - prio_cams)

    # Convert kbps -> GB/day per camera: kbps * 1000 / 8 * 86400 / (1024**3)
    def kbps_to_gb_day(kbps: float) -> float:
        return (kbps * 1000.0 / 8.0 * 86400.0) / (1024.0**3)

    main_gb_cam_day = kbps_to_gb_day(float(sm["mainstream_kbps"]))
    sub_gb_cam_day = kbps_to_gb_day(float(sm["substream_kbps"]))
    od_ratio = float(sm["ondemand_activity_ratio"])
    comp_factor = float(sm["archive_compression_factor"])
    target_days = int(sm["target_retention_days"])

    eff_active_cams = prio_cams + (ondemand_cams * od_ratio)
    if eff_active_cams <= 0:
        eff_active_cams = float(total_cams)

    profile = (kitchen.get("recording_stream_profile") or "sub").lower()
    active_gb_cam_day = main_gb_cam_day if profile == "main" else sub_gb_cam_day
    daily_active_gb = eff_active_cams * active_gb_cam_day
    daily_sub_gb = eff_active_cams * sub_gb_cam_day
    daily_all_sub_gb = total_cams * sub_gb_cam_day
    daily_all_main_gb = total_cams * main_gb_cam_day

    tier1_free = float(kitchen.get("tier1_free_gb") or 0.0)
    tier2_free = float(kitchen.get("tier2_free_gb") or 0.0)
    usable_ratio = float(sm["cleanup_trigger_percent"]) / 100.0
    usable_gb = (tier1_free + tier2_free * comp_factor) * usable_ratio

    est_days_active = round(usable_gb / daily_active_gb, 1) if daily_active_gb > 0 and usable_gb > 0 else 0.0
    est_days_sub = round(usable_gb / daily_sub_gb, 1) if daily_sub_gb > 0 and usable_gb > 0 else 0.0

    need_30d_sub_gb = round(daily_all_sub_gb * target_days, 0)
    need_30d_main_gb = round(daily_all_main_gb * target_days, 0)

    return {
        "prio_cams": prio_cams,
        "ondemand_cams": ondemand_cams,
        "profile_label": "Main-Stream HD" if profile == "main" else "Sub-Stream SD (Hemat)",
        "main_kbps": int(sm["mainstream_kbps"]),
        "sub_kbps": int(sm["substream_kbps"]),
        "main_gb_cam_day": round(main_gb_cam_day, 2),
        "sub_gb_cam_day": round(sub_gb_cam_day, 2),
        "daily_active_gb": round(daily_active_gb, 1),
        "daily_sub_gb": round(daily_sub_gb, 1),
        "usable_gb": round(usable_gb, 1),
        "est_days_active": est_days_active,
        "est_days_sub": est_days_sub,
        "target_days": target_days,
        "need_30d_sub_gb": int(need_30d_sub_gb),
        "need_30d_main_gb": int(need_30d_main_gb),
        "cleanup_trigger_percent": float(sm["cleanup_trigger_percent"]),
        "cleanup_target_percent": float(sm["cleanup_target_percent"]),
        "archive_compression_factor": comp_factor,
    }


def _enrich_kitchen_defaults(kitchen: dict[str, Any], policy: dict[str, Any]) -> dict[str, Any]:
    """Ensure any newly created kitchen has full, rich sections for publication-grade PDFs."""
    k = dict(kitchen)
    cams = k.get("cameras") or []
    cam_count = len(cams)
    local_ip = k.get("local_ip") or "127.0.0.1"
    sppg_id = k.get("sppg_id") or "SPPG"
    kname = k.get("kitchen_name") or f"SPPG {sppg_id}"

    if not k.get("executive_summary"):
        k["executive_summary"] = (
            f"Sistem NVR Lokal dan Gateway CCTV BGN pada dapur {kname} (ID Perangkat: {sppg_id}) "
            f"dibangun untuk mengintegrasikan seluruh {cam_count} unit kamera CCTV ke sistem pemantauan nasional "
            f"Badan Gizi Nasional (SIPGN BGN) sekaligus menyediakan server perekam NVR lokal (MediaMTX) "
            f"dan Dashboard Web Monitoring yang stabil untuk operasional 24/7."
        )

    if not k.get("status_summary"):
        k["status_summary"] = (
            f"Seluruh instalasi lokal meliputi konfigurasi {cam_count} kamera RTSP/ONVIF, server NVR MediaMTX, "
            f"Dashboard Web NVR ({local_ip}:8080), VPN BGN ({k.get('vpn_ip') or '-'}), serta Agen BGN "
            f"(onvif-agent v{k.get('agent_version') or '2.8.0'}) telah diselesaikan dan diverifikasi untuk "
            f"diserahterimakan kepada {k.get('owner_name') or 'Mitra Yayasan'} dan Ka. SPPG {k.get('ka_sppg') or '-'}."
        )

    if not k.get("scope_bullets"):
        k["scope_bullets"] = [
            f"Audit & Konfigurasi Gateway: Penyiapan sistem operasi ({k.get('os_name') or 'Ubuntu / Windows'}) untuk operasional 24/7, keamanan akses, dan koneksi jaringan lokal ({local_ip}).",
            f"Integrasi VPN & Agen BGN: Aktivasi VPN Tailscale/Headscale untuk ID SPPG {sppg_id} serta konfigurasi onvif-agent untuk pelaporan dan live capture ke portal SIPGN BGN.",
            f"Deployment NVR Lokal & Web Dashboard: Instalasi MediaMTX (:8554/:8888/:8889) dan Web NVR (:8080) dengan direktori rekaman dedicated {k.get('tier1_path') or '/mnt/data/rekaman_cctv'}.",
            f"Pendataan & Pengujian {cam_count} Kamera: Aktivasi protokol RTSP/ONVIF multi-merk, pemetaan IP & MAC Address, dan verifikasi konektivitas end-to-end.",
        ]

    if not k.get("troubleshooting_logs"):
        k["troubleshooting_logs"] = [
            {
                "component": "Discovery & Standardisasi Stream Kamera",
                "finding": f"Ditemukan {cam_count} unit kamera IP dengan variasi profil RTSP/ONVIF pada jaringan lokal.",
                "solution": "Seluruh kamera distandardisasi melalui MediaMTX lokal (:8554) menggunakan parameter -allowed_media_types video agar stabil dan anti-timeout.",
            },
            {
                "component": "Manajemen Bandwidth Wi-Fi & Koneksi Ganda",
                "finding": "Akses langsung bersamaan dari Web NVR dan onvif-agent BGN dapat membebani slot koneksi RTSP kamera.",
                "solution": "MediaMTX berperan sebagai proxy/relay tunggal lokal sehingga agen BGN dan dashboard Web NVR berbagi stream yang sama tanpa membebani kamera.",
            },
            {
                "component": "Manajemen Penyimpanan & Stabilitas 24/7",
                "finding": "Rekaman kontinyu dan log sistem berisiko memenuhi partisi OS jika tidak dibatasi.",
                "solution": f"Rekaman diarahkan ke {k.get('tier1_path') or '/mnt/data/rekaman_cctv'} dengan Auto-Cleanup >= {policy['storage_model']['cleanup_trigger_percent']:.0f}% serta pembatasan log journald {policy['nvr_defaults']['journald_max_mb']} MB.",
            },
        ]

    if not k.get("services"):
        k["services"] = [
            {
                "service_name": "tailscaled.service",
                "status": "ACTIVE / AUTO",
                "status_variant": "ok",
                "detail": f"VPN BGN aktif ({k.get('vpn_ip') or '-'} / node {k.get('vpn_node') or sppg_id.lower()}) terhubung ke {k.get('vpn_server') or 'server koordinasi BGN'}.",
            },
            {
                "service_name": "onvif-agent.service",
                "status": "ACTIVE / AUTO",
                "status_variant": "ok",
                "detail": f"ONVIF CCTV Edge Agent v{k.get('agent_version') or '2.8.0'} — SPPG ID {sppg_id}, status {k.get('agent_status') or 'APPROVED'}.",
            },
            {
                "service_name": "mediamtx.service",
                "status": "ACTIVE / AUTO",
                "status_variant": "ok",
                "detail": f"Server RTSP (:8554), HLS (:8888), WebRTC (:8889), API (127.0.0.1:9997) dengan rekaman fmp4 di {k.get('tier1_path') or '/mnt/data/rekaman_cctv'}.",
            },
            {
                "service_name": "nvr-web.service",
                "status": "ACTIVE / AUTO",
                "status_variant": "ok",
                "detail": f"Web NVR Dashboard di http://{local_ip}:8080 (Snapshot Grid, Live WebRTC/HLS, Timeline 24 Jam, PTZ, Auto-Cleanup).",
            },
        ]

    if not k.get("credentials"):
        k["credentials"] = [
            {
                "system_name": "Komputer Gateway (Login & SSH)",
                "endpoint": f"{local_ip} (SSH Port 22)",
                "username": k.get("os_user") or "admin",
                "secret_note": "Sesuai kredensial instalasi lokal (wajib dijaga internal)",
            },
            {
                "system_name": "Web NVR Dashboard (Lokal)",
                "endpoint": f"http://localhost:8080 | http://{local_ip}:8080",
                "username": "admin",
                "secret_note": "Default ChangeMe123! (disarankan segera diganti di tab Pengaturan)",
            },
            {
                "system_name": "VPN & Agen BGN (SIPGN)",
                "endpoint": f"{k.get('vpn_server') or 'https://vpn-cctv.bgn.go.id'} | IP VPN: {k.get('vpn_ip') or '-'}",
                "username": f"SPPG ID: {sppg_id}",
                "secret_note": f"Device ID: {k.get('agent_device_id') or '-'} | Status: {k.get('agent_status') or 'APPROVED'}",
            },
        ]

    if not k.get("checklist_items"):
        k["checklist_items"] = [
            f"Verifikasi seluruh {cam_count} kamera tampil stabil pada Dashboard Web NVR (http://{local_ip}:8080) dan berstatus ONLINE di portal SIPGN BGN.",
            "Daftarkan MAC Address seluruh kamera pada fitur DHCP Reservation router lokasi agar IP kamera tidak berubah saat listrik padam.",
            "Pastikan komputer gateway tersambung ke sumber daya stabil (disarankan UPS) dan menggunakan kabel LAN bila memungkinkan.",
            "Ganti password default Web NVR sebelum mengaktifkan akses publik/internet.",
        ]

    if not k.get("maintenance_commands"):
        k["maintenance_commands"] = "\n".join(
            [
                "# 1. Cek status layanan utama NVR & BGN",
                "systemctl status mediamtx nvr-web tailscaled onvif-agent --no-pager",
                "",
                "# 2. Cek konektivitas VPN & server inti BGN",
                "tailscale status && ping -c 4 argus-core-sipgn.bgn.go.id",
                "",
                "# 3. Cek log agen BGN & kapasitas penyimpanan",
                f"journalctl -u onvif-agent.service -n 15 --no-pager && df -h / {k.get('tier1_path') or '/mnt/data'}",
            ]
        )

    if not k.get("invoice_bullets"):
        k["invoice_bullets"] = [
            "Pemeriksaan dan konfigurasi perangkat serta jaringan CCTV.",
            "Konfigurasi DVR/NVR dan kamera IP sesuai kondisi lokasi.",
            "Penyesuaian jaringan, layanan NVR lokal, dan streaming gateway.",
            f"Integrasi dan verifikasi {cam_count} kamera ke layanan/portal SIPGN BGN.",
            "Pengujian konektivitas, optimalisasi sistem, dan dokumentasi teknis.",
            "Serah terima hasil pekerjaan.",
        ]

    return k


def _proof_photo_to_src(photo_path: str) -> str:
    """Convert local proof photo file into self-contained data URI so HTML & headless PDF both render cleanly."""
    if not photo_path:
        return ""
    if photo_path.startswith(("data:", "http://", "https://", "file://")):
        return photo_path
    p = Path(photo_path)
    if p.is_file() and p.stat().st_size <= 8 * 1024 * 1024:
        mime = mimetypes.guess_type(p.name)[0] or "image/jpeg"
        b64 = base64.b64encode(p.read_bytes()).decode("ascii")
        return f"data:{mime};base64,{b64}"
    return photo_path


def render_handover_html(kitchen: dict[str, Any], policy_path: Path | None = None) -> str:
    """Render publication-grade 5-6 page Handover Report HTML."""
    policy = load_policy(policy_path)
    k = _enrich_kitchen_defaults(kitchen, policy)
    if k.get("proof_photo_path"):
        k["proof_photo_path"] = _proof_photo_to_src(str(k["proof_photo_path"]))
    max_chars = int(policy["pdf_layout"]["topology_max_line_chars"])
    topology_text = build_topology_tree(k, max_line_chars=max_chars)
    storage_stats = compute_storage_estimates(k, policy)

    template = _JINJA.get_template("report_handover.html")
    return template.render(
        k=k,
        policy=policy,
        report_date_id=format_date_id(k.get("report_date", "")),
        topology_text=topology_text,
        storage=storage_stats,
        generated_ts=datetime.now().strftime("%d %B %Y %H:%M"),
    )


def render_invoice_html(kitchen: dict[str, Any], policy_path: Path | None = None) -> str:
    """Render crisp 1-page A4 Invoice HTML matching Invoice_Karang_Anyar_2_19_Kamera_Revisi.pdf."""
    policy = load_policy(policy_path)
    k = _enrich_kitchen_defaults(kitchen, policy)

    subtotal = int(k.get("invoice_subtotal_idr") or policy["pricing"]["paket_borongan_idr"])
    discount = min(subtotal, max(0, int(k.get("invoice_discount_idr") or 0)))
    total = int(k.get("invoice_total_idr") if k.get("invoice_total_idr") is not None else max(0, subtotal - discount))
    discount_label = str(k.get("invoice_discount_label") or "").strip() or (
        "Diskon Kemitraan / Penyesuaian" if discount > 0 else "Diskon / Biaya Tambahan"
    )
    benchmark_note = str(k.get("invoice_benchmark_note") or "").strip()
    invoice_tag = str(k.get("invoice_tag") or "").strip()
    invoice_subtitle = str(k.get("invoice_subtitle") or "").strip() or f"Tagihan {policy['vendor']['service_title']}"
    invoice_nego_note = str(k.get("invoice_nego_note") or "").strip()
    inv_date_id = format_date_id(k.get("invoice_date") or k.get("report_date", ""))
    invoice_ref_note = str(k.get("invoice_ref_note") or "").strip() or f"Referensi: Berita Acara Serah Terima ({inv_date_id})"

    template = _JINJA.get_template("report_invoice.html")
    return template.render(
        k=k,
        vendor=policy["vendor"],
        invoice_date_id=inv_date_id,
        invoice_tag=invoice_tag,
        invoice_subtitle=invoice_subtitle,
        invoice_nego_note=invoice_nego_note,
        invoice_ref_note=invoice_ref_note,
        subtotal_fmt=format_idr(subtotal),
        discount_fmt=format_idr(-discount) if discount > 0 else "Rp 0",
        discount_has_value=discount > 0,
        discount_label=discount_label,
        benchmark_note=benchmark_note,
        total_fmt=format_idr(total),
        terbilang=terbilang_rupiah(total),
        is_paid=(k.get("payment_status") or "").strip().lower() == "lunas",
    )


def find_pdf_browser() -> str | None:
    """Locate Chromium-based browser on Linux or Windows for direct A4 PDF rendering."""
    for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "msedge"):
        found = shutil.which(name)
        if found:
            return found
    if platform.system() == "Windows":
        candidates = [
            Path(os.environ.get("PROGRAMFILES", r"C:\Program Files")) / "Google/Chrome/Application/chrome.exe",
            Path(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")) / "Google/Chrome/Application/chrome.exe",
            Path(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")) / "Microsoft/Edge/Application/msedge.exe",
            Path(os.environ.get("PROGRAMFILES", r"C:\Program Files")) / "Microsoft/Edge/Application/msedge.exe",
        ]
        for c in candidates:
            if c.exists():
                return str(c)
    return None


def count_pdf_pages(pdf_path: Path) -> int:
    """Count pages in a PDF using pdfinfo if available, with pure-Python fallback."""
    if not pdf_path.exists():
        return 0
    if shutil.which("pdfinfo"):
        res = subprocess.run(["pdfinfo", str(pdf_path)], capture_output=True, text=True, timeout=10)
        if res.returncode == 0:
            m = re.search(r"^Pages:\s+(\d+)", res.stdout, re.MULTILINE)
            if m:
                return int(m.group(1))
    raw = pdf_path.read_bytes()
    matches = re.findall(rb"/Type\s*/Page\b(?!s)", raw)
    return len(matches)


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def render_html_to_pdf(html_path: Path, pdf_path: Path, browser_override: str | None = None) -> tuple[bool, int, str]:
    """Render an HTML file directly to A4 PDF without browser print dialog."""
    browser = browser_override or find_pdf_browser()
    if not browser:
        return False, 0, "Browser headless (Chrome/Chromium/Edge) tidak ditemukan di sistem."

    cmd = [
        browser,
        "--headless",
        "--disable-gpu",
        "--no-pdf-header-footer",
        f"--print-to-pdf={pdf_path}",
    ]
    if platform.system() == "Linux" and os.geteuid() == 0:
        cmd.insert(1, "--no-sandbox")
    cmd.append(html_path.resolve().as_uri())

    res = subprocess.run(cmd, capture_output=True, text=True, timeout=45)
    if not pdf_path.exists() or pdf_path.stat().st_size < 1024:
        return False, 0, (res.stderr or res.stdout or "Gagal merender PDF")[-400:]
    pages = count_pdf_pages(pdf_path)
    return True, pages, "OK"


def generate_kitchen_documents(
    sppg_id: str,
    reports_dir: Path | None = None,
    db_path: Path | None = None,
    policy_path: Path | None = None,
) -> dict[str, Any]:
    """Generate per-kitchen archival folder with HTML + A4 PDFs, update SQLite & CSV/MD index."""
    kitchen = get_kitchen_full(sppg_id, db_path=db_path)
    if not kitchen:
        raise ValueError(f"Dapur dengan SPPG ID '{sppg_id}' tidak ditemukan di database.")

    root_reports = reports_dir or (BASE_DIR / "reports")
    folder_name = kitchen["folder_name"]
    out_dir = root_reports / folder_name
    out_dir.mkdir(parents=True, exist_ok=True)

    sppg = kitchen["sppg_id"]
    clean_slug = re.sub(r"[^A-Za-z0-9]+", "_", kitchen["kitchen_name"]).strip("_")

    h_html_path = out_dir / f"Laporan_Konfigurasi_dan_Serah_Terima_{sppg}_RAHASIA.html"
    h_pdf_path = out_dir / f"Laporan_Konfigurasi_dan_Serah_Terima_{sppg}_RAHASIA.pdf"
    i_html_path = out_dir / f"Invoice_{sppg}_{clean_slug}.html"
    i_pdf_path = out_dir / f"Invoice_{sppg}_{clean_slug}.pdf"

    h_html_path.write_text(render_handover_html(kitchen, policy_path=policy_path), encoding="utf-8")
    i_html_path.write_text(render_invoice_html(kitchen, policy_path=policy_path), encoding="utf-8")

    h_ok, h_pages, h_msg = render_html_to_pdf(h_html_path, h_pdf_path)
    i_ok, i_pages, i_msg = render_html_to_pdf(i_html_path, i_pdf_path)

    h_sha = file_sha256(h_pdf_path) if h_ok else file_sha256(h_html_path)
    i_sha = file_sha256(i_pdf_path) if i_ok else file_sha256(i_html_path)

    record_document(
        kitchen["id"],
        "handover",
        str(h_html_path),
        str(h_pdf_path) if h_ok else "",
        h_pages,
        h_sha,
        db_path=db_path,
    )
    record_document(
        kitchen["id"],
        "invoice",
        str(i_html_path),
        str(i_pdf_path) if i_ok else "",
        i_pages,
        i_sha,
        db_path=db_path,
    )

    index_files = export_inventory_index(reports_dir=root_reports, db_path=db_path)

    return {
        "ok": True,
        "sppg_id": sppg,
        "kitchen_name": kitchen["kitchen_name"],
        "folder": str(out_dir),
        "handover": {
            "html": str(h_html_path),
            "pdf": str(h_pdf_path) if h_ok else None,
            "pdf_ok": h_ok,
            "pages": h_pages,
            "sha256": h_sha,
            "message": h_msg,
        },
        "invoice": {
            "html": str(i_html_path),
            "pdf": str(i_pdf_path) if i_ok else None,
            "pdf_ok": i_ok,
            "pages": i_pages,
            "sha256": i_sha,
            "message": i_msg,
        },
        "inventory_index": index_files,
    }
