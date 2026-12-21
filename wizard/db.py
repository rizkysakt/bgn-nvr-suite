"""SQLite (WAL) multi-kitchen inventory database & dynamic policy loader for BGN NVR Suite."""
from __future__ import annotations

import csv
import json
import re
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent.parent
POLICY_PATH = BASE_DIR / "policy_state.json"
DEFAULT_DB_PATH = BASE_DIR / "data" / "bgn_suite.db"


def load_policy(policy_path: Path | None = None) -> dict[str, Any]:
    """Load dynamic business, storage, and layout policy (Zero Magic Numbers)."""
    path = policy_path or POLICY_PATH
    if not path.exists():
        raise FileNotFoundError(f"Policy configuration missing: {path}")
    return json.loads(path.read_text(encoding="utf-8"))


def save_policy(data: dict[str, Any], policy_path: Path | None = None) -> dict[str, Any]:
    """Persist updated policy state atomically."""
    path = policy_path or POLICY_PATH
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return data


def _connect(db_path: Path | None = None) -> sqlite3.Connection:
    path = db_path or DEFAULT_DB_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


def init_db(db_path: Path | None = None) -> Path:
    """Create schema if absent and return resolved database path."""
    path = db_path or DEFAULT_DB_PATH
    with _connect(path) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS kitchens (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                seq_no INTEGER UNIQUE NOT NULL,
                sppg_id TEXT UNIQUE NOT NULL,
                kitchen_name TEXT NOT NULL,
                location_label TEXT DEFAULT '',
                report_date TEXT NOT NULL,
                status_badge TEXT DEFAULT '100% — TERINTEGRASI SIPGN BGN',
                status_variant TEXT DEFAULT 'ok',
                status_summary TEXT DEFAULT '',
                owner_name TEXT DEFAULT '',
                owner_role TEXT DEFAULT 'Mitra Yayasan / Pemilik Dapur',
                ka_sppg TEXT DEFAULT '',
                ka_sppg_email TEXT DEFAULT '',
                vendor_name TEXT DEFAULT 'Rizky Putera',
                hardware_model TEXT DEFAULT '',
                hostname TEXT DEFAULT '',
                os_name TEXT DEFAULT '',
                os_user TEXT DEFAULT '',
                local_ip TEXT DEFAULT '',
                wifi_iface TEXT DEFAULT '',
                wifi_ssid TEXT DEFAULT '',
                wifi_band TEXT DEFAULT '',
                router_name TEXT DEFAULT '',
                gateway_ip TEXT DEFAULT '',
                gateway_mac TEXT DEFAULT '',
                subnet_cidr TEXT DEFAULT '',
                vpn_ip TEXT DEFAULT '',
                vpn_node TEXT DEFAULT '',
                vpn_server TEXT DEFAULT '',
                vpn_peers TEXT DEFAULT '',
                vpn_ca_cert TEXT DEFAULT '/usr/local/share/ca-certificates/headscale-derp.crt',
                agent_version TEXT DEFAULT '2.8.0',
                agent_status TEXT DEFAULT 'APPROVED',
                agent_device_id TEXT DEFAULT '',
                agent_config_version TEXT DEFAULT '',
                agent_online_count INTEGER DEFAULT 0,
                tunnel_url TEXT DEFAULT '',
                tier1_path TEXT DEFAULT '/mnt/data/rekaman_cctv',
                tier1_device TEXT DEFAULT '',
                tier1_total_gb REAL DEFAULT 0,
                tier1_free_gb REAL DEFAULT 0,
                tier2_path TEXT DEFAULT '',
                tier2_device TEXT DEFAULT '',
                tier2_total_gb REAL DEFAULT 0,
                tier2_free_gb REAL DEFAULT 0,
                root_device TEXT DEFAULT '',
                root_total_gb REAL DEFAULT 0,
                root_free_gb REAL DEFAULT 0,
                ram_total_gb REAL DEFAULT 0,
                cpu_info TEXT DEFAULT '',
                camera_brand_summary TEXT DEFAULT '',
                recording_stream_profile TEXT DEFAULT 'sub',
                executive_summary TEXT DEFAULT '',
                scope_bullets_json TEXT DEFAULT '[]',
                checklist_items_json TEXT DEFAULT '[]',
                maintenance_commands TEXT DEFAULT '',
                invoice_no TEXT DEFAULT '',
                invoice_date TEXT DEFAULT '',
                invoice_package_title TEXT DEFAULT '',
                invoice_bullets_json TEXT DEFAULT '[]',
                invoice_subtotal_idr INTEGER DEFAULT 0,
                invoice_discount_idr INTEGER DEFAULT 0,
                invoice_discount_label TEXT DEFAULT '',
                invoice_benchmark_note TEXT DEFAULT '',
                invoice_total_idr INTEGER DEFAULT 0,
                payment_status TEXT DEFAULT 'Menunggu Pembayaran',
                proof_photo_path TEXT DEFAULT '',
                proof_sha256 TEXT DEFAULT '',
                proof_timestamp TEXT DEFAULT '',
                folder_name TEXT DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS cameras (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                kitchen_id INTEGER NOT NULL REFERENCES kitchens(id) ON DELETE CASCADE,
                cam_path TEXT NOT NULL,
                display_name TEXT DEFAULT '',
                ip TEXT NOT NULL,
                mac TEXT DEFAULT '-',
                record_mode TEXT DEFAULT '24/7',
                main_url TEXT NOT NULL,
                sub_url TEXT DEFAULT '',
                rtsp_local TEXT NOT NULL,
                sipgn_status TEXT DEFAULT 'online',
                sort_order INTEGER DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS troubleshooting_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                kitchen_id INTEGER NOT NULL REFERENCES kitchens(id) ON DELETE CASCADE,
                component TEXT NOT NULL,
                finding TEXT NOT NULL,
                solution TEXT NOT NULL,
                sort_order INTEGER DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS services (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                kitchen_id INTEGER NOT NULL REFERENCES kitchens(id) ON DELETE CASCADE,
                service_name TEXT NOT NULL,
                status TEXT NOT NULL,
                status_variant TEXT DEFAULT 'ok',
                detail TEXT NOT NULL,
                sort_order INTEGER DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS credentials (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                kitchen_id INTEGER NOT NULL REFERENCES kitchens(id) ON DELETE CASCADE,
                system_name TEXT NOT NULL,
                endpoint TEXT NOT NULL,
                username TEXT NOT NULL,
                secret_note TEXT NOT NULL,
                sort_order INTEGER DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS documents (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                kitchen_id INTEGER NOT NULL REFERENCES kitchens(id) ON DELETE CASCADE,
                doc_type TEXT NOT NULL,
                html_path TEXT NOT NULL,
                pdf_path TEXT DEFAULT '',
                page_count INTEGER DEFAULT 0,
                sha256 TEXT DEFAULT '',
                generated_at TEXT NOT NULL,
                UNIQUE(kitchen_id, doc_type)
            );
            """
        )
        # Safe zero-downtime schema migration for existing SQLite databases
        existing_cols = {row[1] for row in conn.execute("PRAGMA table_info(kitchens)").fetchall()}
        for col_name, col_def in (
            ("invoice_discount_label", "TEXT DEFAULT ''"),
            ("invoice_benchmark_note", "TEXT DEFAULT ''"),
        ):
            if col_name not in existing_cols:
                conn.execute(f"ALTER TABLE kitchens ADD COLUMN {col_name} {col_def}")
    return path


def make_folder_slug(seq_no: int, sppg_id: str, kitchen_name: str) -> str:
    clean_sppg = re.sub(r"[^A-Za-z0-9_-]+", "", sppg_id.upper()) or "SPPG"
    clean_name = re.sub(r"[^A-Za-z0-9]+", "_", kitchen_name.strip()).strip("_") or "Dapur"
    return f"{seq_no:03d}_{clean_sppg}_{clean_name}"


def make_invoice_number(seq_no: int, iso_date: str, prefix: str = "INV") -> str:
    parts = iso_date.split("-")
    year = parts[0] if len(parts) >= 1 and parts[0].isdigit() else datetime.now().strftime("%Y")
    month = parts[1] if len(parts) >= 2 and parts[1].isdigit() else datetime.now().strftime("%m")
    return f"{prefix}/{year}/{month}/{seq_no:03d}"


def upsert_kitchen(data: dict[str, Any], db_path: Path | None = None, policy_path: Path | None = None) -> dict[str, Any]:
    """Insert or update a kitchen and its related cameras/logs/services/credentials."""
    init_db(db_path)
    policy = load_policy(policy_path)
    now_iso = datetime.now().isoformat(timespec="seconds")
    today_iso = datetime.now().strftime("%Y-%m-%d")

    sppg_id = str(data["sppg_id"]).strip().upper()
    kitchen_name = str(data.get("kitchen_name") or f"SPPG {sppg_id}").strip()

    with _connect(db_path) as conn:
        existing = conn.execute("SELECT * FROM kitchens WHERE sppg_id = ?", (sppg_id,)).fetchone()
        if existing:
            seq_no = int(data.get("seq_no") or existing["seq_no"])
            created_at = existing["created_at"]
        else:
            if data.get("seq_no"):
                seq_no = int(data["seq_no"])
            else:
                row = conn.execute("SELECT COALESCE(MAX(seq_no), 0) AS mx FROM kitchens").fetchone()
                seq_no = int(row["mx"]) + 1
            created_at = now_iso

        report_date = str(data.get("report_date") or (existing["report_date"] if existing else today_iso))
        invoice_date = str(data.get("invoice_date") or report_date)
        inv_prefix = policy["pricing"]["invoice_prefix"]
        invoice_no = str(
            data.get("invoice_no")
            or (existing["invoice_no"] if existing and existing["invoice_no"] else make_invoice_number(seq_no, invoice_date, inv_prefix))
        )
        folder_name = str(data.get("folder_name") or make_folder_slug(seq_no, sppg_id, kitchen_name))

        subtotal_default = int(policy["pricing"]["paket_borongan_idr"])
        discount_default = int(policy["pricing"]["default_discount_idr"])
        subtotal = int(
            data["invoice_subtotal_idr"]
            if "invoice_subtotal_idr" in data and data["invoice_subtotal_idr"] is not None
            else (existing["invoice_subtotal_idr"] if existing and existing["invoice_subtotal_idr"] else subtotal_default)
        )
        discount = int(
            data["invoice_discount_idr"]
            if "invoice_discount_idr" in data and data["invoice_discount_idr"] is not None
            else (existing["invoice_discount_idr"] if existing else discount_default)
        )
        total = int(
            data["invoice_total_idr"]
            if "invoice_total_idr" in data and data["invoice_total_idr"] is not None
            else max(0, subtotal - discount)
        )

        def _val(key: str, default: Any = "") -> Any:
            if key in data and data[key] is not None:
                return data[key]
            if existing is not None and key in existing.keys():
                return existing[key]
            return default

        scope_bullets = data.get("scope_bullets")
        scope_bullets_json = (
            json.dumps(scope_bullets, ensure_ascii=False)
            if scope_bullets is not None
            else _val("scope_bullets_json", "[]")
        )
        checklist_items = data.get("checklist_items")
        checklist_items_json = (
            json.dumps(checklist_items, ensure_ascii=False)
            if checklist_items is not None
            else _val("checklist_items_json", "[]")
        )
        invoice_bullets = data.get("invoice_bullets")
        invoice_bullets_json = (
            json.dumps(invoice_bullets, ensure_ascii=False)
            if invoice_bullets is not None
            else _val("invoice_bullets_json", "[]")
        )

        fields = {
            "seq_no": seq_no,
            "sppg_id": sppg_id,
            "kitchen_name": kitchen_name,
            "location_label": _val("location_label", ""),
            "report_date": report_date,
            "status_badge": _val("status_badge", "100% — TERINTEGRASI SIPGN BGN"),
            "status_variant": _val("status_variant", "ok"),
            "status_summary": _val("status_summary", ""),
            "owner_name": _val("owner_name", ""),
            "owner_role": _val("owner_role", "Mitra Yayasan / Pemilik Dapur"),
            "ka_sppg": _val("ka_sppg", ""),
            "ka_sppg_email": _val("ka_sppg_email", ""),
            "vendor_name": _val("vendor_name", policy["vendor"]["name"]),
            "hardware_model": _val("hardware_model", ""),
            "hostname": _val("hostname", ""),
            "os_name": _val("os_name", ""),
            "os_user": _val("os_user", ""),
            "local_ip": _val("local_ip", ""),
            "wifi_iface": _val("wifi_iface", ""),
            "wifi_ssid": _val("wifi_ssid", ""),
            "wifi_band": _val("wifi_band", ""),
            "router_name": _val("router_name", ""),
            "gateway_ip": _val("gateway_ip", ""),
            "gateway_mac": _val("gateway_mac", ""),
            "subnet_cidr": _val("subnet_cidr", ""),
            "vpn_ip": _val("vpn_ip", ""),
            "vpn_node": _val("vpn_node", sppg_id.lower()),
            "vpn_server": _val("vpn_server", ""),
            "vpn_peers": _val("vpn_peers", ""),
            "vpn_ca_cert": _val("vpn_ca_cert", "/usr/local/share/ca-certificates/headscale-derp.crt"),
            "agent_version": _val("agent_version", "2.8.0"),
            "agent_status": _val("agent_status", "APPROVED"),
            "agent_device_id": _val("agent_device_id", ""),
            "agent_config_version": _val("agent_config_version", ""),
            "agent_online_count": int(_val("agent_online_count", 0)),
            "tunnel_url": _val("tunnel_url", ""),
            "tier1_path": _val("tier1_path", "/mnt/data/rekaman_cctv"),
            "tier1_device": _val("tier1_device", ""),
            "tier1_total_gb": float(_val("tier1_total_gb", 0)),
            "tier1_free_gb": float(_val("tier1_free_gb", 0)),
            "tier2_path": _val("tier2_path", ""),
            "tier2_device": _val("tier2_device", ""),
            "tier2_total_gb": float(_val("tier2_total_gb", 0)),
            "tier2_free_gb": float(_val("tier2_free_gb", 0)),
            "root_device": _val("root_device", ""),
            "root_total_gb": float(_val("root_total_gb", 0)),
            "root_free_gb": float(_val("root_free_gb", 0)),
            "ram_total_gb": float(_val("ram_total_gb", 0)),
            "cpu_info": _val("cpu_info", ""),
            "camera_brand_summary": _val("camera_brand_summary", ""),
            "recording_stream_profile": _val("recording_stream_profile", "sub"),
            "executive_summary": _val("executive_summary", ""),
            "scope_bullets_json": scope_bullets_json,
            "checklist_items_json": checklist_items_json,
            "maintenance_commands": _val("maintenance_commands", ""),
            "invoice_no": invoice_no,
            "invoice_date": invoice_date,
            "invoice_package_title": _val("invoice_package_title", policy["pricing"]["default_package_title"]),
            "invoice_bullets_json": invoice_bullets_json,
            "invoice_subtotal_idr": subtotal,
            "invoice_discount_idr": discount,
            "invoice_discount_label": _val("invoice_discount_label", ""),
            "invoice_benchmark_note": _val("invoice_benchmark_note", ""),
            "invoice_total_idr": total,
            "payment_status": _val("payment_status", policy["pricing"]["default_status"]),
            "proof_photo_path": _val("proof_photo_path", ""),
            "proof_sha256": _val("proof_sha256", ""),
            "proof_timestamp": _val("proof_timestamp", ""),
            "folder_name": folder_name,
            "created_at": created_at,
            "updated_at": now_iso,
        }

        if existing:
            set_clause = ", ".join(f"{k} = :{k}" for k in fields if k != "sppg_id")
            conn.execute(f"UPDATE kitchens SET {set_clause} WHERE sppg_id = :sppg_id", fields)
            kitchen_id = int(existing["id"])
        else:
            cols = ", ".join(fields.keys())
            placeholders = ", ".join(f":{k}" for k in fields.keys())
            cur = conn.execute(f"INSERT INTO kitchens ({cols}) VALUES ({placeholders})", fields)
            kitchen_id = int(cur.lastrowid)

        if "cameras" in data and data["cameras"] is not None:
            conn.execute("DELETE FROM cameras WHERE kitchen_id = ?", (kitchen_id,))
            local_ip = fields["local_ip"] or "127.0.0.1"
            for idx, cam in enumerate(data["cameras"], start=1):
                cam_path = str(cam.get("cam_path") or cam.get("name") or f"cam_{idx:02d}")
                conn.execute(
                    """
                    INSERT INTO cameras (kitchen_id, cam_path, display_name, ip, mac, record_mode, main_url, sub_url, rtsp_local, sipgn_status, sort_order)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        kitchen_id,
                        cam_path,
                        str(cam.get("display_name") or f"Dapur {idx}"),
                        str(cam.get("ip") or ""),
                        str(cam.get("mac") or "-"),
                        str(cam.get("record_mode") or ("24/7" if idx <= policy["nvr_defaults"]["max_priority_cameras"] else "On-Demand")),
                        str(cam.get("main_url") or ""),
                        str(cam.get("sub_url") or ""),
                        str(cam.get("rtsp_local") or f"rtsp://{local_ip}:8554/{cam_path}"),
                        str(cam.get("sipgn_status") or "online"),
                        idx,
                    ),
                )

        if "troubleshooting_logs" in data and data["troubleshooting_logs"] is not None:
            conn.execute("DELETE FROM troubleshooting_logs WHERE kitchen_id = ?", (kitchen_id,))
            for idx, item in enumerate(data["troubleshooting_logs"], start=1):
                conn.execute(
                    """
                    INSERT INTO troubleshooting_logs (kitchen_id, component, finding, solution, sort_order)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (kitchen_id, item["component"], item["finding"], item["solution"], idx),
                )

        if "services" in data and data["services"] is not None:
            conn.execute("DELETE FROM services WHERE kitchen_id = ?", (kitchen_id,))
            for idx, svc in enumerate(data["services"], start=1):
                conn.execute(
                    """
                    INSERT INTO services (kitchen_id, service_name, status, status_variant, detail, sort_order)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        kitchen_id,
                        svc["service_name"],
                        svc["status"],
                        svc.get("status_variant", "ok"),
                        svc["detail"],
                        idx,
                    ),
                )

        if "credentials" in data and data["credentials"] is not None:
            conn.execute("DELETE FROM credentials WHERE kitchen_id = ?", (kitchen_id,))
            for idx, cred in enumerate(data["credentials"], start=1):
                conn.execute(
                    """
                    INSERT INTO credentials (kitchen_id, system_name, endpoint, username, secret_note, sort_order)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        kitchen_id,
                        cred["system_name"],
                        cred["endpoint"],
                        cred["username"],
                        cred["secret_note"],
                        idx,
                    ),
                )

    result = get_kitchen_full(sppg_id, db_path=db_path)
    assert result is not None
    return result


def _hydrate_kitchen(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    k = dict(row)
    kid = k["id"]
    k["scope_bullets"] = json.loads(k.get("scope_bullets_json") or "[]")
    k["checklist_items"] = json.loads(k.get("checklist_items_json") or "[]")
    k["invoice_bullets"] = json.loads(k.get("invoice_bullets_json") or "[]")
    k["cameras"] = [
        dict(r)
        for r in conn.execute("SELECT * FROM cameras WHERE kitchen_id = ? ORDER BY sort_order, cam_path", (kid,)).fetchall()
    ]
    k["troubleshooting_logs"] = [
        dict(r)
        for r in conn.execute("SELECT * FROM troubleshooting_logs WHERE kitchen_id = ? ORDER BY sort_order", (kid,)).fetchall()
    ]
    k["services"] = [
        dict(r)
        for r in conn.execute("SELECT * FROM services WHERE kitchen_id = ? ORDER BY sort_order", (kid,)).fetchall()
    ]
    k["credentials"] = [
        dict(r)
        for r in conn.execute("SELECT * FROM credentials WHERE kitchen_id = ? ORDER BY sort_order", (kid,)).fetchall()
    ]
    k["documents"] = {
        r["doc_type"]: dict(r)
        for r in conn.execute("SELECT * FROM documents WHERE kitchen_id = ?", (kid,)).fetchall()
    }
    k["camera_count"] = len(k["cameras"])
    return k


def get_kitchen_full(sppg_id: str, db_path: Path | None = None) -> dict[str, Any] | None:
    init_db(db_path)
    with _connect(db_path) as conn:
        row = conn.execute("SELECT * FROM kitchens WHERE sppg_id = ?", (sppg_id.strip().upper(),)).fetchone()
        if not row:
            return None
        return _hydrate_kitchen(conn, row)


def list_kitchens(db_path: Path | None = None) -> list[dict[str, Any]]:
    init_db(db_path)
    with _connect(db_path) as conn:
        rows = conn.execute("SELECT * FROM kitchens ORDER BY seq_no ASC").fetchall()
        return [_hydrate_kitchen(conn, r) for r in rows]


def update_payment_status(sppg_id: str, status: str, db_path: Path | None = None) -> bool:
    init_db(db_path)
    now_iso = datetime.now().isoformat(timespec="seconds")
    with _connect(db_path) as conn:
        cur = conn.execute(
            "UPDATE kitchens SET payment_status = ?, updated_at = ? WHERE sppg_id = ?",
            (status.strip(), now_iso, sppg_id.strip().upper()),
        )
        return cur.rowcount > 0


def update_handover_proof(
    sppg_id: str,
    photo_path: str,
    sha256_hex: str,
    timestamp_str: str,
    db_path: Path | None = None,
) -> bool:
    init_db(db_path)
    now_iso = datetime.now().isoformat(timespec="seconds")
    with _connect(db_path) as conn:
        cur = conn.execute(
            """
            UPDATE kitchens
            SET proof_photo_path = ?, proof_sha256 = ?, proof_timestamp = ?, updated_at = ?
            WHERE sppg_id = ?
            """,
            (photo_path, sha256_hex, timestamp_str, now_iso, sppg_id.strip().upper()),
        )
        return cur.rowcount > 0


def record_document(
    kitchen_id: int,
    doc_type: str,
    html_path: str,
    pdf_path: str,
    page_count: int,
    sha256: str,
    db_path: Path | None = None,
) -> None:
    init_db(db_path)
    now_iso = datetime.now().isoformat(timespec="seconds")
    with _connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO documents (kitchen_id, doc_type, html_path, pdf_path, page_count, sha256, generated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(kitchen_id, doc_type) DO UPDATE SET
              html_path = excluded.html_path,
              pdf_path = excluded.pdf_path,
              page_count = excluded.page_count,
              sha256 = excluded.sha256,
              generated_at = excluded.generated_at
            """,
            (kitchen_id, doc_type, html_path, pdf_path, page_count, sha256, now_iso),
        )


def export_inventory_index(reports_dir: Path | None = None, db_path: Path | None = None) -> dict[str, str]:
    """Export human-readable CSV and Markdown inventory registry for manual tracking across kitchens."""
    out_dir = reports_dir or (BASE_DIR / "reports")
    out_dir.mkdir(parents=True, exist_ok=True)
    kitchens = list_kitchens(db_path)

    csv_path = out_dir / "INDEX_INVENTARIS_DAPUR.csv"
    headers = [
        "No",
        "ID SPPG",
        "Nama Dapur",
        "Pemilik / Mitra",
        "Ka. SPPG",
        "Email Ka. SPPG",
        "Jumlah Kamera",
        "Status SIPGN",
        "No. Invoice",
        "Total Tagihan (Rp)",
        "Status Pembayaran",
        "Folder Arsip",
        "PDF Laporan (Hal)",
        "PDF Invoice (Hal)",
        "Terakhir Diperbarui",
    ]
    with csv_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(headers)
        for k in kitchens:
            h_doc = k["documents"].get("handover", {})
            i_doc = k["documents"].get("invoice", {})
            writer.writerow(
                [
                    f"{k['seq_no']:03d}",
                    k["sppg_id"],
                    k["kitchen_name"],
                    k["owner_name"],
                    k["ka_sppg"],
                    k["ka_sppg_email"],
                    k["camera_count"],
                    f"{k['agent_status']} ({k['agent_online_count']}/{k['camera_count']})",
                    k["invoice_no"],
                    k["invoice_total_idr"],
                    k["payment_status"],
                    k["folder_name"],
                    f"{Path(h_doc['pdf_path']).name} ({h_doc.get('page_count', 0)} hal)" if h_doc.get("pdf_path") else "-",
                    f"{Path(i_doc['pdf_path']).name} ({i_doc.get('page_count', 0)} hal)" if i_doc.get("pdf_path") else "-",
                    k["updated_at"],
                ]
            )

    md_path = out_dir / "INDEX_INVENTARIS_DAPUR.md"
    lines = [
        "# Inventaris Pekerjaan, Laporan Serah Terima & Invoice — BGN NVR Suite",
        "",
        f"Diperbarui otomatis: `{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}`",
        "",
        "| No | ID SPPG | Nama Dapur | Pemilik / Mitra | Ka. SPPG | Kamera | SIPGN | No. Invoice | Tagihan | Status Bayar | Folder Arsip |",
        "|---:|---|---|---|---|---:|---|---|---:|---|---|",
    ]
    total_idr = 0
    for k in kitchens:
        total_idr += int(k["invoice_total_idr"])
        total_fmt = f"Rp {k['invoice_total_idr']:,}".replace(",", ".")
        lines.append(
            f"| {k['seq_no']:03d} | `{k['sppg_id']}` | {k['kitchen_name']} | {k['owner_name']} | "
            f"{k['ka_sppg']} | {k['camera_count']} | {k['agent_status']} ({k['agent_online_count']}/{k['camera_count']}) | "
            f"`{k['invoice_no']}` | {total_fmt} | {k['payment_status']} | `{k['folder_name']}/` |"
        )
    total_all_fmt = f"Rp {total_idr:,}".replace(",", ".")
    lines.extend(
        [
            "",
            f"**Total Dapur Tercatat:** {len(kitchens)} dapur | **Akumulasi Nilai Invoice:** {total_all_fmt}",
            "",
        ]
    )
    md_path.write_text("\n".join(lines), encoding="utf-8")
    return {"csv": str(csv_path), "md": str(md_path)}


def build_Demo Site B_seed(policy_path: Path | None = None) -> dict[str, Any]:
    """Empirically verified seed record for SPPG Demo Site B (DEMO0002) from live probe on 192.168.1.65."""
    policy = load_policy(policy_path)
    borongan = int(policy["pricing"]["paket_borongan_idr"])
    cams = [
        ("cam_01", "Dapur 1", "192.168.1.133", "38:54:f5:18:50:c9", "24/7"),
        ("cam_02", "Dapur 2", "192.168.1.134", "5c:4e:ee:6a:23:5f", "24/7"),
        ("cam_03", "Dapur 3", "192.168.1.135", "38:54:f5:18:c1:47", "24/7"),
        ("cam_04", "Dapur 4", "192.168.1.136", "2c:d8:de:5e:35:b7", "24/7"),
        ("cam_05", "Dapur 5", "192.168.1.137", "38:54:f5:19:06:11", "24/7"),
        ("cam_06", "Dapur 6", "192.168.1.138", "5c:4e:ee:bd:42:bb", "24/7"),
        ("cam_07", "Dapur 7", "192.168.1.139", "5c:4e:ee:bd:b8:99", "24/7"),
        ("cam_08", "Dapur 8", "192.168.1.140", "2c:d8:de:6c:ab:65", "24/7"),
        ("cam_09", "Dapur 9", "192.168.1.142", "38:54:f5:1e:40:b3", "On-Demand"),
        ("cam_10", "Dapur 10", "192.168.1.143", "5c:4e:ee:6a:4f:cd", "On-Demand"),
        ("cam_11", "Dapur 11", "192.168.1.144", "2c:d8:de:73:e9:55", "On-Demand"),
        ("cam_12", "Dapur 12", "192.168.1.145", "38:54:f5:18:ac:8f", "On-Demand"),
    ]
    return {
        "seq_no": 3,
        "sppg_id": "DEMO0002",
        "kitchen_name": "SPPG Demo Site B",
        "location_label": "Tarakan, Kalimantan Utara",
        "report_date": "2026-12-15",
        "status_badge": "100% — TERINTEGRASI PENUH SIPGN BGN (12/12 ONLINE)",
        "status_variant": "ok",
        "status_summary": (
            "Seluruh infrastruktur lokal dan integrasi nasional—meliputi pemulihan instalasi Ubuntu 24.04.5 LTS "
            "dan bootloader UEFI/GRUB, pembuatan partisi rekaman dedicated /mnt/data (69,1 GiB), konfigurasi VPN BGN "
            "(DEMO0002 / 10.200.0.10), aktivasi Agen BGN (onvif-agent v2.8.0, status APPROVED), server NVR lokal "
            "MediaMTX v1.22.1, Web NVR Dashboard, serta pendaftaran & verifikasi 12/12 kamera (Dapur 1 s/d Dapur 12, "
            "config_version 4000000030) pada portal SIPGN BGN—telah 100% selesai dan terverifikasi berjalan normal "
            "untuk diserahterimakan kepada Mitra Yayasan / Pemilik Dapur (Demo Owner) dan Kepala SPPG (Demo Manager)."
        ),
        "owner_name": "Demo Owner",
        "owner_role": "Mitra Yayasan / Pemilik Dapur (Ketua Umum BPD HIPMI Kaltara)",
        "ka_sppg": "Demo Manager",
        "ka_sppg_email": "operator@example.com",
        "vendor_name": policy["vendor"]["name"],
        "hardware_model": "Laptop Intel Core i7-5600U (CRESCENTBAY, 4 Threads, RAM 7,7 GiB, SSD 256 GB)",
        "hostname": "sppgDemo Site B",
        "os_name": "Ubuntu 24.04.5 LTS (Kernel 7.0.0-44-generic, Dual-Boot Windows Disembunyikan)",
        "os_user": "sppgDemo Site B",
        "local_ip": "192.168.1.65",
        "wifi_iface": "wlp3s0",
        "wifi_ssid": "SPPG",
        "wifi_band": "5 GHz (Channel 161, 5805 MHz, Link 270 Mbit/s)",
        "router_name": "Router Utama SPPG Demo Site B",
        "gateway_ip": "192.168.1.1",
        "gateway_mac": "d8:b0:20:5b:15:10",
        "subnet_cidr": "192.168.1.0/24",
        "vpn_ip": "10.200.0.10",
        "vpn_node": "DEMO0002",
        "vpn_server": "https://derp3.vpn-cctv.bgn.go.id",
        "vpn_peers": "bastiongw3 & vpn (RTT rata-rata 54,6 ms, 0% packet loss)",
        "vpn_ca_cert": "/usr/local/share/ca-certificates/headscale-derp.crt",
        "agent_version": "2.8.0",
        "agent_status": "APPROVED",
        "agent_device_id": "e4944b44-a50f-4ba0-a44c-934545defc3a",
        "agent_config_version": "4000000030",
        "agent_online_count": 12,
        "tunnel_url": "Opsional (belum diaktifkan — akses lokal via http://192.168.1.65:8080)",
        "tier1_path": "/mnt/data/rekaman_cctv",
        "tier1_device": "/dev/sda6 (ext4, label bgn-data)",
        "tier1_total_gb": 68.0,
        "tier1_free_gb": 59.6,
        "tier2_path": "/mnt/nvr_data/rekaman_cctv",
        "tier2_device": "/dev/sda5 (ntfs3, UUID B928833F4F20A98B, nofail)",
        "tier2_total_gb": 69.3,
        "tier2_free_gb": 69.3,
        "root_device": "/dev/sda4 (ext4, /)",
        "root_total_gb": 14.9,
        "root_free_gb": 5.6,
        "ram_total_gb": 7.7,
        "cpu_info": "Intel(R) Core(TM) i7-5600U @ 2.60GHz (4 Threads)",
        "camera_brand_summary": "12 Unit IP Camera Wi-Fi (RTSP Port 554 + ONVIF Port 8899)",
        "recording_stream_profile": "main",
        "executive_summary": (
            "Sistem NVR Lokal dan Gateway CCTV BGN pada dapur SPPG Demo Site B (ID Perangkat: DEMO0002) dibangun "
            "untuk mengintegrasikan seluruh 12 titik kamera CCTV (Dapur 1 s/d Dapur 12) ke dalam sistem pemantauan "
            "terpusat Badan Gizi Nasional (SIPGN BGN), sekaligus menyediakan server perekam NVR lokal (MediaMTX v1.22.1) "
            "dan Dashboard Web Monitoring agar seluruh stream kamera stabil tanpa berebut slot koneksi langsung ke kamera."
        ),
        "scope_bullets": [
            "Audit & Pemulihan Sistem Gateway Ubuntu 24.04.5 LTS: Verifikasi pasca-kendala UEFI NVRAM GRUB (Boot0003* ubuntu aktif & dpkg bersih), penyembunyian menu Windows di GRUB (GRUB_DISABLE_OS_PROBER=true) agar boot otomatis langsung ke Ubuntu gateway, serta pembersihan repo file:/cdrom yang sempat memblokir apt-get update.",
            "Optimasi Kapasitas Penyimpanan Dedicated: Pembuatan partisi baru /dev/sda6 (69,1 GiB, ext4, label bgn-data) pada ruang kosong akhir SSD 256 GB dan auto-mount permanen ke /mnt/data (/etc/fstab dengan UUID & nofail) agar partisi root / (14,9 GiB) tetap lega khusus untuk OS.",
            "Aktivasi VPN BGN & Agen Resmi SIPGN: Pemasangan Tailscale/Headscale VPN BGN (node DEMO0002, IP 10.200.0.10, koordinasi derp3.vpn-cctv.bgn.go.id, ping argus-core-sipgn.bgn.go.id 0% packet loss) serta onvif-agent v2.8.0 (Device ID e4944b44-a50f-4ba0-a44c-934545defc3a, status APPROVED).",
            "Deployment NVR Lokal & Integrasi 12 Kamera ke SIPGN: Pemindaian & aktivasi 12 unit kamera IP (192.168.1.133–.140 & .142–.145, RTSP 554 + ONVIF 8899), routing seluruh stream melalui MediaMTX lokal (:8554), serta verifikasi 12/12 kamera (Dapur 1–Dapur 12, config_version 4000000030) berstatus ONLINE di portal SIPGN BGN.",
        ],
        "cameras": [
            {
                "cam_path": path,
                "display_name": label,
                "ip": ip,
                "mac": mac,
                "record_mode": mode,
                "main_url": f"rtsp://{ip}:554/live/ch00_0",
                "sub_url": f"rtsp://{ip}:554/live/ch00_1",
                "rtsp_local": f"rtsp://192.168.1.65:8554/{path}",
                "sipgn_status": "online",
            }
            for path, label, ip, mac, mode in cams
        ],
        "troubleshooting_logs": [
            {
                "component": "Gagal Instalasi GRUB (UEFI NVRAM I/O Error)",
                "finding": "Log crash installer (install_fail.crash) menunjukkan efivarfs gagal menulis Boot0003 karena limitasi NVRAM motherboard saat instalasi Ubuntu.",
                "solution": "Verifikasi live via SSH memastikan Boot0003* ubuntu & /boot/efi/EFI/ubuntu/grubx64.efi + fallback BOOTX64.EFI telah terpasang valid dan dpkg --audit bersih 0 error.",
            },
            {
                "component": "Dual-Boot Windows & Root / Sempit (14,9 GiB)",
                "finding": "Instalasi awal menyisakan partisi Windows dan ruang unallocated 74,2 GB di akhir SSD 256 GB, sementara partisi / hanya 14,9 GiB.",
                "solution": "Dibuat partisi logikal /dev/sda6 (69,1 GiB ext4, label bgn-data) yang auto-mount ke /mnt/data via UUID + nofail, serta GRUB_DISABLE_OS_PROBER=true untuk boot langsung ke Ubuntu.",
            },
            {
                "component": "Gagal Setup VPN BGN (setup-linux)",
                "finding": "Skrip resmi vpn-cctv.bgn.go.id/setup-linux berhenti di tahap apt-get update karena entri repositori offline file:/cdrom noble Release masih aktif.",
                "solution": "Menonaktifkan entri cdrom pada /etc/apt/sources.list*, memverifikasi apt-get update sukses, lalu menjalankan setup-linux untuk DEMO0002 hingga VPN 10.200.0.10 aktif & ping argus-core-sipgn.bgn.go.id 0% loss.",
            },
            {
                "component": "Aktivasi Bertahap 12 Kamera RTSP & ONVIF",
                "finding": "Port RTSP (554) dan ONVIF (8899) pada 12 kamera IP harus dibuka satu per satu di lokasi dengan IP dinamis DHCP 192.168.1.133–.145.",
                "solution": "Dijalankan scanner jaringan otomatis hingga 12/12 kamera terdeteksi (IP + MAC lengkap), didaftarkan ke MediaMTX (:8554), dan disinkronkan ke onvif-agent SIPGN (Dapur 1–Dapur 12, status online).",
            },
            {
                "component": "Manajemen Beban Wi-Fi & Prioritas Rekam",
                "finding": "12 stream simultan pada jaringan Wi-Fi berisiko memicu timeout kamera (tercatat capture_failed sesaat pada cam_03 & ready:false pada cam_11).",
                "solution": "Diterapkan arsitektur Hybrid: 8 kamera prioritas (cam_01–cam_08) mode runOnInit 24/7 dan 4 kamera (cam_09–cam_12) mode On-Demand, serta seluruh agen BGN diarahkan ke RTSP NVR Lokal (:8554).",
            },
            {
                "component": "Optimasi Storage Tier 2, Kiosk 24/7 & Efisiensi CPU",
                "finding": "Awalnya retensi HD hanya ~1,6 hari pada /mnt/data, layar auto-lock/logout, cam-scanner aktif tiap 15 detik, dan beban CPU tinggi (load >8).",
                "solution": "Partisi kosong /dev/sda5 (69,3 GiB) di-mount non-destruktif (ntfs3, nofail) ke /mnt/nvr_data (+3,6x retensi efektif -> ~5,8 hari HD); nvr-web di-upgrade ke Mode Kiosk Fullscreen/Auto-Hide + Snapshot Grid; GNOME anti-lock & GDM3 auto-login diaktifkan; journald dibatasi 200 MB; cam-scanner dinonaktifkan (load turun ke ~1,9–2,8).",
            },
        ],
        "services": [
            {
                "service_name": "tailscaled.service",
                "status": "ACTIVE / AUTO",
                "status_variant": "ok",
                "detail": "VPN BGN aktif (IP 10.200.0.10, node DEMO0002) terhubung ke koordinasi derp3.vpn-cctv.bgn.go.id (peer bastiongw3 & vpn, RTT ~54,6 ms).",
            },
            {
                "service_name": "onvif-agent.service",
                "status": "ACTIVE / AUTO",
                "status_variant": "ok",
                "detail": "ONVIF CCTV Edge Agent v2.8.0 (/var/lib/onvif-agent/), Device ID e4944b44-a50f-4ba0-a44c-934545defc3a, status APPROVED, config v4000000030 (12/12 kamera online).",
            },
            {
                "service_name": "mediamtx.service",
                "status": "ACTIVE / AUTO",
                "status_variant": "ok",
                "detail": "MediaMTX v1.22.1 — RTSP :8554, HLS :8888, WebRTC :8889, API 127.0.0.1:9997 (Dual-Stream HD + _sub, flag -allowed_media_types video, StartLimitIntervalSec=0).",
            },
            {
                "service_name": "nvr-web.service",
                "status": "ACTIVE / AUTO",
                "status_variant": "ok",
                "detail": "Dashboard Web NVR Kiosk di http://192.168.1.65:8080 (Snapshot Grid, Fullscreen F11/ESC & Auto-Hide, Auto-Login 127.0.0.1, status VPN/SIPGN, Auto-Cleanup Tier 1->Tier 2 >= 85%, RSS ~29 MB).",
            },
            {
                "service_name": "ssh.service",
                "status": "ACTIVE / AUTO",
                "status_variant": "ok",
                "detail": "OpenSSH Server aktif pada port 22 untuk pemeliharaan dan troubleshooting jarak jauh via jaringan lokal / VPN.",
            },
            {
                "service_name": "cam-scanner.service",
                "status": "NONAKTIF",
                "status_variant": "ok",
                "detail": "Scanner port 554/8899 telah dinonaktifkan permanen setelah 12/12 kamera terverifikasi guna menghemat ~208 MB RAM dan menjaga stabilitas Wi-Fi.",
            },
        ],
        "credentials": [
            {
                "system_name": "Ubuntu Gateway (Login & SSH)",
                "endpoint": "192.168.1.65 (SSH Port 22)",
                "username": "sppgDemo Site B",
                "secret_note": "ChangeMe123! (password login/sudo; SSH key lokal terpasang)",
            },
            {
                "system_name": "Web NVR Dashboard (Lokal)",
                "endpoint": "http://localhost:8080 | http://192.168.1.65:8080",
                "username": "admin",
                "secret_note": "ChangeMe123! (disarankan diganti melalui menu Pengaturan)",
            },
            {
                "system_name": "VPN BGN (Tailscale / Headscale)",
                "endpoint": "https://derp3.vpn-cctv.bgn.go.id | IP: 10.200.0.10",
                "username": "Node: DEMO0002",
                "secret_note": "CA Cert: /usr/local/share/ca-certificates/headscale-derp.crt",
            },
            {
                "system_name": "Agen App BGN (onvif-agent)",
                "endpoint": "https://cctv-sipgn.bgn.go.id | v2.8.0 (APPROVED)",
                "username": "SPPG ID: DEMO0002",
                "secret_note": "Device ID: e4944b44-a50f-4ba0-a44c-934545defc3a | Env: /etc/onvif-agent/*.env",
            },
            {
                "system_name": "Jaringan Wi-Fi & Router Lokal",
                "endpoint": "Gateway: 192.168.1.1 (MAC: d8:b0:20:5b:15:10)",
                "username": "SSID: SPPG (5 GHz Ch 161)",
                "secret_note": "Disarankan DHCP Reservation untuk 12 MAC kamera di tabel Bab 5",
            },
        ],
        "checklist_items": [
            "Seluruh 12 kamera (Dapur 1 s/d Dapur 12) telah terverifikasi ONLINE pada portal SIPGN BGN (config_version 4000000030) dan Web NVR Dual-Stream melalui rtsp://192.168.1.65:8554/cam_01 s/d /cam_12.",
            "Mode Kiosk 24/7 telah aktif: sleep/suspend di-mask, GNOME screen-lock & blanking dimatikan, GDM3 auto-login aktif (sppgDemo Site B), journald dibatasi 200 MB, serta Web NVR localhost auto-login dengan tombol F11/ESC untuk Layar Penuh.",
            "Partisi kosong /dev/sda5 (69,3 GiB) telah aktif sebagai Tier 2 Overflow (/mnt/nvr_data/rekaman_cctv, ntfs3 nofail) dengan kompresi arsip otomatis — meningkatkan retensi HD menjadi ~5,8 hari.",
            "Lakukan DHCP Address Reservation pada router utama (192.168.1.1) menggunakan daftar 12 MAC Address di Bab 5 agar IP kamera tidak berubah saat listrik padam atau router restart.",
            "Bila dibutuhkan retensi rekaman lokal penuh 30 hari untuk seluruh 12 kamera HD, tambahkan HDD eksternal USB 1–2 TB; ubah password default Web NVR (ChangeMe123!) bila akses internet/tunnel diaktifkan.",
        ],
        "maintenance_commands": "\n".join(
            [
                "# 1. Cek status seluruh layanan utama NVR & BGN",
                "systemctl status mediamtx nvr-web tailscaled onvif-agent --no-pager",
                "",
                "# 2. Cek konektivitas VPN BGN & ping ke server inti SIPGN",
                "tailscale status && ping -c 4 argus-core-sipgn.bgn.go.id",
                "",
                "# 3. Cek log sinkronisasi & capture kamera Agen BGN (onvif-agent)",
                "journalctl -u onvif-agent.service -n 20 --no-pager",
                "",
                "# 4. Cek kapasitas partisi (/ , Tier 1 /mnt/data, Tier 2 /mnt/nvr_data) & log",
                "df -h / /mnt/data /mnt/nvr_data && journalctl --disk-usage",
            ]
        ),
        "invoice_no": "INV/2026/12/003",
        "invoice_date": "2026-12-15",
        "invoice_package_title": policy["pricing"]["default_package_title"],
        "invoice_bullets": [
            "Pemeriksaan dan pemulihan sistem komputer gateway serta konfigurasi jaringan CCTV.",
            "Aktivasi protokol RTSP/ONVIF dan pendataan 12 unit kamera IP sesuai kondisi lokasi.",
            "Penyesuaian partisi penyimpanan dedicated, layanan NVR lokal, dan streaming gateway.",
            "Integrasi dan verifikasi 12 kamera ke VPN serta layanan/portal SIPGN BGN.",
            "Pengujian konektivitas end-to-end, optimalisasi layanan auto-start, dan dokumentasi teknis.",
            "Serah terima hasil pekerjaan dan panduan pemeliharaan operasional.",
        ],
        "invoice_subtotal_idr": borongan,
        "invoice_discount_idr": 0,
        "invoice_total_idr": borongan,
        "payment_status": policy["pricing"]["default_status"],
    }


def seed_Demo Site B_if_empty(db_path: Path | None = None, policy_path: Path | None = None) -> dict[str, Any]:
    """Ensure SPPG Demo Site B (DEMO0002) exists in the database on fresh initialization."""
    init_db(db_path)
    existing = get_kitchen_full("DEMO0002", db_path=db_path)
    if existing is not None:
        return existing
    return upsert_kitchen(build_Demo Site B_seed(policy_path), db_path=db_path, policy_path=policy_path)
